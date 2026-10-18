// Claude Code Usage Display for the Waveshare ESP32-S3-Touch-AMOLED-1.75
// (466x466 round AMOLED).
//
// Shows three concentric usage rings (weekly allocation / 5-hour window /
// context window) plus a center readout that changes with connection and
// activity state: a model chip, a row of session circles (one per live
// chat, the one on screen haloed), a hero line (project name or a state
// banner), a status line, and a pixel-art desk pet whose mood follows the
// session (see "Desk pet" below; the event feed it replaced is kept in the
// ring buffer for the tap page: a short tap shows the last 5 events).
// A PC-side bridge process tails the active Claude Code session and polls
// the usage API, then pushes a compact JSON snapshot (and, as things
// happen, small event lines) down the USB CDC serial link once every
// ~250ms -- see ../PROTOCOL.md for the wire format and
// ../documentation/display-layout.md for the visual spec this reproduces.
//
// Rendering goes through an off-screen Arduino_Canvas framebuffer (PSRAM),
// drawn fully every frame and pushed to the panel in one QSPI burst -- see
// CLAUDE.md "Rendering" section. No audio, no WiFi, no credentials on the
// device: the bridge does all of that and the board just parses + draws.

#include <Arduino.h>
#include <string.h>
#include <stdio.h>
#include <math.h>
#include <Wire.h>
#include <Preferences.h>
#include "Arduino_GFX_Library.h"
#include "TouchDrvCSTXXX.hpp"
#include "pin_config.h"
#include "fonts/montserrat_12.h"
#include "fonts/montserrat_16.h"
#include "fonts/montserrat_24.h"
#include "fonts/montserrat_36.h"
#include "fonts/montserrat_42.h"
#include "fonts/montserrat_48.h"
#include "pets/pets.h"

// ---------------------------------------------------------------------------
// Audio (beep notifications) -- real hardware only. ARDUINO_ARCH_ESP32 is
// defined by arduino-esp32's own build flags, never by sim/shim/, so this
// cleanly selects the real ES8311/I2S driver (src/audio.cpp) on-device and a
// no-op stub in the sim -- see CLAUDE.md "Landmines if you extend
// sim/shim/" and audio.h for why the real implementation isn't guarded
// piecemeal instead.
// ---------------------------------------------------------------------------

#if defined(ARDUINO_ARCH_ESP32)
#include "audio.h"
#else
enum BeepKind : uint8_t { BEEP_FINISH, BEEP_QUESTION };
static void audioInit() {}
static void audioRequestBeep(BeepKind kind) {
  Serial.println(kind == BEEP_FINISH ? "[audio] beep: finish (sim, no sound)"
                                      : "[audio] beep: question (sim, no sound)");
}
#endif

// Firmware update over serial (PROTOCOL.md "Firmware update") -- real
// hardware only, same split as audio above: the sim has no flash to write,
// so it refuses the update and carries on.
#if defined(ARDUINO_ARCH_ESP32)
#include "ota.h"
#else
typedef void (*OtaProgressFn)(uint32_t done, uint32_t total);
static bool otaReceive(uint32_t, const char *, OtaProgressFn) {
  Serial.println("OTA:ERR not supported in the sim");
  return false;
}
#endif

// ---------------------------------------------------------------------------
// Display / touch bring-up
// ---------------------------------------------------------------------------

Arduino_DataBus *bus = new Arduino_ESP32QSPI(
    LCD_CS, LCD_SCLK, LCD_SDIO0, LCD_SDIO1, LCD_SDIO2, LCD_SDIO3);

Arduino_CO5300 *gfx = new Arduino_CO5300(
    bus, LCD_RESET, 0 /* rotation */, LCD_WIDTH, LCD_HEIGHT, 6, 0, 0, 0);

// Off-screen framebuffer (~434KB, lands in PSRAM automatically -- see
// CLAUDE.md). Always draw here, never straight to `gfx`.
Arduino_Canvas *canvas = new Arduino_Canvas(LCD_WIDTH, LCD_HEIGHT, gfx);

TouchDrvCST92xx touch;
static int16_t touchX[1], touchY[1];

Preferences prefs;

constexpr float CX = LCD_WIDTH / 2.0f;
constexpr float CY = LCD_HEIGHT / 2.0f;

// ---------------------------------------------------------------------------
// Palette (RGB565, converted from documentation/display-layout.md's colours)
// ---------------------------------------------------------------------------

constexpr uint16_t COL_OK = RGB565(0x37, 0xd6, 0x7a);
constexpr uint16_t COL_WARN = RGB565(0xf5, 0xb9, 0x42);
constexpr uint16_t COL_CRIT = RGB565(0xff, 0x5a, 0x4e);
constexpr uint16_t COL_TRACK = RGB565(0x1b, 0x24, 0x26);
constexpr uint16_t COL_INK = RGB565(0xe7, 0xf1, 0xf0);
constexpr uint16_t COL_INK_DIM = RGB565(0x6e, 0x84, 0x82);
constexpr uint16_t COL_BLACK = RGB565(0, 0, 0);
// Event-feed kind colours that aren't already one of the above --
// documentation/display-layout.md "Event feed" table.
// Mint. Pushed greener than the 0x9fd8c8 the spec first named: `prompt`
// (you speaking) is COL_INK near-white, and at 12px a pale mint rendered
// close enough to it that the marker read as the neutral unknown-kind
// fallback on a glance. "Who said this" is the feed's primary signal, so
// the two speaking kinds have to separate at a glance, not on inspection.
// Measured rendered pixels: prompt (230,243,247) vs this (127,224,192).
constexpr uint16_t COL_FEED_REPLY = RGB565(0x7f, 0xe0, 0xc0);
constexpr uint16_t COL_FEED_TOOL = RGB565(0x7f, 0xb6, 0xc4);   // dim cyan
constexpr uint16_t COL_FEED_AGENT = RGB565(0xb9, 0x8c, 0xff);  // violet
constexpr uint16_t COL_FEED_WEB = RGB565(0x4f, 0xd1, 0xff);    // cyan

// Scales a 565 color's channels by `f` (0..1) -- since the panel background
// is genuinely pure black, "opacity f over black" is exactly "color * f".
// Used for idle ring dimming, the model chip's translucent pill, and the
// breathing/pulsing dot and feed-fade brightness curves.
static uint16_t scaleColor565(uint16_t c, float f) {
  if (f < 0) f = 0;
  if (f > 1) f = 1;
  uint8_t r = (c >> 11) & 0x1F, g = (c >> 5) & 0x3F, b = c & 0x1F;
  // Round, don't truncate: a continuous phase driving `f` almost never
  // lands on exactly 1.0 on any given frame (float accumulation, no frame
  // boundary aligned to the cycle period), so a truncating cast was
  // dropping the top 5-bit channel a full quantization step below the true
  // peak on every sampled frame -- e.g. r=31, f=0.998 truncates to 30
  // instead of rounding to 31. That was making a real, measurable dent in
  // the waiting-state pulse peak.
  r = (uint8_t)(r * f + 0.5f);
  g = (uint8_t)(g * f + 0.5f);
  b = (uint8_t)(b * f + 0.5f);
  return (uint16_t)((r << 11) | (g << 5) | b);
}

// Grayscale + brightness scale, for the offline "ghosted" ring fill --
// mirrors CSS `filter: grayscale(1); opacity: .25`.
static uint16_t grayscale565(uint16_t c, float brightness) {
  uint8_t r5 = (c >> 11) & 0x1F, g6 = (c >> 5) & 0x3F, b5 = c & 0x1F;
  uint8_t r8 = (uint8_t)(r5 * 255 / 31), g8 = (uint8_t)(g6 * 255 / 63), b8 = (uint8_t)(b5 * 255 / 31);
  uint8_t lum = (uint8_t)(0.299f * r8 + 0.587f * g8 + 0.114f * b8);
  uint8_t lum5 = (uint8_t)((lum * 31 / 255) * brightness + 0.5f);
  uint8_t lum6 = (uint8_t)((lum * 63 / 255) * brightness + 0.5f);
  return (uint16_t)((lum5 << 11) | (lum6 << 5) | lum5);
}

// Model-badge accent colour -- documentation/display-layout.md "Model
// colours". Matched on a substring of the *uppercased* badge so `Opus 5`,
// `Opus 4.8` and a future `Opus 6` all land on violet without a table
// update. Ring semantics own green/amber/red, so these stay off those hues.
static uint16_t modelAccentColor(const char *badgeUpper) {
  if (strstr(badgeUpper, "OPUS")) return RGB565(0xb9, 0x8c, 0xff);
  if (strstr(badgeUpper, "SONNET")) return RGB565(0x4f, 0xd1, 0xff);
  if (strstr(badgeUpper, "HAIKU")) return RGB565(0xff, 0x8a, 0xc4);
  if (strstr(badgeUpper, "FABLE")) return RGB565(0xff, 0x9f, 0x6b);
  return RGB565(0x9a, 0xa8, 0xb4); // slate, anything else
}

// ---------------------------------------------------------------------------
// Usage state -- filled in from serial snapshots, holds last-known values
// forever (missing keys mean "unchanged", per PROTOCOL.md; offline doesn't
// zero anything, it just changes how this data is *drawn*).
// ---------------------------------------------------------------------------

struct UsageState {
  char st[10] = "";
  char md[18] = "";
  char pj[24] = "";
  char tl[18] = "";
  int ta = 0;
  int tps = 0;
  int ctx = -1;
  int h5 = -1;
  int wk = -1;
  int ctxc = -1; // ring colour tier, 0/1/2 -- -1 = absent, fall back to percentage (see resolveTierColor())
  int h5c = -1;
  int wkc = -1;
  char h5r[16] = "";
  char wkr[16] = "";
  int idle = 0;
  long seq = -1;
  char ag[13] = ""; // session roster, one char per live chat, <=12 -- PROTOCOL.md "Session roster"
  int agn = 0;      // TOTAL live-chat count, may exceed strlen(ag)
  int agi = -1;     // index into ag of the chat currently on screen; -1 = none to highlight
};
static UsageState usage;

static uint32_t lastLineMs = 0;   // millis() of last well-formed line of ANY kind (only meaningful once haveLine)
static bool haveLine = false;     // false until the very first well-formed line ever arrives
constexpr uint32_t LINK_TIMEOUT_MS = 10000;

// Separate from lastLineMs: the bridge keeps sending lines on a live link
// even when it reports st="offline" (no session found), so "last seen" and
// the ring fills must freeze at the last line that was genuinely NOT
// offline, not just the last line of any kind -- see drawFaceOffline() and
// the ring-pct selection in loop().
static uint32_t lastLiveMs = 0;
static bool haveLiveSnapshot = false;
static int liveWk = -1, liveH5 = -1, liveCtx = -1;
static int liveWkc = -1, liveH5c = -1, liveCtxc = -1;

// ---------------------------------------------------------------------------
// Event feed -- a small ring buffer of the last few `{"t":"e",...}` lines,
// shown on the tap page. See drawEventFeed() for the
// slide/fade animation and PROTOCOL.md "Event object" for the wire shape.
// ---------------------------------------------------------------------------

struct FeedEvent {
  char kind[8] = "";   // <=7 chars, PROTOCOL.md
  char agent[11] = ""; // <=10 chars, "" for the main session
  char text[44] = "";  // <=40 chars, already sanitized/truncated by the bridge
};

constexpr int FEED_CAP = 8; // "a ring buffer of the last 8 events" -- display-layout.md
static FeedEvent feedBuf[FEED_CAP];
static int feedCount = 0; // number of valid entries currently held (<=FEED_CAP)
static int feedNext = 0;  // circular write cursor

// ids are monotonic per bridge run (PROTOCOL.md), so "greater than the last
// one we applied" is a sufficient de-dupe rule -- no need to remember a set
// of every id ever seen. -1 = none applied yet.
static long lastEventId = -1;

// Slide-up/fade-in animation timer -- documentation/display-layout.md
// "Scroll". Snaps to 1.0 whenever a new event is appended and decays to 0
// over FEED_SCROLL_DURATION seconds, purely dt-driven (see loop()).
constexpr float FEED_SCROLL_DURATION = 0.22f; // ~220ms
static float scrollT = 0.0f;

static void pushEvent(const char *kind, const char *agent, const char *text) {
  FeedEvent &slot = feedBuf[feedNext];
  size_t i = 0;
  for (; kind[i] != '\0' && i < sizeof(slot.kind) - 1; i++) slot.kind[i] = kind[i];
  slot.kind[i] = '\0';
  i = 0;
  for (; agent[i] != '\0' && i < sizeof(slot.agent) - 1; i++) slot.agent[i] = agent[i];
  slot.agent[i] = '\0';
  i = 0;
  for (; text[i] != '\0' && i < sizeof(slot.text) - 1; i++) slot.text[i] = text[i];
  slot.text[i] = '\0';

  feedNext = (feedNext + 1) % FEED_CAP;
  if (feedCount < FEED_CAP) feedCount++;
  scrollT = 1.0f; // restart the slide/fade -- "if several events land in one
                   // tick the animation restarts per event", display-layout.md
}

// n=0 is the newest event, n=1 the one before it, etc. Returns nullptr if
// fewer than n+1 events have ever been seen.
static const FeedEvent *eventFromNewest(int n) {
  if (n < 0 || n >= feedCount) return nullptr;
  int idx = (feedNext - 1 - n + FEED_CAP * 2) % FEED_CAP;
  return &feedBuf[idx];
}

// ---------------------------------------------------------------------------
// Desk pet -- state only; mood selection and drawing are in drawPet() below.
// The `pet` snapshot key picks the sprite set (pets/pets.h registry); the
// last id is persisted so the right pet shows at boot and while offline.
// Event reactions are one-shot (~1.5 s) and overlay the base mood.
// ---------------------------------------------------------------------------

constexpr uint32_t PET_REACTION_MS = 1500;
constexpr int PET_SLEEP_IDLE_SECONDS = 900; // st=idle for 15 min+ -> sleep, else doze
constexpr int16_t PET_SCALE = 3;
constexpr int16_t Y_PET = 335; // sprite centre; 96x72 at 3x -> y 299..371

static const PetDef *petDef = nullptr; // set in setup(); never null afterwards
static int petReactAnim = -1;          // PetAnimId of the running reaction, -1 = none
static bool petReactHold = false;      // true = show frame 0 only (the `prompt` ears-up blink)
static uint32_t petReactUntilMs = 0;
static int petPlaying = -1;            // anim whose clock petAnimMs is measuring
static bool petPlayingHold = false;
static float petAnimMs = 0.0f;
static float petOverlayMs = 0.0f;

// Stable across registry growth (an index would shift when a pet is added),
// and Preferences in the sim only does ints.
static int32_t petIdKey(const char *id) {
  uint32_t h = 2166136261u;
  for (; *id; id++) { h ^= (uint8_t)*id; h *= 16777619u; }
  return (int32_t)(h & 0x7fffffff);
}

static const PetDef *petFindByKey(int32_t key) {
  for (int i = 0; i < PET_REGISTRY_LEN; i++)
    if (petIdKey(PET_REGISTRY[i]->id) == key) return PET_REGISTRY[i];
  return nullptr;
}

// Unknown id falls back to the default pet. Persists only on a real change,
// since snapshots repeat the key every ~250 ms and flash writes are finite.
static void petSelect(const char *id) {
  const PetDef *d = petFind(id);
  if (!d) d = petFind(PET_DEFAULT_ID);
  if (d == petDef) return;
  petDef = d;
  petPlaying = -1;
  prefs.putInt("pet", petIdKey(d->id));
}

static void petOnEvent(const char *kind) {
  int anim = -1;
  bool hold = false;
  if (!strcmp(kind, "err")) anim = PET_ANIM_OOPS;
  else if (!strcmp(kind, "done") || !strcmp(kind, "reply")) anim = PET_ANIM_YAY;
  else if (!strcmp(kind, "compact")) anim = PET_ANIM_DIZZY;
  else if (!strcmp(kind, "prompt")) { anim = PET_ANIM_WAIT; hold = true; }
  if (anim < 0) return;
  petReactAnim = anim;
  petReactHold = hold;
  petReactUntilMs = millis() + PET_REACTION_MS;
  petPlaying = -1; // restart the clock so the reaction always starts at frame 0
}

// ---------------------------------------------------------------------------
// Serial framing: newline-delimited JSON, one byte-drain per loop iteration,
// never blocking. Lines longer than the buffer are dropped whole and the
// parser resyncs at the next '\n' -- see PROTOCOL.md "Framing".
// ---------------------------------------------------------------------------

static void drawOtaProgress(uint32_t done, uint32_t total); // with the faces, below

constexpr size_t LINE_BUF_SIZE = 512;
static char lineBuf[LINE_BUF_SIZE];
static size_t lineLen = 0;
static bool lineOverflowed = false;

static void copyStr(char *dst, size_t dstSz, const char *src) {
  size_t i = 0;
  for (; src[i] != '\0' && i < dstSz - 1; i++) dst[i] = src[i];
  dst[i] = '\0';
}

// Hand-rolled flat-object scanner -- deliberately not a general JSON parser.
// The wire format guarantees flat, ASCII, <=512 byte objects (PROTOCOL.md),
// so this just walks "key":value pairs separated by ',' and dispatches by
// key name. Any subset of keys is tolerated; malformed content just stops
// the scan early (whatever was parsed before the malformed part is still
// applied -- the bridge sends a fresh full snapshot every ~250ms anyway).
//
// This single pass captures fields for BOTH message shapes (snapshot keys
// write straight into `usage.*`, event keys land in local scratch) and only
// afterwards branches on "t" to decide what happened -- since a snapshot
// line never carries k/a/x/id and an event line never carries st/md/pj/...
// (PROTOCOL.md), there is no cross-contamination: an event line simply
// never touches usage.* because it never contains those keys.
static void applyLine(const char *line) {
  if (line[0] != '{') return; // not JSON (comment / boot noise) -- ignore

  const char *p = line + 1;
  char key[8];
  char raw[48]; // generic string-value scratch -- must hold the 40-char event `x` field too

  bool sawSeq = false;
  long newSeq = 0;

  char msgType[4] = "";
  char eventKind[8] = "";
  char eventAgent[11] = "";
  char eventText[44] = "";
  bool sawId = false;
  long eventId = 0;
  char petId[16] = "";
  bool sawPet = false;
  char otaMd5[33] = "";
  long otaSize = 0;

  for (;;) {
    while (*p == ' ' || *p == ',') p++;
    if (*p == '}' || *p == '\0') break;
    if (*p != '"') break;
    p++;
    size_t ki = 0;
    while (*p && *p != '"' && ki < sizeof(key) - 1) key[ki++] = *p++;
    key[ki] = '\0';
    if (*p != '"') break;
    p++;
    while (*p == ' ') p++;
    if (*p != ':') break;
    p++;
    while (*p == ' ') p++;

    if (*p == '"') {
      p++;
      size_t vi = 0;
      while (*p && *p != '"') {
        char c = *p++;
        if (c == '\\' && *p) c = *p++; // basic escape passthrough, no decoding needed for our field set
        if (vi < sizeof(raw) - 1) raw[vi++] = c;
      }
      raw[vi] = '\0';
      if (*p == '"') p++;

      if (!strcmp(key, "t")) copyStr(msgType, sizeof(msgType), raw);
      else if (!strcmp(key, "st")) copyStr(usage.st, sizeof(usage.st), raw);
      else if (!strcmp(key, "md")) copyStr(usage.md, sizeof(usage.md), raw);
      else if (!strcmp(key, "pj")) copyStr(usage.pj, sizeof(usage.pj), raw);
      else if (!strcmp(key, "tl")) copyStr(usage.tl, sizeof(usage.tl), raw);
      else if (!strcmp(key, "h5r")) copyStr(usage.h5r, sizeof(usage.h5r), raw);
      else if (!strcmp(key, "wkr")) copyStr(usage.wkr, sizeof(usage.wkr), raw);
      else if (!strcmp(key, "ag")) copyStr(usage.ag, sizeof(usage.ag), raw);
      else if (!strcmp(key, "pet")) { copyStr(petId, sizeof(petId), raw); sawPet = true; }
      else if (!strcmp(key, "k")) copyStr(eventKind, sizeof(eventKind), raw);
      else if (!strcmp(key, "a")) copyStr(eventAgent, sizeof(eventAgent), raw);
      else if (!strcmp(key, "x")) copyStr(eventText, sizeof(eventText), raw);
      else if (!strcmp(key, "md5")) copyStr(otaMd5, sizeof(otaMd5), raw);
      // any other string key: ignored.
    } else {
      bool neg = false;
      if (*p == '-') { neg = true; p++; }
      long n = 0;
      bool any = false;
      while (*p >= '0' && *p <= '9') { n = n * 10 + (*p - '0'); p++; any = true; }
      if (!any) break;
      if (neg) n = -n;

      if (!strcmp(key, "ta")) usage.ta = (int)n;
      else if (!strcmp(key, "tps")) usage.tps = (int)n;
      else if (!strcmp(key, "ctx")) usage.ctx = (int)n;
      else if (!strcmp(key, "h5")) usage.h5 = (int)n;
      else if (!strcmp(key, "wk")) usage.wk = (int)n;
      else if (!strcmp(key, "ctxc")) usage.ctxc = (int)n;
      else if (!strcmp(key, "h5c")) usage.h5c = (int)n;
      else if (!strcmp(key, "wkc")) usage.wkc = (int)n;
      else if (!strcmp(key, "idle")) usage.idle = (int)n;
      else if (!strcmp(key, "agn")) usage.agn = (int)n;
      else if (!strcmp(key, "agi")) usage.agi = (int)n;
      else if (!strcmp(key, "seq")) { sawSeq = true; newSeq = n; }
      else if (!strcmp(key, "id")) { sawId = true; eventId = n; }
      else if (!strcmp(key, "sz")) otaSize = n;
      // unknown numeric key: ignored.
    }
  }

  // Dispatch on "t". An unrecognized (or missing) type is ignored outright
  // -- no state of any kind changes, not even link liveness -- so a future
  // bridge can add message types without a stale firmware mis-handling
  // them. PROTOCOL.md "Both types count as link liveness" only names "u"
  // and "e", so that is exactly what bumps lastLineMs/haveLine below.
  if (!strcmp(msgType, "u")) {
    lastLineMs = millis();
    haveLine = true;
    if (sawSeq) usage.seq = newSeq;
    if (sawPet) petSelect(petId);

    // The bridge sends a full snapshot every tick regardless of activity
    // (see bridge/scripts/demo-tour.txt -- seq advances on every line), so
    // this must NOT drive the pulse animations: resetting their phase on
    // every ~250ms tick was cutting the waiting-state pulse off well
    // before it ever reached full brightness. dotPhase/warnPhase/
    // urgentPhase are purely dt-driven, see loop(). Only the "was this
    // line actually a live session" bookkeeping happens here.
    if (strcmp(usage.st, "offline") != 0) {
      lastLiveMs = lastLineMs;
      haveLiveSnapshot = true;
      liveWk = usage.wk;
      liveH5 = usage.h5;
      liveCtx = usage.ctx;
      liveWkc = usage.wkc;
      liveH5c = usage.h5c;
      liveCtxc = usage.ctxc;
    }
  } else if (!strcmp(msgType, "e")) {
    lastLineMs = millis();
    haveLine = true;
    // PROTOCOL.md: "The firmware ignores an id it has already seen".
    if (sawId && eventId > lastEventId) {
      lastEventId = eventId;
      pushEvent(eventKind, eventAgent, eventText);
      petOnEvent(eventKind);
    }
  } else if (!strcmp(msgType, "ota")) {
    // Blocks until the transfer ends. Success reboots into the new image;
    // on failure the old firmware keeps running and loop() just resumes.
    otaReceive(otaSize > 0 ? (uint32_t)otaSize : 0, otaMd5, drawOtaProgress);
  }
  // any other (or missing) "t": ignored entirely, per PROTOCOL.md.
}

static void resetLineBuf() {
  lineLen = 0;
  lineOverflowed = false;
}

static void feedSerialByte(char c) {
  if (c == '\n') {
    if (!lineOverflowed && lineLen > 0) {
      lineBuf[lineLen] = '\0';
      applyLine(lineBuf);
    }
    resetLineBuf();
    return;
  }
  if (c == '\r') return;
  if (lineOverflowed) return;
  if (lineLen >= LINE_BUF_SIZE - 1) {
    lineOverflowed = true; // drop this line whole; resync at next '\n'
    lineLen = 0;
    return;
  }
  lineBuf[lineLen++] = c;
}

// Effective connection/activity state: the bridge's own `st`, overridden to
// "offline" the moment 10s pass with no well-formed line at all (regardless
// of what the last received `st` said) -- PROTOCOL.md "Link timeout". Before
// the first line ever arrives this also reads offline, which is simply true.
static const char *effectiveState() {
  if (!haveLine || millis() - lastLineMs > LINK_TIMEOUT_MS) return "offline";
  return usage.st[0] ? usage.st : "offline";
}

// ---------------------------------------------------------------------------
// Ring rendering
//
// Chosen approach: walk each ring's annulus by row using the same per-row
// sqrtf half-chord bound a full-circle rim would use (cheap,
// O(1) per row to find the row's x-span), but unlike a full rim these rings are
// *partial* sweeps (0-100%), not a static full circle, so each row-span also
// needs to know where the sweep boundary falls.
//
// A pixel at offset (dx,dy) from the ring center has clockwise-from-12-o'clock
// bearing atan2f(dx,-dy) (normalized to [0,360)). For any fixed dy, that
// bearing is monotonic in dx across a row's *entire* horizontal span -- with
// exactly one exception, at the very top of the ring where the span straddles
// dx=0: the raw atan2f angle is continuous there, but normalizing negative
// angles into [0,360) introduces an artificial 360->0 wrap exactly at dx=0.
// So: split only that one case (top cap row, no inner hole yet, spanning
// dx=0) into two sub-spans at dx=0, and every span is then genuinely
// monotonic. That turns "is this pixel filled" from a per-pixel angle test
// into a per-span binary search for the fill/track boundary (O(log width)
// atan2f calls, not O(width)), then two writeFastHLine calls -- no
// fillArc/drawArc, and no O(bounding-box-area) scan (see CLAUDE.md). Total
// cost is bounded by annulus pixel count (~2*pi*r*stroke per ring), not by
// the full disc's bounding box, which is what makes fillArc-based
// rings expensive (see CLAUDE.md "Rendering").
// ---------------------------------------------------------------------------

static inline float bearingDeg(float dx, float dy) {
  float a = atan2f(dx, -dy) * RAD_TO_DEG;
  if (a < 0) a += 360.0f;
  return a;
}

// Fills [x0,x1] on row y with `fillColor` where bearing(x)<=sweep and
// COL_TRACK elsewhere, exploiting that bearing(x) is monotonic across the
// whole span (increasing if `increasing`, decreasing otherwise -- see
// rationale above) to binary-search the boundary instead of testing every x.
static void fillOrTrackRow(int16_t y, int16_t x0, int16_t x1, float dy, float sweep,
                            uint16_t fillColor, bool increasing) {
  if (x0 < 0) x0 = 0;
  if (x1 >= LCD_WIDTH) x1 = LCD_WIDTH - 1;
  if (x0 > x1) return;

  if (increasing) {
    // Qualifying pixels (bearing<=sweep) form a prefix [x0..b].
    int16_t b;
    if (bearingDeg((float)x0 - CX, dy) > sweep) {
      b = (int16_t)(x0 - 1);
    } else if (bearingDeg((float)x1 - CX, dy) <= sweep) {
      b = x1;
    } else {
      int16_t lo = x0, hi = x1;
      while (lo < hi) {
        int16_t mid = (int16_t)(lo + (hi - lo + 1) / 2);
        if (bearingDeg((float)mid - CX, dy) <= sweep) lo = mid; else hi = (int16_t)(mid - 1);
      }
      b = lo;
    }
    if (b >= x0) canvas->writeFastHLine(x0, y, (int16_t)(b - x0 + 1), fillColor);
    if (b < x1) canvas->writeFastHLine((int16_t)(b + 1), y, (int16_t)(x1 - b), COL_TRACK);
  } else {
    // Qualifying pixels form a suffix [b..x1].
    int16_t b;
    if (bearingDeg((float)x1 - CX, dy) > sweep) {
      b = (int16_t)(x1 + 1);
    } else if (bearingDeg((float)x0 - CX, dy) <= sweep) {
      b = x0;
    } else {
      int16_t lo = x0, hi = x1;
      while (lo < hi) {
        int16_t mid = (int16_t)(lo + (hi - lo) / 2);
        if (bearingDeg((float)mid - CX, dy) <= sweep) hi = mid; else lo = (int16_t)(mid + 1);
      }
      b = lo;
    }
    if (b <= x1) canvas->writeFastHLine(b, y, (int16_t)(x1 - b + 1), fillColor);
    if (b > x0) canvas->writeFastHLine(x0, y, (int16_t)(b - x0), COL_TRACK);
  }
}

static uint16_t tierColorFromIndex(int tier) {
  if (tier >= 2) return COL_CRIT;
  if (tier == 1) return COL_WARN;
  return COL_OK;
}

// Percentage-threshold fallback, used ONLY when a ring's tier field was
// never sent (older/partial bridge) -- see resolveTierColor(). Not used
// when a real tier is present: per PROTOCOL.md "Ring colour tiers are sent,
// not derived on-device", the two allocation rings (wk/h5) colour by pace
// (ahead of/behind the rate that exhausts the window at reset), which the
// board cannot compute -- it has no timezone/date handling. `critAt` lets
// the caller supply the right boundary: 75 for context (requirements.md
// "Context ring colours are absolute"), 80 for the allocation rings' older
// magnitude-based fallback.
static uint16_t tierColorFromPct(int pct, int critAt) {
  if (pct >= critAt) return COL_CRIT;
  if (pct >= 50) return COL_WARN;
  return COL_OK;
}

// tier: 0/1/2 from the bridge, or -1 if the field was absent this session
// (falls back to tierColorFromPct via `critAt`).
static uint16_t resolveTierColor(int tier, int pct, int critAt) {
  if (tier >= 0) return tierColorFromIndex(tier);
  return tierColorFromPct(pct, critAt);
}

// dimMode: 0 = normal, 1 = idle (50% opacity fill), 2 = offline (grayscale, 25%)
static void drawRing(float r, float sw, int pct, int tier, int fallbackCritAt, int dimMode) {
  if (pct < 0) pct = 0;
  if (pct > 100) pct = 100;
  float sweep = pct * 3.6f;

  uint16_t fillColor = resolveTierColor(tier, pct, fallbackCritAt);
  if (dimMode == 1) fillColor = scaleColor565(fillColor, 0.5f);
  else if (dimMode == 2) fillColor = grayscale565(fillColor, 0.25f);

  const float rOuter = r + sw * 0.5f;
  const float rInner = r - sw * 0.5f;
  const int16_t iOuter = (int16_t)rOuter + 1;
  const int16_t cxi = (int16_t)CX;

  for (int16_t dy = -iOuter; dy <= iOuter; dy++) {
    int16_t y = (int16_t)CY + dy;
    if (y < 0 || y >= LCD_HEIGHT) continue;

    float fy = (float)dy;
    float outer2 = rOuter * rOuter - fy * fy;
    if (outer2 < 0) continue;
    float outerX = sqrtf(outer2);
    int16_t xOuterL = (int16_t)(CX - outerX);
    int16_t xOuterR = (int16_t)(CX + outerX);

    float inner2 = rInner * rInner - fy * fy;
    bool increasing = dy <= 0; // top half: bearing increases with dx; bottom half: decreases

    if (inner2 > 0) {
      float innerX = sqrtf(inner2);
      int16_t xInnerL = (int16_t)(CX - innerX);
      int16_t xInnerR = (int16_t)(CX + innerX);
      fillOrTrackRow(y, xOuterL, xInnerL, fy, sweep, fillColor, increasing);
      fillOrTrackRow(y, xInnerR, xOuterR, fy, sweep, fillColor, increasing);
    } else if (increasing && xOuterL <= cxi && cxi <= xOuterR) {
      // Top cap row: no inner hole yet, single span straddling dx=0 -- the
      // one place the normalized bearing wraps (see rationale above). Split.
      fillOrTrackRow(y, xOuterL, cxi, fy, sweep, fillColor, true);
      fillOrTrackRow(y, (int16_t)(cxi + 1), xOuterR, fy, sweep, fillColor, true);
    } else {
      fillOrTrackRow(y, xOuterL, xOuterR, fy, sweep, fillColor, increasing);
    }
  }
}

// ---------------------------------------------------------------------------
// Text helpers
// ---------------------------------------------------------------------------

// Everything below the rings lives inside the disc of radius 151 (the inner
// edge of the innermost ring) -- documentation/display-layout.md. For a row
// centered at panel-y `y`, this is the same per-row sqrtf half-chord bound
// as halfChordAt(), just against that inner
// disc instead of the panel edge -- see CLAUDE.md "Round-screen design
// pattern". Used to size every text budget below instead of a fixed
// character count, so long content ellipsizes exactly where the disc would
// otherwise clip it, and nowhere else.
constexpr float RING_INNER_R = 151.0f;
constexpr int16_t DISC_MARGIN = 6; // keep text a few px shy of the disc edge on each side

static inline float halfWidthAtY(int16_t y) {
  float dy = (float)y - CY;
  float d2 = RING_INNER_R * RING_INNER_R - dy * dy;
  return d2 > 0.0f ? sqrtf(d2) : 0.0f;
}

static inline int16_t textBudgetAtY(int16_t y) {
  return (int16_t)(2.0f * halfWidthAtY(y)) - DISC_MARGIN * 2;
}

// GFXfont's getTextBounds()/setCursor() convention: y1 is the vertical
// offset from the cursor (baseline) to the top of the glyph box, negative
// above the baseline -- same sign convention the GLCD font used, so this
// composition carries over unchanged.
static void drawCenteredText(const char *text, int16_t cx, int16_t cy, const GFXfont *font, uint16_t color) {
  canvas->setFont(font);
  int16_t x1, y1;
  uint16_t w, h;
  canvas->getTextBounds(text, 0, 0, &x1, &y1, &w, &h);
  int16_t x = (int16_t)(cx - w / 2 - x1);
  int16_t y = (int16_t)(cy - h / 2 - y1);
  canvas->setTextColor(color);
  canvas->setCursor(x, y);
  canvas->println(text);
}

static void toUpperCopy(char *out, size_t outSz, const char *in) {
  size_t i = 0;
  for (; in[i] != '\0' && i < outSz - 1; i++) {
    char c = in[i];
    out[i] = (c >= 'a' && c <= 'z') ? (char)(c - 'a' + 'A') : c;
  }
  out[i] = '\0';
}

static void formatCompact(long totalSeconds, char *out, size_t outSz) {
  if (totalSeconds < 0) totalSeconds = 0;
  if (totalSeconds < 60) snprintf(out, outSz, "%lds", totalSeconds);
  else if (totalSeconds < 3600) snprintf(out, outSz, "%ldm", totalSeconds / 60);
  else snprintf(out, outSz, "%ldh", totalSeconds / 3600);
}

static void formatClockMMSS(long totalSeconds, char *out, size_t outSz) {
  if (totalSeconds < 0) totalSeconds = 0;
  snprintf(out, outSz, "%ld:%02ld", totalSeconds / 60, totalSeconds % 60);
}

// Shortens `text` from the end and appends ".." until it fits `maxWidth` px
// in whatever font is currently set on `canvas` (caller's responsibility --
// this never calls setFont itself, since callers usually already need the
// font set to measure the *unshortened* string first). If even ".." alone
// doesn't fit, that's what gets written -- there is nothing shorter to try.
static void ellipsizeToWidth(const char *text, int16_t maxWidth, char *outStr, size_t outStrSz) {
  if (maxWidth <= 0) { copyStr(outStr, outStrSz, ".."); return; }
  copyStr(outStr, outStrSz, text);
  int16_t x1, y1;
  uint16_t w, h;
  canvas->getTextBounds(outStr, 0, 0, &x1, &y1, &w, &h);
  if ((int16_t)w <= maxWidth) return;
  size_t fullLen = strlen(text);
  for (size_t keep = fullLen; keep > 0; keep--) {
    snprintf(outStr, outStrSz, "%.*s..", (int)keep, text);
    canvas->getTextBounds(outStr, 0, 0, &x1, &y1, &w, &h);
    if ((int16_t)w <= maxWidth) return;
  }
  copyStr(outStr, outStrSz, "..");
}

// The hero's auto-fit: walk the font ladder largest -> smallest until
// `text` fits `maxWidth`, matching the old fitHeroText()'s job but for
// GFXfonts instead of setTextSize() steps. Ladder is 48/42/36/24/16 --
// updated from display-layout.md's original 36/24/16/12 once real cap
// heights came in: 25px at the top of the 36-ladder would have made the
// hero noticeably smaller than the setTextSize(7) hero it replaces (~40px
// caps), and 12 is reserved for the feed alone. 16 (not 12) is therefore
// the bottom rung and where a name that still doesn't fit gets
// ellipsized with '..' -- a 20-char name like "CLAUDE-USAGE-DISPLAY"
// genuinely bottoms out here, so that path is load-bearing, not
// theoretical. Leaves canvas->setFont() at the returned font as a side
// effect (callers immediately draw at it).
static const GFXfont *const HERO_LADDER[] = {&Montserrat48, &Montserrat42, &Montserrat36, &Montserrat24, &Montserrat16};
constexpr int HERO_LADDER_LEN = 5;

static const GFXfont *fitLadderText(const char *text, int16_t maxWidth, char *outStr, size_t outStrSz) {
  copyStr(outStr, outStrSz, text);
  for (int i = 0; i < HERO_LADDER_LEN; i++) {
    canvas->setFont(HERO_LADDER[i]);
    int16_t x1, y1;
    uint16_t w, h;
    canvas->getTextBounds(outStr, 0, 0, &x1, &y1, &w, &h);
    if ((int16_t)w <= maxWidth) return HERO_LADDER[i];
  }
  canvas->setFont(&Montserrat16);
  ellipsizeToWidth(text, maxWidth, outStr, outStrSz);
  return &Montserrat16;
}

static void drawStatusLineWithDot(const char *text, int16_t y, const GFXfont *font, void (*drawDot)(int16_t, int16_t)) {
  canvas->setFont(font);
  int16_t x1, y1;
  uint16_t w, h;
  canvas->getTextBounds(text, 0, 0, &x1, &y1, &w, &h);
  int16_t textLeft = (int16_t)(CX - w / 2);
  if (drawDot) drawDot((int16_t)(textLeft - 12), y);
  drawCenteredText(text, (int16_t)CX, y, font, COL_INK_DIM);
}

// ---------------------------------------------------------------------------
// Vertical layout -- fixed row centres, documentation/display-layout.md
// "Vertical stack". Unlike the old GLCD-based layout, rows no longer need
// to be centered as a dynamic block around CY: every font is a known,
// fixed pixel size, so each row's y is just a constant.
// ---------------------------------------------------------------------------

constexpr int16_t Y_MODEL_CHIP = 145;
constexpr int16_t Y_SESSION_PIPS = 180;
constexpr int16_t Y_HERO = 215;
constexpr int16_t Y_SUBLINE = 250;
constexpr int16_t Y_STATUS = 274;
// Feed tap page: FEED_ROWS rows centred on CY, below the model chip's pill
// (bottom edge 160) -- 183 -> 209 -> 235 -> 261 -> 287.
constexpr int FEED_ROWS = 5;
constexpr int16_t Y_FEED0 = 183;
constexpr int16_t Y_FEED_PITCH = 26;

// Hold-gesture overlay (drawFaceHold()) -- unlike the rows above, the two
// value rows are NOT a fixed font size: they auto-fit HERO_LADDER per
// string (see drawFaceHold()), so these four centres are chosen with enough
// clearance for the largest plausible rung, not measured against one exact
// glyph height. 176 leaves 16px under the model chip's pill (still drawn
// while holding -- Y_MODEL_CHIP=145, pillH=30, bottom edge 160); the
// remaining three are spaced by a captionHalf+gap+valueHalf budget sized
// for a worst-case 48px value (cap-height 34) so a run of consecutive rows
// never collides even when both values land on the top rung.
constexpr int16_t Y_HOLD_WK_LABEL = 176;
constexpr int16_t Y_HOLD_WK_VALUE = 205;
constexpr int16_t Y_HOLD_H5_LABEL = 238;
constexpr int16_t Y_HOLD_H5_VALUE = 267;

// ---------------------------------------------------------------------------
// Dots / pulses (active/waiting/question/idle activity indicators, and the
// same brightness curves drive the session circles below).
// ---------------------------------------------------------------------------

float dotPhase = 0;   // breathing pulse phase (active dot, 'b' pips) -- 1.8s period
float warnPhase = 0;  // slow pulse phase (waiting dot, 'w' pips) -- 2.0s period
float urgentPhase = 0; // fast/urgent pulse phase (question dot, 'q' pips) -- 0.7s period,
                        // deliberately faster than warnPhase so `question` reads
                        // louder than `waiting` -- display-layout.md "Faces".

static float pulseBrightness(float phase, float period) {
  float t = 0.5f - 0.5f * cosf(fmodf(phase, period) / period * 2.0f * PI);
  return 0.55f + 0.45f * t; // peaks at exactly 1.0 once per `period`, dips to 0.55
}

static void drawBreathingDot(int16_t x, int16_t y) {
  canvas->fillCircle(x, y, 4, scaleColor565(COL_OK, pulseBrightness(dotPhase, 1.8f)));
}

static void drawWaitingDot(int16_t x, int16_t y) {
  canvas->fillCircle(x, y, 4, scaleColor565(COL_WARN, pulseBrightness(warnPhase, 2.0f)));
}

// Fakes the CSS drop-shadow glow with a couple of larger, dimmer circles
// underneath the core dot -- there's no real blur/alpha compositing here.
// Reserved for `question` alone (not `waiting`) so the glow itself is part
// of what makes `question` read as strictly louder -- see drawWaitingDot()
// above, which is a plain dot with no glow.
static void drawQuestionDot(int16_t x, int16_t y) {
  float brightness = pulseBrightness(urgentPhase, 0.7f);
  canvas->fillCircle(x, y, 9, scaleColor565(COL_CRIT, brightness * 0.12f));
  canvas->fillCircle(x, y, 6, scaleColor565(COL_CRIT, brightness * 0.28f));
  canvas->fillCircle(x, y, 4, scaleColor565(COL_CRIT, brightness));
}

static void drawDimDot(int16_t x, int16_t y) {
  canvas->fillCircle(x, y, 4, COL_INK_DIM);
}

// ---------------------------------------------------------------------------
// Model badge -- rounded pill, present in every state except offline.
// Pill background, border, dot, and text all take their colour from the
// model accent -- display-layout.md "Model colours".
// ---------------------------------------------------------------------------

static void drawModelChip() {
  char up[18];
  toUpperCopy(up, sizeof(up), usage.md);
  if (up[0] == '\0') return;

  uint16_t accent = modelAccentColor(up);
  uint16_t chipBg = scaleColor565(accent, 0.10f);
  uint16_t chipBorder = scaleColor565(accent, 0.35f);

  canvas->setFont(&Montserrat16);
  int16_t x1, y1;
  uint16_t tw, th;
  canvas->getTextBounds(up, 0, 0, &x1, &y1, &tw, &th);

  constexpr int16_t dotR = 4;
  constexpr int16_t gap = 8;
  constexpr int16_t padX = 14;
  constexpr int16_t pillH = 30;
  int16_t contentW = (int16_t)(dotR * 2 + gap + tw);
  int16_t pillW = (int16_t)(contentW + padX * 2);
  int16_t pillX = (int16_t)(CX - pillW / 2);
  int16_t pillY = (int16_t)(Y_MODEL_CHIP - pillH / 2);

  canvas->fillRoundRect(pillX, pillY, pillW, pillH, pillH / 2, chipBg);
  canvas->drawRoundRect(pillX, pillY, pillW, pillH, pillH / 2, chipBorder);

  int16_t dotCx = (int16_t)(pillX + padX + dotR);
  int16_t dotCy = Y_MODEL_CHIP;
  canvas->fillCircle(dotCx, dotCy, dotR, accent);

  int16_t textX = (int16_t)(dotCx + dotR + gap);
  int16_t textY = (int16_t)(dotCy - th / 2 - y1);
  canvas->setTextColor(accent);
  canvas->setCursor(textX, textY);
  canvas->println(up);
}

// ---------------------------------------------------------------------------
// Session circles -- one per character of `ag` (one live chat each), capped
// at PIP_DRAW_LIMIT with a "+N" overflow marker, and the chat currently on
// screen (`agi`) haloed. display-layout.md "Session circles".
// ---------------------------------------------------------------------------

constexpr int16_t PIP_PITCH = 26;
constexpr int16_t PIP_R = 8;
constexpr int PIP_DRAW_LIMIT = 6;
constexpr int16_t PIP_OVERFLOW_Y_NUDGE = 2; // see drawSessionPips()

static void drawPip(char c, int16_t x, int16_t y, bool focused) {
  switch (c) {
    case 'b': canvas->fillCircle(x, y, PIP_R, scaleColor565(COL_OK, pulseBrightness(dotPhase, 1.8f))); break;
    case 'q': canvas->fillCircle(x, y, PIP_R, scaleColor565(COL_CRIT, pulseBrightness(urgentPhase, 0.7f))); break;
    case 'w': canvas->fillCircle(x, y, PIP_R, scaleColor565(COL_WARN, pulseBrightness(warnPhase, 2.0f))); break;
    case 'i':
    default: canvas->fillCircle(x, y, PIP_R, COL_INK_DIM); break; // unrecognised char -> renders as 'i'
  }
  // The chat currently on screen wears a halo, so the readout below is
  // always attributable to one specific circle. Two concentric strokes,
  // same reason the old done-ring needed two: a single pixel at this
  // radius on a black panel reads as a smudge rather than a ring.
  if (focused) {
    canvas->drawCircle(x, y, (int16_t)(PIP_R + 3), COL_INK);
    canvas->drawCircle(x, y, (int16_t)(PIP_R + 4), COL_INK);
  }
}

static void drawSessionPips() {
  int n = (int)strlen(usage.ag);
  if (n == 0) return; // nothing sent yet -- draw nothing rather than a placeholder row

  int drawn = n < PIP_DRAW_LIMIT ? n : PIP_DRAW_LIMIT;
  int overflow = usage.agn - drawn;
  bool hasOverflow = overflow > 0;

  char overflowText[8] = "";
  if (hasOverflow) snprintf(overflowText, sizeof(overflowText), "+%d", overflow);

  int slots = drawn + (hasOverflow ? 1 : 0);
  int16_t rowWidth = (int16_t)((slots - 1) * PIP_PITCH);
  int16_t startX = (int16_t)(CX - rowWidth / 2);

  for (int i = 0; i < drawn; i++) {
    // agi can legitimately point past what fits on the row (more live chats
    // than the wire cap, let alone PIP_DRAW_LIMIT) -- then nothing is
    // haloed, which is honest: the chat on screen isn't one of these.
    drawPip(usage.ag[i], (int16_t)(startX + i * PIP_PITCH), Y_SESSION_PIPS, i == usage.agi);
  }
  if (hasOverflow) {
    int16_t tx = (int16_t)(startX + drawn * PIP_PITCH);
    // drawCenteredText()'s bbox math places "+N"'s ink within 1px of dead
    // center on Y_SESSION_PIPS (measured against the font's own glyph
    // metrics) -- but a short numeral string sitting next to much taller
    // circular pips reads as sitting high regardless, because its visual
    // weight (the '+' crossbar, the digits' bowls) concentrates in the
    // upper half of that already-small bbox. PIP_OVERFLOW_Y_NUDGE is an
    // optical correction, tuned by capture against the pip row, not a
    // geometry fix -- see the "+N sits above the pip centreline" note this
    // was written for.
    drawCenteredText(overflowText, tx, (int16_t)(Y_SESSION_PIPS + PIP_OVERFLOW_Y_NUDGE), &Montserrat12, COL_INK_DIM);
  }
}

// ---------------------------------------------------------------------------
// Event feed (tap page) -- five scrolling rows, newest at the bottom, plus a
// 6th "leaving" row that fades out above them while it slides toward (and must
// fully vanish before reaching) the status line. display-layout.md
// "Event feed" / "Scroll".
// ---------------------------------------------------------------------------

static uint16_t feedKindColor(const char *k) {
  if (!strcmp(k, "prompt")) return COL_INK;
  if (!strcmp(k, "reply")) return COL_FEED_REPLY;
  if (!strcmp(k, "tool")) return COL_FEED_TOOL;
  if (!strcmp(k, "agent")) return COL_FEED_AGENT;
  if (!strcmp(k, "done")) return COL_OK;
  if (!strcmp(k, "ask")) return COL_CRIT;
  if (!strcmp(k, "err")) return COL_CRIT;
  if (!strcmp(k, "skill")) return COL_WARN;
  if (!strcmp(k, "todo")) return COL_WARN;
  if (!strcmp(k, "web")) return COL_FEED_WEB;
  if (!strcmp(k, "model")) return COL_FEED_AGENT;
  if (!strcmp(k, "compact")) return COL_INK_DIM;
  return COL_INK_DIM; // unknown kind -- never dropped, just neutral (PROTOCOL.md)
}

constexpr int16_t FEED_MARKER_PX = 6; // "a 6x6 marker square" -- display-layout.md
constexpr int16_t FEED_ROW_GAP_PX = 6;

// Draws one feed row at its *animated* y (`animY`), measuring its ellipsis
// budget from its *nominal* (resting) y -- the budget belongs to the row's
// screen position, not to wherever the animation currently has it.
static void drawFeedRow(const FeedEvent &ev, int16_t nominalY, int16_t animY, float brightness) {
  if (brightness <= 0.0f) return; // fully faded -- nothing to draw

  uint16_t base = feedKindColor(ev.kind);
  uint16_t markColor = scaleColor565(base, brightness);
  uint16_t textColor = scaleColor565(base, brightness);
  uint16_t agentColor = scaleColor565(COL_INK_DIM, brightness);

  canvas->setFont(&Montserrat12);

  bool hasAgent = ev.agent[0] != '\0';
  int16_t agentW = 0;
  if (hasAgent) {
    int16_t ax1, ay1;
    uint16_t aw, ah;
    canvas->getTextBounds(ev.agent, 0, 0, &ax1, &ay1, &aw, &ah);
    agentW = (int16_t)aw;
  }

  int16_t reserved = (int16_t)(FEED_MARKER_PX + FEED_ROW_GAP_PX + (hasAgent ? agentW + FEED_ROW_GAP_PX : 0));
  int16_t maxTextWidth = textBudgetAtY(nominalY) - reserved;
  char fitted[44];
  ellipsizeToWidth(ev.text, maxTextWidth, fitted, sizeof(fitted));

  int16_t x1, y1;
  uint16_t tw, th;
  canvas->getTextBounds(fitted, 0, 0, &x1, &y1, &tw, &th);

  int16_t totalW = (int16_t)(reserved + tw);
  int16_t left = (int16_t)(CX - totalW / 2);

  canvas->fillRect(left, (int16_t)(animY - FEED_MARKER_PX / 2), FEED_MARKER_PX, FEED_MARKER_PX, markColor);
  int16_t cursor = (int16_t)(left + FEED_MARKER_PX + FEED_ROW_GAP_PX);

  if (hasAgent) {
    int16_t ax1, ay1;
    uint16_t aw, ah;
    canvas->getTextBounds(ev.agent, 0, 0, &ax1, &ay1, &aw, &ah);
    canvas->setTextColor(agentColor);
    canvas->setCursor(cursor, (int16_t)(animY - ah / 2 - ay1));
    canvas->println(ev.agent);
    cursor = (int16_t)(cursor + aw + FEED_ROW_GAP_PX);
  }

  canvas->setTextColor(textColor);
  canvas->setCursor(cursor, (int16_t)(animY - th / 2 - y1));
  canvas->println(fitted);
}

// Tap page body (see loop()): replaces hero/status/pet while shown.
static void drawEventFeed() {
  if (feedCount == 0) {
    drawCenteredText("no events yet", (int16_t)CX, (int16_t)CY, &Montserrat16, COL_INK_DIM);
    return;
  }
  // i=-1 is the row leaving off the top (fading to black); i=0..FEED_ROWS-1
  // are the visible rows, oldest at the top. n = "how many events back from
  // the newest" for the content that belongs in slot i right now.
  for (int i = -1; i < FEED_ROWS; i++) {
    int n = FEED_ROWS - 1 - i;
    const FeedEvent *ev = eventFromNewest(n);
    if (!ev) continue;

    int16_t nominalY = (int16_t)(Y_FEED0 + i * Y_FEED_PITCH);
    float brightness;
    if (i == -1) {
      if (scrollT <= 0.0f) continue; // settled -- nothing leaving right now
      brightness = scrollT;          // full color at arrival, fades to black as it exits
    } else if (i == FEED_ROWS - 1) {
      brightness = 1.0f - scrollT;   // black at arrival, fades up to full color settling in
    } else {
      brightness = 1.0f;
    }
    int16_t animY = (int16_t)(nominalY + scrollT * Y_FEED_PITCH);
    drawFeedRow(*ev, nominalY, animY, brightness);
  }
}

// ---------------------------------------------------------------------------
// Desk pet -- mood selection + chroma-keyed blit. Replaces the event feed in
// the lower part of the readout (documentation/desk-pet.md).
// ---------------------------------------------------------------------------

static int petBaseAnim(const char *state) {
  if (!strcmp(state, "offline")) return PET_ANIM_AWAY;
  if (!strcmp(state, "active")) return PET_ANIM_WORK;
  if (!strcmp(state, "waiting")) return PET_ANIM_WAIT;
  if (!strcmp(state, "question")) return PET_ANIM_ASK;
  if (!strcmp(state, "idle")) return usage.idle >= PET_SLEEP_IDLE_SECONDS ? PET_ANIM_SLEEP : PET_ANIM_DOZE;
  return PET_ANIM_SIT;
}

// A pet may omit animations; everything missing plays `sit`.
static int petResolveAnim(int anim) {
  return petDef->anims[anim].frameCount ? anim : PET_ANIM_SIT;
}

static inline uint8_t petPixel(const uint8_t *row, int x) {
  uint8_t b = row[x >> 1];
  return (x & 1) ? (b & 0x0F) : (b >> 4);
}

// Horizontal runs of one colour become one fillRect each at PET_SCALE -- a
// 3x blit costs well under 100 rect fills, trivial next to the QSPI flush.
static void blitPetFrame(const uint8_t *frame, int16_t x0, int16_t y0) {
  for (int y = 0; y < PET_SPRITE_H; y++) {
    const uint8_t *row = frame + y * (PET_SPRITE_W / 2);
    int x = 0;
    while (x < PET_SPRITE_W) {
      uint8_t idx = petPixel(row, x);
      if (!idx) { x++; continue; }
      int run = 1;
      while (x + run < PET_SPRITE_W && petPixel(row, x + run) == idx) run++;
      canvas->fillRect((int16_t)(x0 + x * PET_SCALE), (int16_t)(y0 + y * PET_SCALE),
                       (int16_t)(run * PET_SCALE), PET_SCALE, petDef->palette[idx]);
      x += run;
    }
  }
}

static void drawPet(const char *state, bool offline, float dt, uint32_t now) {
  int anim;
  bool hold = false;
  if (!offline && petReactAnim >= 0 && (int32_t)(now - petReactUntilMs) < 0) {
    anim = petReactAnim;
    hold = petReactHold;
  } else {
    petReactAnim = -1;
    anim = petBaseAnim(state);
  }
  anim = petResolveAnim(anim);

  if (anim != petPlaying || hold != petPlayingHold) {
    petPlaying = anim;
    petPlayingHold = hold;
    petAnimMs = 0.0f;
  }
  const PetAnimDesc &d = petDef->anims[anim];
  float frameMs = (float)d.frameMs;
  if (anim == PET_ANIM_WORK) {
    // Typing speed follows output speed: 40 tok/s = authored rate.
    float k = usage.tps / 40.0f;
    if (k < 0.5f) k = 0.5f;
    if (k > 2.5f) k = 2.5f;
    frameMs /= k;
  }
  petAnimMs += dt * 1000.0f;
  float cycleMs = frameMs * d.frameCount;
  if (petAnimMs >= cycleMs) petAnimMs = fmodf(petAnimMs, cycleMs);
  int frame = hold ? 0 : (int)(petAnimMs / frameMs);
  if (frame >= d.frameCount) frame = d.frameCount - 1;

  // (The `prompt` reaction arrives here as anim=wait, hold=true: frame 0 of
  // `wait` is the ears-up pose.)
  int16_t x0 = (int16_t)(CX - PET_SPRITE_W * PET_SCALE / 2);
  int16_t y0 = (int16_t)(Y_PET - PET_SPRITE_H * PET_SCALE / 2);
  blitPetFrame(petDef->pixels + (d.firstFrame + frame) * PET_FRAME_BYTES, x0, y0);

  // Sweat drop while a ring is in the red on 5-hour or context usage.
  const PetAnimDesc &tired = petDef->anims[PET_ANIM_TIRED];
  bool isTired = !offline && (usage.h5c >= 2 || usage.ctxc >= 2) && tired.frameCount;
  if (isTired) {
    petOverlayMs += dt * 1000.0f;
    float tCycle = (float)tired.frameMs * tired.frameCount;
    if (petOverlayMs >= tCycle) petOverlayMs = fmodf(petOverlayMs, tCycle);
    int tf = (int)(petOverlayMs / tired.frameMs);
    if (tf >= tired.frameCount) tf = tired.frameCount - 1;
    blitPetFrame(petDef->pixels + (tired.firstFrame + tf) * PET_FRAME_BYTES, x0, y0);
  } else {
    petOverlayMs = 0.0f;
  }
}

// ---------------------------------------------------------------------------
// Center readout -- five mutually exclusive faces, plus the hold overlay.
// ---------------------------------------------------------------------------

static void drawHero(const char *text, uint16_t color) {
  char fitted[44];
  const GFXfont *font = fitLadderText(text, textBudgetAtY(Y_HERO), fitted, sizeof(fitted));
  drawCenteredText(fitted, (int16_t)CX, Y_HERO, font, color);
}

static void drawSubline(const char *text) {
  canvas->setFont(&Montserrat16);
  char fitted[44];
  ellipsizeToWidth(text, textBudgetAtY(Y_SUBLINE), fitted, sizeof(fitted));
  drawCenteredText(fitted, (int16_t)CX, Y_SUBLINE, &Montserrat16, COL_INK_DIM);
}

static void drawStatus(const char *text, void (*dotFn)(int16_t, int16_t)) {
  canvas->setFont(&Montserrat16);
  char fitted[44];
  ellipsizeToWidth(text, textBudgetAtY(Y_STATUS), fitted, sizeof(fitted));
  drawStatusLineWithDot(fitted, Y_STATUS, &Montserrat16, dotFn);
}

static void drawFaceActive() {
  char nameUp[24];
  toUpperCopy(nameUp, sizeof(nameUp), usage.pj);
  drawHero(nameUp, COL_INK);

  char status[24];
  if (usage.tl[0]) snprintf(status, sizeof(status), "%s %ds", usage.tl, usage.ta);
  else snprintf(status, sizeof(status), "active");
  drawStatus(status, drawBreathingDot);
}

static void drawFaceIdle() {
  char nameUp[24];
  toUpperCopy(nameUp, sizeof(nameUp), usage.pj);
  drawHero(nameUp, COL_INK);

  char ageBuf[8];
  formatCompact(usage.idle, ageBuf, sizeof(ageBuf));
  char status[24];
  snprintf(status, sizeof(status), "idle %s", ageBuf);
  drawStatus(status, drawDimDot);
}

// `waiting`: amber banner, project name demoted to the sub-line, amber
// pulse dot -- display-layout.md "Faces". Must read as strictly quieter
// than `question` below (plain dot, slower pulse, amber not red).
static void drawFaceWaiting() {
  drawHero("YOUR TURN", COL_WARN);

  char nameUp[24];
  toUpperCopy(nameUp, sizeof(nameUp), usage.pj);
  drawSubline(nameUp);

  char wait[10];
  formatClockMMSS(usage.idle, wait, sizeof(wait));
  char status[24];
  snprintf(status, sizeof(status), "waiting %s", wait);
  drawStatus(status, drawWaitingDot);
}

// `question`: red banner, faster glowing pulse dot -- the visually louder
// sibling of `waiting` (PROTOCOL.md "question outranks waiting", "Claude is
// blocked on you" but with something specific to answer).
static void drawFaceQuestion() {
  drawHero("ANSWER ME", COL_CRIT);

  char nameUp[24];
  toUpperCopy(nameUp, sizeof(nameUp), usage.pj);
  drawSubline(nameUp);

  char wait[10];
  formatClockMMSS(usage.idle, wait, sizeof(wait));
  char status[24];
  snprintf(status, sizeof(status), "asking %s", wait);
  drawStatus(status, drawQuestionDot);
}

static void drawFaceOffline() {
  // "Last seen" is time since the last genuinely live (non-offline)
  // snapshot, not just the last line of any kind -- the bridge keeps
  // sending lines on a live serial link even while it reports st="offline"
  // (no session found), so lastLineMs alone would read ~0 forever in that
  // case. See lastLiveMs.
  uint32_t sinceMs = haveLiveSnapshot ? millis() - lastLiveMs : millis();
  char ago[8];
  formatCompact((long)(sinceMs / 1000), ago, sizeof(ago));
  char sub[32];
  snprintf(sub, sizeof(sub), "LAST SEEN %s AGO", ago);

  // effectiveState() collapses two different situations into st=="offline"
  // (PROTOCOL.md): the serial link itself being dead, vs. a healthy link
  // whose bridge just found no live Claude Code session. Those read very
  // differently to someone looking at the screen (cable/board problem vs.
  // nothing to show), so split the hero text back out here.
  bool linkDown = !haveLine || millis() - lastLineMs > LINK_TIMEOUT_MS;
  drawHero(linkDown ? "NO SIGNAL" : "NO SESSION", COL_INK_DIM);
  drawSubline(sub);
}

// Full-screen progress for a firmware update in flight, drawn from inside
// otaReceive() -- loop() isn't running, so this owns the whole frame. A
// flush costs ~55ms on the board (CLAUDE.md), so redraw at most twice a
// second rather than per 2KB chunk, which would roughly triple the
// transfer time.
static void drawOtaProgress(uint32_t done, uint32_t total) {
  static uint32_t lastDrawMs = 0;
  uint32_t now = millis();
  if (done < total && now - lastDrawMs < 500) return;
  lastDrawMs = now;

  int pct = total ? (int)((uint64_t)done * 100 / total) : 0;
  canvas->fillScreen(COL_BLACK);
  drawRing(203.0f, 20.0f, pct, 0, 80, 0);
  drawHero("UPDATING", COL_INK);
  char sub[24];
  snprintf(sub, sizeof(sub), "%d%% -- DON'T UNPLUG", pct);
  drawSubline(sub);
  canvas->flush();
}

// The two reset times are the whole reason for holding the screen, so they
// render as large as they fit -- each auto-fit independently down
// HERO_LADDER (same ladder/helper drawHero() uses, see fitLadderText()
// above) against its OWN row's width budget. A short "3:45PM" often lands
// two rungs above an eleven-char "THU 8:00PM", and that asymmetry is
// intentional, not a bug: forcing both to match the smaller fit's size
// would waste width the shorter string doesn't need. Captions stay at
// Montserrat16/COL_INK_DIM -- they're context for the numbers, not the data
// being read.
static void drawFaceHold() {
  const char *wkr = usage.wkr[0] ? usage.wkr : "--";
  const char *h5r = usage.h5r[0] ? usage.h5r : "--";
  char wkrUp[16], h5rUp[16];
  toUpperCopy(wkrUp, sizeof(wkrUp), wkr);
  toUpperCopy(h5rUp, sizeof(h5rUp), h5r);

  char wkrFitted[44], h5rFitted[44];
  const GFXfont *wkrFont =
      fitLadderText(wkrUp, textBudgetAtY(Y_HOLD_WK_VALUE), wkrFitted, sizeof(wkrFitted));
  const GFXfont *h5rFont =
      fitLadderText(h5rUp, textBudgetAtY(Y_HOLD_H5_VALUE), h5rFitted, sizeof(h5rFitted));

  drawCenteredText("WEEKLY RESETS", (int16_t)CX, Y_HOLD_WK_LABEL, &Montserrat16, COL_INK_DIM);
  drawCenteredText(wkrFitted, (int16_t)CX, Y_HOLD_WK_VALUE, wkrFont, COL_INK);
  drawCenteredText("5-HOUR RESETS", (int16_t)CX, Y_HOLD_H5_LABEL, &Montserrat16, COL_INK_DIM);
  drawCenteredText(h5rFitted, (int16_t)CX, Y_HOLD_H5_VALUE, h5rFont, COL_INK);
}

// ---------------------------------------------------------------------------
// Setup
// ---------------------------------------------------------------------------

void setup() {
#if defined(ARDUINO_ARCH_ESP32)
  Serial.setRxBufferSize(OTA_RX_BUFFER); // must precede begin() -- see ota.h
#endif
  Serial.begin(115200);
  Wire.begin(IIC_SDA, IIC_SCL);
  Serial.println("Claude Usage Display starting");

  // No-arg = 40MHz QSPI default. NEVER pass 80000000 -- confirmed to hang
  // this board silently in canvas->begin() (see CLAUDE.md).
  if (!canvas->begin()) {
    Serial.println("canvas->begin() failed!");
  }
  gfx->setBrightness(200);

  // Without this, a long single-line string silently wraps inside
  // getTextBounds() itself (measured: a pangram's reported height nearly
  // doubled, 49px wrapped vs 23px unwrapped) -- every width budget in this
  // file (the hero ladder, sub-line/status ellipsis, feed-row ellipsis)
  // depends on measuring one line at a time, so this has to be off before
  // any of that runs.
  canvas->setTextWrap(false);

  touch.setPins(TP_RESET, TP_INT);
  if (!touch.begin(Wire, CST92XX_SLAVE_ADDRESS, IIC_SDA, IIC_SCL)) {
    Serial.println("CST9217 initialization failed.");
  }

  prefs.begin("clusage", false);
  petDef = petFindByKey(prefs.getInt("pet", 0));
  if (!petDef) petDef = petFind(PET_DEFAULT_ID);

  // After Wire.begin()/touch.begin() -- the ES8311 codec driver rides the
  // same I2C bus those just brought up (see audio.cpp for why it doesn't
  // re-begin() it). audioInit() itself is O(1): it only flips the speaker
  // amp GPIO and starts the audio task, which does the actual I2S/codec
  // bring-up off the critical path.
  audioInit();

  Serial.println("Setup complete");
}

// ---------------------------------------------------------------------------
// Main loop
// ---------------------------------------------------------------------------

static uint32_t lastFrameMs = 0;

constexpr uint32_t HOLD_MIN_MS = 250;   // press shorter than this = tap, longer = hold
constexpr uint32_t FEED_PAGE_MS = 10000; // feed page auto-returns after this
static bool prevTouched = false;
static uint32_t pressStartMs = 0;
static bool feedPage = false;
static uint32_t feedPageSinceMs = 0;

// Beep edge-detection baseline -- see the "Notification beeps" block in
// loop(). Starts at "offline" (state's own pre-link default) / "" (usage.pj
// before any snapshot) so the very first evaluated transition is judged
// against a state nothing can spuriously match into waiting/question.
static char prevBeepSt[10] = "offline";
static char prevBeepPj[24] = "";

// FPS + section timing, printed to Serial once/sec -- Reads 0 under the sim's virtual clock; only
// meaningful in windowed/realtime mode or on real hardware.
static uint32_t fpsFrameCount = 0;
static uint32_t fpsWindowStartMs = 0;
static uint32_t ringsUs = 0, faceUs = 0, flushUs = 0;

void loop() {
  uint32_t now = millis();
  if (lastFrameMs == 0) lastFrameMs = now;
  float dt = (now - lastFrameMs) / 1000.0f;
  if (dt > 0.05f) dt = 0.05f;
  lastFrameMs = now;

  while (Serial.available()) feedSerialByte((char)Serial.read());

  dotPhase += dt;
  if (dotPhase > 1.8f) dotPhase -= 1.8f;
  warnPhase += dt;
  if (warnPhase > 2.0f) warnPhase -= 2.0f;
  urgentPhase += dt;
  if (urgentPhase > 0.7f) urgentPhase -= 0.7f;
  if (scrollT > 0.0f) {
    scrollT -= dt / FEED_SCROLL_DURATION;
    if (scrollT < 0.0f) scrollT = 0.0f;
  }

  // Tap vs hold: a press released before HOLD_MIN_MS toggles the feed page;
  // a press past it shows the reset-times overlay (so a tap never flashes it).
  uint8_t n = touch.getPoint(touchX, touchY, 1);
  bool touched = n > 0;
  if (touched && !prevTouched) pressStartMs = now;
  bool holding = touched && now - pressStartMs >= HOLD_MIN_MS; // works from any face
  if (!touched && prevTouched && now - pressStartMs < HOLD_MIN_MS) {
    feedPage = !feedPage;
    feedPageSinceMs = now;
  }
  prevTouched = touched;
  if (feedPage && now - feedPageSinceMs >= FEED_PAGE_MS) feedPage = false;

  const char *state = effectiveState();
  bool offline = !strcmp(state, "offline");
  bool idleState = !strcmp(state, "idle");
  bool waitingState = !strcmp(state, "waiting");
  bool questionState = !strcmp(state, "question");
  int dimMode = offline ? 2 : (idleState ? 1 : 0);

  // Notification beeps -- edge-detected on `state` transitioning into
  // waiting ("your turn", session finished) or question. `prevBeepSt`
  // starts at "offline" (state's own default, via effectiveState(), before
  // the first line ever arrives), so the very first real transition is
  // always judged against an "offline" baseline and the wasOffline check
  // below suppresses it -- "no beep on the very first snapshot after the
  // link comes up" falls out of that for free, no separate boot flag
  // needed.
  {
    bool stChanged = strcmp(state, prevBeepSt) != 0;
    bool pjChanged = strcmp(usage.pj, prevBeepPj) != 0;
    bool wasOffline = !strcmp(prevBeepSt, "offline");
    // Suppress on: no change: held state, not a transition; pj changed
    // alongside st -- PROTOCOL.md carries no session id, so a project
    // change is the only signal that the bridge switched to a *different*
    // live session rather than this one changing state; wasOffline -- the
    // just-recovered link's first state is a resumption, not a fresh
    // transition (this also covers process boot, see above).
    if (stChanged && !pjChanged && !wasOffline) {
      if (waitingState) audioRequestBeep(BEEP_FINISH);
      else if (questionState) audioRequestBeep(BEEP_QUESTION);
    }
    copyStr(prevBeepSt, sizeof(prevBeepSt), state);
    copyStr(prevBeepPj, sizeof(prevBeepPj), usage.pj);
  }

  // While offline, hold the rings at their last genuinely live fill --
  // usage.wk/h5/ctx may have been overwritten by a since-arrived
  // offline-flagged snapshot (bridge still linked, just no session found),
  // which must not zero/change what the ghosted rings show. See liveWk/etc.
  // Same freeze applies to the colour tier as to the fill percentage: an
  // offline-flagged snapshot must not overwrite what the ghosted rings show.
  int wkPct, h5Pct, ctxPct;
  int wkTier, h5Tier, ctxTier;
  if (offline) {
    wkPct = liveWk < 0 ? 0 : liveWk;
    h5Pct = liveH5 < 0 ? 0 : liveH5;
    ctxPct = liveCtx < 0 ? 0 : liveCtx;
    wkTier = liveWkc;
    h5Tier = liveH5c;
    ctxTier = liveCtxc;
  } else {
    wkPct = usage.wk < 0 ? 0 : usage.wk;
    h5Pct = usage.h5 < 0 ? 0 : usage.h5;
    ctxPct = usage.ctx < 0 ? 0 : usage.ctx;
    wkTier = usage.wkc;
    h5Tier = usage.h5c;
    ctxTier = usage.ctxc;
  }

  canvas->fillScreen(COL_BLACK);

  uint32_t t0 = micros();
  // fallbackCritAt: 80 for the allocation rings' old magnitude thresholds,
  // 75 for context (requirements.md) -- only used when tier is absent (-1).
  drawRing(203.0f, 20.0f, wkPct, wkTier, 80, dimMode);
  drawRing(180.0f, 18.0f, h5Pct, h5Tier, 80, dimMode);
  drawRing(159.0f, 16.0f, ctxPct, ctxTier, 75, dimMode);
  uint32_t t1 = micros();

  if (!offline) drawModelChip();
  // Pips are hidden while held or on the feed page, and need a live session
  // to mean anything, so offline hides them too -- display-layout.md "Faces".
  if (!offline && !holding && !feedPage) drawSessionPips();

  if (holding) {
    drawFaceHold();
  } else if (feedPage) {
    drawEventFeed(); // works offline too: shows whatever was buffered
  } else if (offline) {
    drawFaceOffline();
  } else if (questionState) {
    drawFaceQuestion();
  } else if (waitingState) {
    drawFaceWaiting();
  } else if (idleState) {
    drawFaceIdle();
  } else { // "active" (also the fallback for any unrecognized st)
    drawFaceActive();
  }

  if (!holding && !feedPage) drawPet(state, offline, dt, now);
  uint32_t t2 = micros();

  canvas->flush();
  uint32_t t3 = micros();

  fpsFrameCount++;
  ringsUs += t1 - t0;
  faceUs += t2 - t1;
  flushUs += t3 - t2;
  if (now - fpsWindowStartMs >= 1000) {
    uint32_t n2 = fpsFrameCount ? fpsFrameCount : 1;
    Serial.printf("fps:%lu  rings:%lu face:%lu flush:%lu (us/frame)\n",
                  (unsigned long)fpsFrameCount, (unsigned long)(ringsUs / n2),
                  (unsigned long)(faceUs / n2), (unsigned long)(flushUs / n2));
    fpsFrameCount = 0;
    ringsUs = faceUs = flushUs = 0;
    fpsWindowStartMs = now;
  }

  // Frame pacing off measured dt, delay(1) floor so the FreeRTOS idle task
  // always runs and the Task Watchdog stays happy (see CLAUDE.md).
  uint32_t frameMs = millis() - now;
  int32_t remain = 16 - (int32_t)frameMs;
  delay(remain > 1 ? remain : 1);
}
