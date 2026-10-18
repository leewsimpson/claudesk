# usage-display (firmware)

PlatformIO firmware for the Waveshare ESP32-S3-Touch-AMOLED-1.75 (466x466
round AMOLED) that turns the board into an ambient Claude Code usage dial: three
concentric rings (weekly allocation, 5-hour window, context window) plus a
center readout that changes with connection/activity state. A separate PC-side
bridge process (`../bridge/`) tails the active session and polls the usage API,
then streams a compact JSON snapshot down USB serial — see `PROTOCOL.md` for
the wire format and `documentation/display-layout.md` for the visual spec
this reproduces.

The board never talks to `api.anthropic.com` or reads `~/.claude/**` itself —
it only parses newline-delimited JSON off `Serial` and draws.

## Build / flash / monitor

    pio run                  # build
    pio run -t upload        # flash (board over USB-C)
    pio device monitor       # serial monitor, 115200 baud

Board enumerates as USB VID:PID `303A:1001` — use this to pick the right
port out of `pio device list` if more than one serial device is attached.

### Flashing without the buttons

    pio run -e ota -t upload   # serial OTA via ../bridge/tools/flash_ota.py (~5s)
    pio run -t upload          # esptool; a 1200-baud touch reboots into the bootloader

Quit the tray/bridge first: it holds the port. Both methods need the current
firmware running, so if a build crashes at boot you're back to the BOOT
button (hold it while you power-cycle the board, then `pio run -t upload`).

## Simulator

From the repo root (needs MinGW-w64 `g++` and `vendor-repo/`, see the
top-level README):

    bash sim/build.sh usage-display      # bash / MSYS2
    ./sim/build.ps1 usage-display        # PowerShell

Produces `sim/build/usage-display-sim.exe`. Drive it with a
timestamped serial replay script (deterministic under `--headless`, see
`sim/README.md`):

    ./sim/build/usage-display-sim.exe --headless --frames 60 \
      --serial-in my-snapshot.txt --nvs none --out sim/out

or point `--serial-tail` at the real bridge's output file to drive the sim
end-to-end with no board attached. With no serial input at all, the display
shows the offline face (rings ghosted at their last-known — here, unknown —
fill), same as on real hardware after 10s of link silence.

## What's on screen

Three rings, outer to inner: weekly allocation (`wk`), 5-hour window (`h5`),
context window (`ctx`). Each ring fills clockwise from 12 o'clock; fill
*angle* is the raw percentage. Fill *color* is a tier (green/amber/red) sent
by the bridge as `wkc`/`h5c`/`ctxc` (0/1/2) — the firmware does not compute
it. For `wk`/`h5` the tier is pace, not magnitude (ahead of/behind the burn
rate that exhausts the window exactly at reset, per `requirements.md`), so
90% can be green and 20% can be red; that needs the reset time, window
length, and local clock, none of which the board has. If a tier field is
absent (older/partial bridge), the firmware falls back to its own
percentage thresholds: <50 ok, 50-79 warn, 80+ crit for `wk`/`h5`; <50 ok,
50-74 warn, 75+ crit for `ctx` (its threshold is fixed either way — see
`PROTOCOL.md`). The track underneath is always drawn, dimmed.

Inside the rings, from top to bottom: a model-badge chip (coloured by
model — violet Opus, cyan Sonnet, pink Haiku, coral Fable), a row of
circles — **one per live chat**, not per subagent, capped at 6 with a `+N`
overflow marker, the chat the readout is describing wearing a halo — a hero
line, a status line with an activity dot, and a 3-row scrolling event feed
showing the last few things that happened (prompts, tool calls, subagent
spawns/finishes, questions, errors, …), newest at the bottom, colour-coded
by kind.

Two busy chats means two green circles whether or not you're looking at
either of them, and the halo moves when the display moves. Subagents don't
get circles: they keep their parent chat's circle green instead (a turn
that ends while subagents run isn't "your turn"), and they show up by name
in the feed.

The hero/status content is one of five faces depending on connection/
activity state (`question` / `waiting` / `active` / `idle` / `offline`,
driven by the bridge's `st` field, overridden to `offline` after 10s of
serial silence regardless of what `st` last said) — see `PROTOCOL.md` and
`documentation/display-layout.md` for the full state semantics. `active`/
`idle` show the project name; `waiting` shows an amber "YOUR TURN" banner
with an amber pulse; `question` shows a red "ANSWER ME" banner with a
faster, glowing pulse — deliberately louder than `waiting`, since a
question is blocking on something specific. `offline` drops the chip,
circles, and feed entirely and ghosts the rings to grayscale. Press-and-hold
anywhere on the panel (live touch state, not a tap) swaps the center
readout for the two reset clocks (weekly / 5-hour) from any state,
including offline — circles and feed hide while held; release returns to the
normal face.

## Implementation notes

- **Ring rendering doesn't use `fillArc`/`drawArc`.** Those are
  O(bounding-box area) even for a full circle (see `../CLAUDE.md`), and
  these rings redraw every frame. Instead each ring is walked row-by-row
  with the same per-row `sqrtf` half-chord bound as `halfChordAt()`, cheaply bounding the row's x-span to the
  annulus. Unlike a static full ring, these are *partial*
  sweeps, so each row-span also needs the fill/track boundary: a pixel's
  bearing (clockwise degrees from 12 o'clock) is monotonic across almost
  every span, so the boundary is found by binary search (`fillOrTrackRow()`
  in `src/main.cpp`) instead of testing every pixel — O(log width) trig
  calls per span, two `writeFastHLine()` calls, no full-width pixel loop.
  The one non-monotonic case (the top cap row, where the sweep angle wraps
  from 360° back to 0° right at 12 o'clock) is split at that point before
  bisecting. Total cost is bounded by annulus pixel count (`~2·π·r·stroke`
  per ring), not by the bounding box of the full 466×466 disc.
- **Colors are exact RGB565 conversions** of `usage-scope.html`'s CSS
  custom properties (`RGB565()` from hex triples), not eyeballed. Since the
  panel background is genuinely pure black, "N% opacity" effects (idle ring
  dimming, the model chip's translucent pill) are implemented as `color *
  N` — opacity-over-black is exactly a brightness scale in RGB565 space, no
  real alpha blending needed. Offline ring ghosting additionally desaturates
  to luminance before scaling, matching the mockup's `grayscale(1)`.
- **"Last seen" and the ghosted ring fills track the last *live* snapshot,
  not the last line of any kind.** The bridge keeps sending lines on a live
  serial link even while it reports `st:"offline"` (link fine, no session
  found) — an earlier version timed "last seen" from the last well-formed
  line regardless of its `st`, so it read "0s ago" forever in that case
  (only actual 10s serial silence ever advanced it) and, worse, let a
  since-arrived offline-flagged snapshot's own `wk`/`h5`/`ctx` values (which
  may be zero or just absent) overwrite what the ghosted rings displayed.
  `lastLiveMs`/`liveWk`/`liveH5`/`liveCtx` in `src/main.cpp` are now updated
  only from a line whose `st` is not `"offline"`, and both the offline
  face's "last seen" text and the ring-fill selection in `loop()` read from
  those instead of the raw, always-advancing `lastLineMs`/`usage.*`.
- **Serial parsing is a hand-rolled flat-object scanner**, not a JSON
  library — the wire format guarantees flat, ASCII, ≤512-byte objects (see
  `PROTOCOL.md`). Bytes are drained non-blocking (`while
  (Serial.available())` once per `loop()`); an over-long line is dropped
  whole and the parser resyncs at the next `\n`.
- **Font is Montserrat, as four generated `GFXfont`s** (`include/fonts/`,
  12/16/24/36px — see `tools/ttf_to_gfxfont.py`), not the GLCD bitmap font
  Arduino_GFX defaults to. The hero line (project name
  or state banner) auto-fits by walking that ladder largest-to-smallest and
  ellipsizing with `..` at the smallest size if nothing fits; every other
  text element is measured against its own row's usable half-width (the
  same per-row `sqrtf` half-chord bound the rings use, but against the
  inner disc at radius 151 rather than the panel edge — see
  `documentation/display-layout.md` and `../CLAUDE.md` "Round-screen design
  pattern") and ellipsized the same way if it doesn't fit. Nothing is a
  fixed character-count truncation anymore.
- **Dot animations are purely `dt`-driven, deliberately not tied to `seq`.**
  The active-state dot breathes continuously (1.8s period, matches the CSS
  `pulse` keyframes); `waiting` gets a plain amber dot on a slower 2.0s
  cycle; `question` gets a glowing red dot on a faster 0.7s cycle — the
  extra glow and speed are deliberate, so `question` reads as strictly
  louder than `waiting` even though both mean "Claude is blocked on you"
  (see `PROTOCOL.md` "State semantics"). Session circles reuse the same
  three phases for their `b`/`w`/`q` states. An earlier version reset every phase
  to 0 whenever `seq` advanced, meant to make a fresh event "pop" — but the
  bridge advances `seq` on every ~250ms tick regardless of activity (see
  `bridge/scripts/demo-tour.txt`), so that reset was firing every tick and
  cutting the pulse off well before it ever reached full brightness
  (measured peak ~68% of spec). Removed; the phases now just run
  continuously off `dt`, same as the CSS keyframes they're matching.
  Getting the *true* peak also needed `scaleColor565()` to round instead of
  truncate its float-to-uint8 conversion — a continuous phase essentially
  never samples at exactly `brightness == 1.0` on a given frame, and
  truncation was dropping the top 5-bit color channel a full quantization
  step below max on every frame that wasn't exactly the peak.
  The `question` dot's glow (CSS `drop-shadow`) is faked with two extra,
  larger, dimmer circles behind the core dot — there's no real blur/alpha
  compositing on this framebuffer. The event feed's slide/fade animation
  (`scrollT` in `src/main.cpp`) is the same dt-driven approach: a 220ms
  decay from 1.0 to 0.0, restarted per event, with the leaving row's colour
  scaled toward black and the arriving row's scaled up from it — see
  `drawEventFeed()`/`drawFeedRow()` in `src/main.cpp` and
  `documentation/display-layout.md` "Scroll". There is no clip rectangle in
  Arduino_GFX, so the fade *is* the clip: the leaving row must reach full
  black before its slide would carry it into the status line.
- **Assumptions made where `PROTOCOL.md` doesn't fully specify the
  center-readout content:**
  - Waiting/question "waiting M:SS"/"asking M:SS" and idle-state elapsed
    time all use the `idle` field (seconds since last transcript activity)
    — the protocol doesn't have a separate "time since turn ended" field,
    and `idle` naturally serves both since it resets exactly when the turn
    ends / anything last happened.
  - `h5`/`wk`/`ctx` of `-1` (unknown) render as 0% fill (track only), not
    specially marked otherwise.
  - Event de-duplication (`PROTOCOL.md`: "ignores an id it has already
    seen") is implemented as "id > last id applied", not a remembered set
    of every id ever seen — sufficient since ids are monotonic per bridge
    run, and far cheaper to keep on-device.

## Device build vs sim build

`pio run` compiles clean (RAM 17.6%, flash 15.4%) — but it caught a real bug
the sim build could not: a local constant named `TAG_SIZE` collided with
`#define TAG_SIZE 4` in `esp32s3/rom/cache.h`, pulled in transitively via the
real `Arduino_ESP32RGBPanel.h` (part of `Arduino_GFX_Library.h`) on real
hardware. The sim's `Arduino_GFX_Library.h` shim never includes that header
(see `sim/shim/Arduino_GFX_Library.h`), so this was invisible in every
simulator build and only surfaced as a device-build error. Renamed to
`LABEL_SIZE` at the time (that constant, and `setTextSize()` scaling in
general, is gone entirely now that text is drawn with the Montserrat
`GFXfont`s instead — see "Font is Montserrat" above). Worth remembering
for future firmware here: ESP-IDF ROM/system
headers define plenty of short, generic-looking macros
(`BIT`, `TAG_SIZE`, `MIN_*`, `MAX_*`, ...) that only get pulled in on the
real toolchain — a clean sim build is not proof a device build will compile,
exactly as `../CLAUDE.md` already says, and this is a
concrete example of why.

## Performance

Not yet measured on real hardware. In the desktop simulator (headless,
virtual clock) the sketch's own `micros()` instrumentation reads 0, per
`../CLAUDE.md` — headless mode only proves the drawing logic runs and
produces correct pixels, not real timing. An earlier sketch on this board
measured `canvas->flush()` at ~54-57ms on this board regardless of what's
drawn (QSPI-bound), which will dominate this sketch's frame time the same
way; the ring math itself is bounded to annulus-pixel-count trig calls
(see above) specifically to stay well under that budget, but hasn't been
profiled on-device yet.

## Reference

- `PROTOCOL.md` — bridge → board wire format
- `documentation/display-layout.md` — the display's design contract (what
  `src/main.cpp` draws and where)
- `documentation/usage-scope.html` — earlier interactive mockup that
  informed the original palette/state semantics
- `../CLAUDE.md` — hardware, rendering rules, round-screen pattern
- `../sim/README.md` — desktop simulator flags and script formats
