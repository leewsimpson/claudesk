// sim_main.cpp -- desktop host for a firmware project's sketch (src/main.cpp)
// compiled against the Arduino compatibility shim. Owns the Win32 window,
// the headless frame dumper, input (mouse/keyboard/script), and the CLI.
//
// The panel is project-specific (size + round/square shape); it is
// configured via --panel/--shape (see parseArgs below) rather than
// hardcoded, so this host works for any project's sketch.
//
// See sim_host.h for the full contract with the shim side. This file must
// never include <Arduino.h> or any Arduino_GFX header -- Arduino's min/max
// macros would break the standard-library code below.

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define UNICODE
#define _UNICODE
#include <windows.h>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "sim_host.h"
#include "png_write.h"

// ---------------------------------------------------------------------------
// Panel shape
// ---------------------------------------------------------------------------

enum class PanelShape { Round, Square };

static bool parseShape(const std::string &s, PanelShape &out) {
  if (s == "round") { out = PanelShape::Round; return true; }
  if (s == "square") { out = PanelShape::Square; return true; }
  return false;
}

// ---------------------------------------------------------------------------
// Round-panel presentation helper
// ---------------------------------------------------------------------------
// Round panels are circular -- corners of the square framebuffer are
// off-panel and never lit. This is the one place that fact is encoded; both
// the window blit and the PNG writer path route through it so a screenshot
// looks exactly like the window. Square panels skip this and present the
// raw framebuffer unmodified.

static uint16_t rgb888to565(uint8_t r, uint8_t g, uint8_t b) {
  uint8_t r5 = (uint8_t)((r * 31 + 127) / 255);
  uint8_t g6 = (uint8_t)((g * 63 + 127) / 255);
  uint8_t b5 = (uint8_t)((b * 31 + 127) / 255);
  return (uint16_t)((r5 << 11) | (g6 << 5) | b5);
}

// Mutates `fb` (RGB565, w*h, row-major) in place: for a round panel, pixels
// outside the circle inscribed in the frame's actual w x h go near-black
// (#0A0A0C), with a 2px dark-grey (#3A3A40) ring right at the boundary to
// read as a bezel. No-op for a square panel. The radius is always derived
// from the frame actually submitted, never from a configured/expected size.
static void applyRoundMask(std::vector<uint16_t> &fb, int w, int h, PanelShape shape) {
  if (shape == PanelShape::Square) return;
  static const uint16_t maskColor = rgb888to565(0x0A, 0x0A, 0x0C);
  static const uint16_t ringColor = rgb888to565(0x3A, 0x3A, 0x40);
  const float cx = (w - 1) / 2.0f;
  const float cy = (h - 1) / 2.0f;
  const float rOuter = std::min(w, h) / 2.0f;
  for (int y = 0; y < h; y++) {
    float dy = y - cy;
    for (int x = 0; x < w; x++) {
      float dx = x - cx;
      float d = sqrtf(dx * dx + dy * dy);
      if (d > rOuter) {
        fb[(size_t)y * w + x] = maskColor;
      } else if (d > rOuter - 2.0f) {
        fb[(size_t)y * w + x] = ringColor;
      }
    }
  }
}

static inline int clampi(int v, int lo, int hi) { return v < lo ? lo : (v > hi ? hi : v); }

// ---------------------------------------------------------------------------
// Panel configuration -- from --panel/--shape. g_panelW/H start out equal to
// the --panel value and are the "effective" dims used for window sizing,
// title, default touch point, and clamping. onFrame() below corrects them
// (once) if the sketch's real first frame disagrees.
// ---------------------------------------------------------------------------

static int g_panelW = 466, g_panelH = 466;
static PanelShape g_shape = PanelShape::Round;
static bool g_dimsChecked = false;
static bool g_needsResize = false; // windowed mode: OS window must catch up to g_panelW/H

// ---------------------------------------------------------------------------
// Frame sink -- the shim's canvas->flush() lands here
// ---------------------------------------------------------------------------

static std::vector<uint16_t> g_frameBuf;
static int g_frameW = 0, g_frameH = 0;
static bool g_newFrameReady = false;

static void onFrame(const uint16_t *fb, int16_t w, int16_t h, void *user) {
  (void)user;
  if (!g_dimsChecked) {
    g_dimsChecked = true;
    if (w != g_panelW || h != g_panelH) {
      fprintf(stderr,
              "warning: sketch flushed %dx%d frames but --panel is %dx%d; using %dx%d\n",
              (int)w, (int)h, g_panelW, g_panelH, (int)w, (int)h);
      // The sketch is the source of truth from here on -- masking,
      // presentation, and (in windowed mode) the OS window all follow it.
      g_panelW = w;
      g_panelH = h;
      g_needsResize = true;
    }
  }
  g_frameW = w;
  g_frameH = h;
  g_frameBuf.assign(fb, fb + (size_t)w * h);
  g_newFrameReady = true;
}

// Applies the round mask to a fresh copy of the latest frame and writes it
// out as a PNG. Shared by --script screenshots, the 'S' key, and headless
// frame capture -- this is the "PNG writer path" the mask helper above talks
// about.
static bool writeMaskedPng(const char *path) {
  if (g_frameW <= 0 || g_frameH <= 0) return false;
  std::vector<uint16_t> masked = g_frameBuf;
  applyRoundMask(masked, g_frameW, g_frameH, g_shape);
  return writePng565(path, masked.data(), g_frameW, g_frameH);
}

// ---------------------------------------------------------------------------
// Serial sink
// ---------------------------------------------------------------------------

static void printSerialSink(const char *line, void *user) {
  (void)user;
  printf("[serial] %s\n", line);
  fflush(stdout);
}

static void quietSerialSink(const char *line, void *user) {
  (void)line;
  (void)user;
}

// ---------------------------------------------------------------------------
// Input script (--script FILE) -- shared by windowed and headless mode
// ---------------------------------------------------------------------------

struct ScriptEvent {
  uint64_t timeMs;
  enum Cmd { DOWN, UP, QUIT } cmd;
  int16_t x, y;
};

// defaultX/defaultY are the coordinates used for `down`/`tap`/`up` lines
// that omit explicit coordinates -- the panel centre, per the current
// --panel size (see the call site in main()).
static bool loadScript(const std::string &path, std::vector<ScriptEvent> &events, std::string &err,
                        int defaultX, int defaultY) {
  std::ifstream f(path);
  if (!f) {
    err = "cannot open script file: " + path;
    return false;
  }
  std::string line;
  int lineNo = 0;
  while (std::getline(f, line)) {
    lineNo++;
    size_t hashPos = line.find('#');
    if (hashPos != std::string::npos) line = line.substr(0, hashPos);
    size_t start = line.find_first_not_of(" \t\r\n");
    if (start == std::string::npos) continue; // blank/comment-only line
    size_t end = line.find_last_not_of(" \t\r\n");
    line = line.substr(start, end - start + 1);

    std::istringstream iss(line);
    uint64_t ms;
    std::string cmd;
    if (!(iss >> ms >> cmd)) {
      err = "malformed script line " + std::to_string(lineNo) + ": " + line;
      return false;
    }
    if (cmd == "down" || cmd == "tap") {
      int x = defaultX, y = defaultY;
      iss >> x >> y; // optional; leaves defaults if absent
      events.push_back(ScriptEvent{ms, ScriptEvent::DOWN, (int16_t)x, (int16_t)y});
      if (cmd == "tap") {
        events.push_back(ScriptEvent{ms + 60, ScriptEvent::UP, (int16_t)x, (int16_t)y});
      }
    } else if (cmd == "up") {
      events.push_back(ScriptEvent{ms, ScriptEvent::UP, (int16_t)defaultX, (int16_t)defaultY});
    } else if (cmd == "quit") {
      events.push_back(ScriptEvent{ms, ScriptEvent::QUIT, 0, 0});
    } else {
      err = "unknown script command '" + cmd + "' at line " + std::to_string(lineNo);
      return false;
    }
  }
  // Spec requires the file to already be sorted ascending; stable_sort here
  // is just cheap insurance (also fixes up the synthetic tap->up events,
  // which are appended out of order relative to later lines).
  std::stable_sort(events.begin(), events.end(),
                    [](const ScriptEvent &a, const ScriptEvent &b) { return a.timeMs < b.timeMs; });
  return true;
}

static std::vector<ScriptEvent> g_scriptEvents;
static size_t g_scriptCursor = 0;
static bool g_running = true;

// Processes every script event whose time has arrived, called at the top of
// each frame (before loop()) in both windowed and headless mode.
static void processScriptEvents() {
  uint64_t nowMs = sim::nowMicros() / 1000;
  while (g_scriptCursor < g_scriptEvents.size() && g_scriptEvents[g_scriptCursor].timeMs <= nowMs) {
    const ScriptEvent &e = g_scriptEvents[g_scriptCursor++];
    switch (e.cmd) {
      case ScriptEvent::DOWN:
        sim::setTouch(true, e.x, e.y);
        break;
      case ScriptEvent::UP:
        sim::setTouch(false, e.x, e.y);
        break;
      case ScriptEvent::QUIT:
        g_running = false;
        return;
    }
  }
}

// ---------------------------------------------------------------------------
// Serial RX input (--serial-in FILE, --serial-tail FILE)
// ---------------------------------------------------------------------------
// Two independent feeds into sim::pushSerialRx(), both optional and usable
// together:
//
//   --serial-in FILE    a timestamped replay script -- deterministic, works
//                        under the virtual clock, checked once per frame
//                        against sim::nowMicros() exactly like the touch
//                        --script above.
//   --serial-tail FILE  realtime tailing of a file another process (e.g. a
//                        Python bridge) appends to -- polled once per frame
//                        via raw Win32 file I/O so it never locks the file
//                        against that writer.

struct SerialInEvent {
  uint64_t timeMs;
  std::string payload; // verbatim line content, newline NOT included
};

// Format: "<ms> <payload>", payload is everything after the first space,
// taken verbatim (so a JSON payload's own '#' doesn't get mistaken for a
// comment marker -- only a line whose first non-space character is '#' is
// treated as a comment). Blank lines are skipped.
static bool loadSerialInScript(const std::string &path, std::vector<SerialInEvent> &events,
                                std::string &err) {
  std::ifstream f(path);
  if (!f) {
    err = "cannot open --serial-in file: " + path;
    return false;
  }
  std::string line;
  int lineNo = 0;
  while (std::getline(f, line)) {
    lineNo++;
    if (!line.empty() && line.back() == '\r') line.pop_back(); // CRLF files
    size_t start = line.find_first_not_of(" \t");
    if (start == std::string::npos) continue; // blank line
    if (line[start] == '#') continue;         // comment line

    size_t i = start;
    while (i < line.size() && isdigit((unsigned char)line[i])) i++;
    if (i == start || i >= line.size() || line[i] != ' ') {
      err = "malformed --serial-in line " + std::to_string(lineNo) + ": " + line;
      return false;
    }
    uint64_t ms = strtoull(line.substr(start, i - start).c_str(), nullptr, 10);
    std::string payload = line.substr(i + 1); // rest of line, verbatim
    events.push_back(SerialInEvent{ms, payload});
  }
  // File is spec'd to already be ascending; stable_sort is cheap insurance.
  std::stable_sort(events.begin(), events.end(),
                    [](const SerialInEvent &a, const SerialInEvent &b) { return a.timeMs < b.timeMs; });
  return true;
}

static std::vector<SerialInEvent> g_serialInEvents;
static size_t g_serialInCursor = 0;

// Pushes every --serial-in event whose time has arrived, called at the top
// of each frame in both windowed and headless mode -- mirrors
// processScriptEvents() so replay stays bit-identical under the virtual
// clock.
static void processSerialInEvents() {
  uint64_t nowMs = sim::nowMicros() / 1000;
  while (g_serialInCursor < g_serialInEvents.size() && g_serialInEvents[g_serialInCursor].timeMs <= nowMs) {
    const SerialInEvent &e = g_serialInEvents[g_serialInCursor++];
    std::string withNl = e.payload + "\n";
    sim::pushSerialRx(withNl.data(), withNl.size());
  }
}

static std::string g_serialTailPath;
static uint64_t g_serialTailOffset = 0;

// Polls --serial-tail's file once per frame for bytes appended since the
// last poll. Opened with FILE_SHARE_READ|WRITE|DELETE so a concurrently
// writing process (the Python bridge) is never blocked by us holding the
// handle. Missing file is not an error -- it may simply not exist yet.
static void pollSerialTail() {
  if (g_serialTailPath.empty()) return;
  HANDLE h = CreateFileA(g_serialTailPath.c_str(), GENERIC_READ,
                          FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, nullptr, OPEN_EXISTING,
                          FILE_ATTRIBUTE_NORMAL, nullptr);
  if (h == INVALID_HANDLE_VALUE) return; // doesn't exist yet (or transient) -- keep polling

  LARGE_INTEGER size;
  if (!GetFileSizeEx(h, &size)) {
    CloseHandle(h);
    return;
  }
  uint64_t curSize = (uint64_t)size.QuadPart;
  if (curSize < g_serialTailOffset) {
    g_serialTailOffset = 0; // file shrank -- truncated/recreated, restart from the top
  }
  if (curSize > g_serialTailOffset) {
    LARGE_INTEGER pos;
    pos.QuadPart = (LONGLONG)g_serialTailOffset;
    SetFilePointerEx(h, pos, nullptr, FILE_BEGIN);
    uint64_t toRead = curSize - g_serialTailOffset;
    std::vector<char> buf(toRead);
    DWORD bytesRead = 0;
    if (ReadFile(h, buf.data(), (DWORD)toRead, &bytesRead, nullptr) && bytesRead > 0) {
      sim::pushSerialRx(buf.data(), bytesRead);
      g_serialTailOffset += bytesRead;
    }
  }
  CloseHandle(h);
}

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

struct Options {
  bool headless = false;
  int frames = 120;
  int dtMs = 16;
  int every = 1;
  std::string outDir = "sim/out";
  int scale = 1;
  std::string scriptFile;
  uint32_t seed = 1;
  bool nvsExplicit = false;
  bool nvsNone = false;
  std::string nvsFile;
  bool quiet = false;
  int panelW = 466;
  int panelH = 466;
  PanelShape shape = PanelShape::Round;
  std::string serialInFile;
  std::string serialTailFile;
};

static const char *kUsage =
    "sim [options]\n"
    "  --headless          no window; run --frames frames and exit\n"
    "  --frames N          frames to run in headless mode (default 120)\n"
    "  --dt MS             virtual ms per frame in headless mode (default 16)\n"
    "  --every K           write every K-th frame in headless mode (default 1)\n"
    "  --out DIR           output directory for PNGs (default: sim/out)\n"
    "  --scale N           integer window scale, windowed mode (default 1)\n"
    "  --panel WxH         panel size in pixels (default 466x466)\n"
    "  --shape round|square panel shape: round mask+bezel, or raw/square (default round)\n"
    "  --script FILE       input script (see README)\n"
    "  --serial-in FILE    timestamped serial RX replay script (see README)\n"
    "  --serial-tail FILE  poll FILE for appended bytes, push into serial RX\n"
    "  --seed N            PRNG seed (default 1)\n"
    "  --nvs FILE          preferences file (default <out>/nvs.txt; `--nvs none` = memory only)\n"
    "  --quiet             suppress [serial] lines\n"
    "  -h, --help          print this\n";

enum class ParseResult { Ok, Help, Error };

// Parses "<int>x<int>" (e.g. "466x466"); rejects anything else, including
// negative/zero dimensions or a missing 'x'.
static bool parsePanelSize(const std::string &s, int &w, int &h) {
  size_t xpos = s.find('x');
  if (xpos == std::string::npos) xpos = s.find('X');
  if (xpos == std::string::npos || xpos == 0 || xpos + 1 >= s.size()) return false;
  std::string wStr = s.substr(0, xpos), hStr = s.substr(xpos + 1);
  for (char c : wStr) if (!isdigit((unsigned char)c)) return false;
  for (char c : hStr) if (!isdigit((unsigned char)c)) return false;
  int wv = atoi(wStr.c_str());
  int hv = atoi(hStr.c_str());
  if (wv <= 0 || hv <= 0) return false;
  w = wv;
  h = hv;
  return true;
}

static ParseResult parseArgs(int argc, char **argv, Options &opt) {
  for (int i = 1; i < argc; i++) {
    std::string a = argv[i];
    auto needValue = [&](const char *flag) -> const char * {
      if (i + 1 >= argc) {
        fprintf(stderr, "error: %s requires a value\n", flag);
        return nullptr;
      }
      return argv[++i];
    };
    if (a == "--headless") {
      opt.headless = true;
    } else if (a == "--frames") {
      const char *v = needValue("--frames"); if (!v) return ParseResult::Error;
      opt.frames = atoi(v);
    } else if (a == "--dt") {
      const char *v = needValue("--dt"); if (!v) return ParseResult::Error;
      opt.dtMs = atoi(v);
    } else if (a == "--every") {
      const char *v = needValue("--every"); if (!v) return ParseResult::Error;
      opt.every = atoi(v);
    } else if (a == "--out") {
      const char *v = needValue("--out"); if (!v) return ParseResult::Error;
      opt.outDir = v;
    } else if (a == "--scale") {
      const char *v = needValue("--scale"); if (!v) return ParseResult::Error;
      opt.scale = atoi(v);
    } else if (a == "--panel") {
      const char *v = needValue("--panel"); if (!v) return ParseResult::Error;
      if (!parsePanelSize(v, opt.panelW, opt.panelH)) {
        fprintf(stderr, "error: --panel value must be like 466x466 (got '%s')\n", v);
        return ParseResult::Error;
      }
    } else if (a == "--shape") {
      const char *v = needValue("--shape"); if (!v) return ParseResult::Error;
      if (!parseShape(v, opt.shape)) {
        fprintf(stderr, "error: --shape must be 'round' or 'square' (got '%s')\n", v);
        return ParseResult::Error;
      }
    } else if (a == "--script") {
      const char *v = needValue("--script"); if (!v) return ParseResult::Error;
      opt.scriptFile = v;
    } else if (a == "--serial-in") {
      const char *v = needValue("--serial-in"); if (!v) return ParseResult::Error;
      opt.serialInFile = v;
    } else if (a == "--serial-tail") {
      const char *v = needValue("--serial-tail"); if (!v) return ParseResult::Error;
      opt.serialTailFile = v;
    } else if (a == "--seed") {
      const char *v = needValue("--seed"); if (!v) return ParseResult::Error;
      opt.seed = (uint32_t)strtoul(v, nullptr, 10);
    } else if (a == "--nvs") {
      const char *v = needValue("--nvs"); if (!v) return ParseResult::Error;
      opt.nvsExplicit = true;
      if (std::string(v) == "none") opt.nvsNone = true; else opt.nvsFile = v;
    } else if (a == "--quiet") {
      opt.quiet = true;
    } else if (a == "-h" || a == "--help") {
      return ParseResult::Help;
    } else {
      fprintf(stderr, "error: unknown option '%s'\n", a.c_str());
      return ParseResult::Error;
    }
  }
  if (opt.every < 1) opt.every = 1;
  if (opt.scale < 1) opt.scale = 1;
  if (opt.frames < 0) opt.frames = 0;
  if (opt.dtMs < 0) opt.dtMs = 0;
  return ParseResult::Ok;
}

// mkdir -p, roughly: create every path component in turn, ignoring failures
// (already-exists, drive roots, etc.) -- good enough for an output directory.
static void ensureDirRecursive(const std::string &path) {
  std::string cur;
  for (size_t i = 0; i <= path.size(); i++) {
    if (i == path.size() || path[i] == '/' || path[i] == '\\') {
      if (!cur.empty() && cur != ".") CreateDirectoryA(cur.c_str(), nullptr);
      if (i < path.size()) cur.push_back(path[i]);
    } else {
      cur.push_back(path[i]);
    }
  }
}

// ---------------------------------------------------------------------------
// Windowed mode
// ---------------------------------------------------------------------------

static int g_scale = 1;
static bool g_mouseDown = false, g_spaceDown = false;
static int g_touchX = 0, g_touchY = 0; // set to panel centre in runWindowed()
static bool g_wantScreenshot = false;
static int g_shotCounter = 0;
static std::string g_outDir;

// RGB565 -> top-down 32bpp BGRX, cached and refreshed only when a new frame
// arrives so WM_PAINT (e.g. after alt-tab) is a cheap re-blit, not a re-mask.
static std::vector<uint8_t> g_bgrx;
static int g_bgrxW = 0, g_bgrxH = 0;

static void refreshWindowBuffer() {
  std::vector<uint16_t> masked = g_frameBuf;
  applyRoundMask(masked, g_frameW, g_frameH, g_shape);
  g_bgrx.resize((size_t)g_frameW * g_frameH * 4);
  for (size_t i = 0; i < (size_t)g_frameW * g_frameH; i++) {
    uint16_t c = masked[i];
    uint8_t r5 = (c >> 11) & 0x1F, g6 = (c >> 5) & 0x3F, b5 = c & 0x1F;
    g_bgrx[i * 4 + 0] = (uint8_t)((b5 * 255 + 15) / 31);
    g_bgrx[i * 4 + 1] = (uint8_t)((g6 * 255 + 31) / 63);
    g_bgrx[i * 4 + 2] = (uint8_t)((r5 * 255 + 15) / 31);
    g_bgrx[i * 4 + 3] = 0;
  }
  g_bgrxW = g_frameW;
  g_bgrxH = g_frameH;
}

static void presentFrame(HDC hdc) {
  if (g_bgrx.empty() || g_bgrxW <= 0 || g_bgrxH <= 0) return;
  BITMAPINFO bmi = {};
  bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
  bmi.bmiHeader.biWidth = g_bgrxW;
  bmi.bmiHeader.biHeight = -g_bgrxH; // negative = top-down
  bmi.bmiHeader.biPlanes = 1;
  bmi.bmiHeader.biBitCount = 32;
  bmi.bmiHeader.biCompression = BI_RGB;
  SetStretchBltMode(hdc, COLORONCOLOR); // nearest-neighbour, no smoothing
  StretchDIBits(hdc, 0, 0, g_bgrxW * g_scale, g_bgrxH * g_scale, 0, 0, g_bgrxW, g_bgrxH,
                g_bgrx.data(), &bmi, DIB_RGB_COLORS, SRCCOPY);
}

static void updateTouch() {
  bool down = g_mouseDown || g_spaceDown;
  sim::setTouch(down, (int16_t)g_touchX, (int16_t)g_touchY);
}

// lParam's low/high 16 bits as signed client coordinates -- the manual
// equivalent of GET_X/Y_LPARAM, to avoid pulling in <windowsx.h>.
static inline int lparamX(LPARAM lParam) { return (int16_t)(lParam & 0xFFFF); }
static inline int lparamY(LPARAM lParam) { return (int16_t)((lParam >> 16) & 0xFFFF); }

static LRESULT CALLBACK WndProc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
  switch (msg) {
    case WM_LBUTTONDOWN:
      g_touchX = clampi(lparamX(lParam) / g_scale, 0, g_panelW - 1);
      g_touchY = clampi(lparamY(lParam) / g_scale, 0, g_panelH - 1);
      g_mouseDown = true;
      updateTouch();
      return 0;
    case WM_LBUTTONUP:
      g_mouseDown = false;
      updateTouch();
      return 0;
    case WM_MOUSEMOVE:
      if (g_mouseDown) {
        g_touchX = clampi(lparamX(lParam) / g_scale, 0, g_panelW - 1);
        g_touchY = clampi(lparamY(lParam) / g_scale, 0, g_panelH - 1);
        updateTouch();
      }
      return 0;
    case WM_KEYDOWN:
      if (wParam == VK_SPACE) {
        if (!(lParam & (1 << 30))) { // ignore auto-repeat
          g_spaceDown = true;
          updateTouch();
        }
      } else if (wParam == VK_ESCAPE) {
        g_running = false;
      } else if (wParam == 'S') {
        if (!(lParam & (1 << 30))) g_wantScreenshot = true;
      }
      return 0;
    case WM_KEYUP:
      if (wParam == VK_SPACE) {
        g_spaceDown = false;
        updateTouch();
      }
      return 0;
    case WM_PAINT: {
      PAINTSTRUCT ps;
      HDC hdc = BeginPaint(hwnd, &ps);
      presentFrame(hdc);
      EndPaint(hwnd, &ps);
      return 0;
    }
    case WM_CLOSE:
      g_running = false;
      DestroyWindow(hwnd);
      return 0;
    case WM_DESTROY:
      PostQuitMessage(0);
      return 0;
  }
  return DefWindowProcW(hwnd, msg, wParam, lParam);
}

// Builds the window title base (without the live-fps suffix) from the
// current effective panel dims/shape. Called at window creation and again
// whenever onFrame() corrects the effective dims to match the sketch.
static std::wstring buildTitleBase() {
  const wchar_t *shapeW = (g_shape == PanelShape::Round) ? L"round" : L"square";
  wchar_t buf[96];
  swprintf(buf, 96, L"%dx%d %ls panel sim", g_panelW, g_panelH, shapeW);
  return buf;
}

static int runWindowed(const Options &opt) {
  g_scale = opt.scale;
  g_outDir = opt.outDir;
  g_touchX = g_panelW / 2;
  g_touchY = g_panelH / 2;

  const wchar_t *CLASS_NAME = L"SimWindowClass";
  WNDCLASSEXW wc = {};
  wc.cbSize = sizeof(wc);
  wc.style = CS_HREDRAW | CS_VREDRAW;
  wc.lpfnWndProc = WndProc;
  wc.hInstance = GetModuleHandleW(nullptr);
  wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
  wc.hbrBackground = (HBRUSH)GetStockObject(BLACK_BRUSH);
  wc.lpszClassName = CLASS_NAME;
  RegisterClassExW(&wc);

  DWORD style = WS_OVERLAPPEDWINDOW & ~WS_THICKFRAME & ~WS_MAXIMIZEBOX;
  RECT rc = {0, 0, g_panelW * opt.scale, g_panelH * opt.scale};
  AdjustWindowRect(&rc, style, FALSE);

  std::wstring titleBase = buildTitleBase();
  HWND hwnd = CreateWindowExW(0, CLASS_NAME, titleBase.c_str(), style, CW_USEDEFAULT, CW_USEDEFAULT,
                               rc.right - rc.left, rc.bottom - rc.top, nullptr, nullptr,
                               wc.hInstance, nullptr);
  if (!hwnd) {
    fprintf(stderr, "error: failed to create window\n");
    return 1;
  }
  ShowWindow(hwnd, SW_SHOW);

  ULONGLONG fpsWindowStart = GetTickCount64();
  int fpsFrames = 0;

  while (g_running) {
    MSG msg;
    while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
      TranslateMessage(&msg);
      DispatchMessageW(&msg);
    }
    if (!g_running) break;

    processScriptEvents();
    if (!g_running) break;
    processSerialInEvents();
    pollSerialTail();

    loop(); // the sketch draws + flushes; delay() inside it paces realtime

    if (g_newFrameReady) {
      g_newFrameReady = false;

      if (g_needsResize) {
        // onFrame() found the sketch's real dims differ from --panel;
        // g_panelW/H already reflect the sketch's dims -- catch the OS
        // window and title up to match.
        g_needsResize = false;
        g_touchX = clampi(g_touchX, 0, g_panelW - 1);
        g_touchY = clampi(g_touchY, 0, g_panelH - 1);
        RECT newRc = {0, 0, g_panelW * g_scale, g_panelH * g_scale};
        AdjustWindowRect(&newRc, style, FALSE);
        SetWindowPos(hwnd, nullptr, 0, 0, newRc.right - newRc.left, newRc.bottom - newRc.top,
                     SWP_NOMOVE | SWP_NOZORDER);
        titleBase = buildTitleBase();
        SetWindowTextW(hwnd, titleBase.c_str());
      }

      refreshWindowBuffer();
      HDC hdc = GetDC(hwnd);
      presentFrame(hdc);
      ReleaseDC(hwnd, hdc);
      fpsFrames++;
    }

    if (g_wantScreenshot) {
      g_wantScreenshot = false;
      g_shotCounter++;
      char path[512];
      snprintf(path, sizeof(path), "%s/shot-%04d.png", opt.outDir.c_str(), g_shotCounter);
      if (writeMaskedPng(path)) printf("screenshot: %s\n", path);
      else printf("screenshot failed (no frame yet?): %s\n", path);
    }

    ULONGLONG now = GetTickCount64();
    if (now - fpsWindowStart >= 1000) {
      wchar_t title[160];
      swprintf(title, 160, L"%ls - %d fps", titleBase.c_str(), fpsFrames);
      SetWindowTextW(hwnd, title);
      fpsFrames = 0;
      fpsWindowStart = now;
    }
  }

  DestroyWindow(hwnd); // harmless no-op if WM_CLOSE already tore it down
  return 0;
}

// ---------------------------------------------------------------------------
// Headless mode
// ---------------------------------------------------------------------------

static int runHeadless(const Options &opt) {
  int framesRun = 0, pngsWritten = 0;

  for (int i = 0; i < opt.frames && g_running; i++) {
    processScriptEvents();
    if (!g_running) break;
    processSerialInEvents();
    pollSerialTail();

    uint64_t before = sim::nowMicros();
    loop();
    framesRun++;
    uint64_t after = sim::nowMicros();

    // Make each frame advance the virtual clock by exactly --dt, regardless
    // of how much of that the sketch's own delay() already accounted for.
    uint64_t wantUs = (uint64_t)opt.dtMs * 1000;
    uint64_t elapsed = after - before;
    if (elapsed < wantUs) sim::advanceVirtualUs(wantUs - elapsed);

    if (g_newFrameReady) {
      g_newFrameReady = false;
      if (i % opt.every == 0) {
        char path[512];
        snprintf(path, sizeof(path), "%s/frame-%05d.png", opt.outDir.c_str(), i);
        if (writeMaskedPng(path)) pngsWritten++;
      }
    }
  }

  printf("done: %d frames run, %d PNGs written to %s\n", framesRun, pngsWritten, opt.outDir.c_str());
  return 0;
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

int main(int argc, char **argv) {
  Options opt;
  ParseResult pr = parseArgs(argc, argv, opt);
  if (pr == ParseResult::Help) {
    printf("%s", kUsage);
    return 0;
  }
  if (pr == ParseResult::Error) {
    fprintf(stderr, "%s", kUsage);
    return 2;
  }

  g_panelW = opt.panelW;
  g_panelH = opt.panelH;
  g_shape = opt.shape;

  ensureDirRecursive(opt.outDir);

  if (!opt.scriptFile.empty()) {
    std::string err;
    if (!loadScript(opt.scriptFile, g_scriptEvents, err, opt.panelW / 2, opt.panelH / 2)) {
      fprintf(stderr, "error: %s\n", err.c_str());
      return 1;
    }
  }

  if (!opt.serialInFile.empty()) {
    std::string err;
    if (!loadSerialInScript(opt.serialInFile, g_serialInEvents, err)) {
      fprintf(stderr, "error: %s\n", err.c_str());
      return 1;
    }
  }
  g_serialTailPath = opt.serialTailFile;

  sim::setSerialSink(opt.quiet ? quietSerialSink : printSerialSink, nullptr);
  sim::setRandomSeed(opt.seed);

  std::string nvsPath;
  if (opt.nvsNone) {
    sim::setNvsPath(nullptr);
  } else if (!opt.nvsFile.empty()) {
    sim::setNvsPath(opt.nvsFile.c_str());
  } else {
    nvsPath = opt.outDir + "/nvs.txt";
    sim::setNvsPath(nvsPath.c_str());
  }

  sim::useVirtualClock(opt.headless);
  sim::setFrameSink(onFrame, nullptr);
  sim::runtimeInit();

  setup();

  int rc = opt.headless ? runHeadless(opt) : runWindowed(opt);

  sim::runtimeShutdown();
  return rc;
}
