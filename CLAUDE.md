# CLAUDE.md

Guidance for Claude Code (and humans) working in this repo: hardware facts and
rendering rules for the Waveshare ESP32-S3-Touch-AMOLED-1.75, gathered while
building the firmware. See `usage-display/README.md` for build/flash/monitor
commands and button-free flashing (serial OTA / 1200-baud bootloader touch).

## Layout

- `usage-display/` — PlatformIO firmware for the board (the display itself).
- `bridge/` — Python bridge that runs on the PC and streams usage snapshots to
  the board over USB serial.
- `sim/` — desktop simulator that compiles the firmware's `src/main.cpp`
  unmodified against a host-side Arduino shim.
- `3d-model/` — Fusion 360 enclosure (has its own `3d-model/CLAUDE.md`).
- `vendor-repo/` — Waveshare's board repo, fetched by `scripts/fetch-vendor.*`
  (gitignored). Read-only reference; supplies the pinned Arduino libraries.

## Hardware quick reference

ESP32-S3R8 (dual-core LX7 @ 240MHz), 8MB octal PSRAM, 16MB QSPI flash.
466×466 **round** AMOLED, CO5300 driver over QSPI (4 data lines, `LCD_SDIO0-3`).
CST9217 capacitive touch over I2C. Pins: `usage-display/include/pin_config.h`.

Board connects as `USB VID:PID=303A:1001` (shows up as e.g. `COM5` on Windows) —
useful for confirming `pio device list` found the right port among unrelated
serial devices.

## Rendering: always double-buffer through Arduino_Canvas

Don't draw directly to the `Arduino_CO5300*` (`gfx`) object per-primitive for
anything animated — it's slow and tears. Instead:

```cpp
Arduino_Canvas *canvas = new Arduino_Canvas(LCD_WIDTH, LCD_HEIGHT, gfx);
canvas->begin();          // also calls gfx->begin() internally — don't call it separately
gfx->setBrightness(200);  // brightness is a physical-display call, stays on `gfx` not `canvas`
// ... draw a full frame into `canvas` using normal Arduino_GFX primitives ...
canvas->flush();          // one QSPI burst blits the whole 466x466 frame to the panel
```

`Arduino_Canvas` allocates its framebuffer (466×466×2 bytes ≈ 434KB) via plain
`aligned_alloc()`. **This is fine and lands in PSRAM automatically** — confirmed
via the board's platform json (`~/.platformio/platforms/espressif32/boards/esp32-s3-devkitc1-n16r8.json`):
`-DBOARD_HAS_PSRAM`, `psram_type: opi`, `memory_type: qio_opi`. Internal DIRAM is
only ~334KB total (see build output), so a 434KB allocation *can't* be internal
SRAM — arduino-esp32's heap allocator routes large allocations to PSRAM
automatically once PSRAM is enabled, no `heap_caps_malloc(..., MALLOC_CAP_SPIRAM)`
needed. If `canvas->begin()` ever returns `false` at runtime, that's the first
thing to suspect (check PSRAM actually initialized — `Serial` will show boot logs).

QSPI bus defaults to 40MHz (`ESP32QSPI_FREQUENCY` in `Arduino_ESP32QSPI.h`),
giving a full-frame flush budget of roughly ~20ms. That caps sustainable
frame rate well below what raw pixel-fill throughput could otherwise hit —
worth knowing before chasing higher fps by optimizing draw calls instead.
The frequency is overridable per-call: `canvas->begin(80000000)` threads
through `Arduino_TFT::begin()` → `bus->begin(speed, ...)` — no build_flags
needed. **Tried this on the actual board and it hung**: no crash, no serial
output at all (not even a later Serial.printf from loop()), just silent —
`canvas->begin(80000000)` never returns. So 80MHz is NOT safe for this
board's CO5300 module/wiring, at least not without further investigation
(possibly needs different SPI mode or timing tweaks) — don't retry it as a
quick win without a plan to debug the hang. Confirmed safe: the no-arg
`canvas->begin()` (40MHz default).

**`fillArc`/`drawArc` are O(bounding-box area), not O(radius), even for a
full 360° circle.** `writeFillArcHelper()` (in `Arduino_GFX.cpp`) finds each
row's start x with a linear `while (x*x+y2 >= or2) ++x` scan from the
bounding-box edge — cheap for rows through the center, but up to O(radius)
for rows near the top/bottom of the circle, so summed over all rows it's an
O(area) scan of the whole bounding box. `drawArc()` makes this worse by
calling the helper 4 times internally (once per angular boundary + once per
radius). Fine for small/partial arcs; expensive for a large full-circle ring
redrawn every frame. If you only ever need a *complete* circle/ring (start≈0, end≈360,
fixed center), skip `fillArc`/`drawArc` entirely and hand-roll it with the
same per-row `sqrtf` approach as `halfChordAt()` — O(rows) instead of
O(area), same pixels.
For a *partial* sweep (a percentage gauge, not a full ring) that still needs
to stay cheap, see the binary-search-on-bearing rasterizer in
`usage-display/src/main.cpp`'s `drawRing()`/`fillOrTrackRow()` —
same per-row `sqrtf` bound, plus a binary search per row-span for the
fill/track boundary instead of testing every pixel.

**Scaling an RGB565 color by a continuous animation factor (a pulse/breathe
brightness curve) needs to round the per-channel multiply, not truncate.** A
continuous phase essentially never samples at exactly `1.0` on any given
frame, so a truncating cast caps the achievable peak a full quantization
step below max on every channel — reads as a deliberately muted palette, not
a defect, and survives visual review indefinitely. Hit this in
`usage-display/src/main.cpp`'s `scaleColor565()`: measured pulse peak
was 68% of the spec'd color until the cast became
`(uint8_t)(channel * f + 0.5f)`.

## Round-screen design pattern

The panel is circular, so anything meant to read as a boundary (playfield
edge, UI framing) should be defined relative to the circle, not the square
framebuffer — corners of the 466×466 buffer are off-panel and never lit.
Pattern used in `usage-display/src/main.cpp` (`halfChordAt()`): for a given x column, the usable
vertical extent is `±sqrt(R² - (x-cx)²)` around center. Any per-column
rendering (bars, pipes, gauges) that uses this tapers naturally to the round
edge instead of getting clipped square — reuse this helper for future
round-screen UI rather than reinventing it.

## Touch input (CST9217 / SensorLib)

`vendor-repo/examples/arduino/10_Touch_CST9217` demonstrates interrupt-driven
reads, but for simple "is the screen being tapped right now" input, poll
instead — no ISR needed:

```cpp
touch.setPins(TP_RESET, TP_INT);                                   // still needed for correct init
touch.begin(Wire, CST92XX_SLAVE_ADDRESS, IIC_SDA, IIC_SCL);
// each loop iteration, no attachInterrupt():
uint8_t n = touch.getPoint(touchX, touchY, 1);   // n > 0 means currently touched
```

Edge-detect (`touched && !prevTouched`) for one-shot tap events. Raw
coordinates need `setMaxCoordinates()`/`setMirrorXY()` to line up with panel
orientation if you need real X/Y — not needed for "any tap" input, which is
all a simple tap needs. `isPressed()` exists but is unreliable without
a wired interrupt pin; prefer `getPoint()` polling.

## Arduino_GFX API notes (not obvious from headers alone)

- `fillArc(x, y, r1, r2, start, end, color)` / `drawArc(...)`: angles in
  **degrees**, 0° = 3 o'clock (+X), **clockwise**. `r1` = outer radius, `r2` =
  inner radius (swapped automatically if given backwards). `start≈end` (e.g.
  `0, 360`) draws a full ring/disc.
- No anti-aliasing anywhere — all primitives are hard-edged. Default font is
  the classic 6×8 bitmap glcd font (`setFont(NULL)`), scaled via
  `setTextSize()`. That reads as retro/arcade style, but it is *not* acceptable for a dense information
  display — see "Proportional fonts" below for the pipeline
  `usage-display` uses instead.

## Proportional fonts (Adafruit GFXfont)

`setFont(const GFXfont *)` and `setFont(const uint8_t *u8g2font)` both exist.
The only Latin GFXfont anywhere in the tree is one 10pt example under
`vendor-repo/.../examples/HelloWorldGfxfont/`; the bundled u8g2 fonts are all
CJK/unifont. So a real font has to be generated —
`usage-display/tools/ttf_to_gfxfont.py` does it (Pillow only) from the
OFL `Montserrat-Medium.ttf` that ships inside `vendor-repo`'s LVGL copy.
Output is deterministic: regenerating a size byte-for-byte reproduces it, so
the headers in `usage-display/include/fonts/` are derived artifacts,
not blobs. Reuse the script for other projects rather than re-solving this.

Things that bite when moving off the GLCD font:

- **Don't stack `setTextSize(n)` on a GFXfont.** It works (clean pixel
  doubling) but throws away the reason you switched. Generate the size you
  want and keep a *ladder* of sizes to auto-fit against.
- **A coarse ladder wastes width.** Proportional glyphs mean fit is decided
  by the string, not the character count, so gaps between rungs turn into
  unused pixels. Concretely: on the 466px round panel's ~296px inner-disc
  budget, a 9-char uppercase name overflows at 48px and lands at 36px unless
  a 42px rung exists — an 18% cap-height loss to a missing rung.
- **`getTextBounds()`'s `y1` is baseline-relative and negative** for a
  GFXfont, where the GLCD font returned 0. Any centring maths that assumed
  `y1 >= 0` is silently wrong.
- **Call `canvas->setTextWrap(false)` before measuring.** With wrap on,
  `getTextBounds` wraps a long line internally and reports an inflated
  height — measured 49 vs 23 for one pangram.
- Text only works through `canvas`, never the `Arduino_CO5300 *gfx`.
- `Arduino_Canvas` has `draw16bitRGBBitmapWithTranColor()` for chroma-keyed
  sprite blitting if you move to bitmap art instead of procedural primitives.

## Loop timing / watchdog

`loop()` here does real per-frame work (redraw + QSPI flush), not
`delay(1000)`-style idling. Always end each iteration with at least a
`delay(1)` (even after computing a frame-pacing delay) — a tight loop with
zero yields can starve the FreeRTOS idle task and trip the Task Watchdog.
Frame pacing is done with `millis()`-based delta time, clamped (e.g. `dt =
min(dt, 0.05f)`) so a debugger pause or slow first frame doesn't cause a
physics jump.

## Desktop simulator (`sim/`)

`sim/` compiles a firmware project's `src/main.cpp` **unmodified** against a
host-side Arduino compatibility shim (`sim/shim/`) instead of the real ESP32
toolchain, producing a native Windows executable. It exists so rendering logic can be iterated on with instant rebuilds instead of a flash
cycle each time — the sketch runs against the real, unmodified
`Arduino_GFX`/`Arduino_Canvas` rasterizer (from `vendor-repo/`), so drawing
output is pixel-exact; only the panel driver, QSPI bus, and touch controller
are stubbed.

Build and run (from repo root):

```bash
bash sim/build.sh [project-dir]     # default: usage-display
sim/build/<project-name>-sim.exe
```

```powershell
sim/build.ps1 [project-dir]
```

The shim currently covers `Serial` (bidirectional — `available()`/`read()`/
`peek()` on the RX side, fed by `--serial-in`/`--serial-tail`, see below),
`Wire`, `Preferences`, `TouchDrvCST92xx`, `Arduino_CO5300`/`Arduino_ESP32QSPI`,
and `millis`/`micros`/`delay`/`random`/`esp_random`. A sketch using anything
beyond that (another sensor, WiFi, I2S audio) needs `sim/shim/` extended
before it will build.

### Headless capture is deterministic — use it as a rendering regression test

`--headless` switches the runtime to a **virtual clock**: time only advances
by `--dt` per frame, so a run is bit-identical every time given the same
`--seed`, `--script`, and `--serial-in`. Verified by hashing the PNGs across
two runs. That makes it worth more than eyeballing:

```bash
./sim/build/usage-display-sim.exe --headless --frames 300 --every 50 \n    --serial-in bridge/scripts/demo-tour.txt --nvs none --out sim/out
python sim/tools/frames_to_gif.py sim/out -o sim/out/run.gif --fps 25
```

`--script` drives taps by timestamp (`<ms> tap|down|up|quit`), so a whole
play-through is reproducible without a human at the screen. `--serial-in` is
the same idea for a sketch's `Serial` RX side: a `<ms> <line>`-per-row script
replayed against the virtual clock, so a whole bridge session (see
`usage-display/PROTOCOL.md`) is reproducible without a live bridge
process — used this way for the display's testing. `--serial-tail`
is the realtime counterpart (polls a file another process appends to, e.g.
the real bridge or `run-local.sh`) and is **not** part of this determinism
guarantee. `--panel WxH` and `--shape square` cover non-round or
differently-sized panels; the mask radius is always derived from the frame
the sketch actually flushes, so the sketch wins if they disagree.

Note the sketch's own `micros()` instrumentation reads **0** under the virtual
clock — it's measuring virtual time. Per-section timings are only meaningful
in windowed (realtime) mode, and even there they measure desktop draw cost,
not the board's.

### Landmines if you extend `sim/shim/`

- **`Arduino.h` defines `min`/`max`/`constrain` as macros**, which corrupt any
  standard-library header included *after* it — libstdc++'s `<map>`,
  `<fstream>`, `<algorithm>` contain literal `std::min(`/`std::max(` calls and
  the macro fires on the bare token regardless of the `std::` qualifier. In
  any TU that includes `Arduino.h`, put all STL includes **first** and never
  call `std::min`/`std::max` there. `sim/src/sim_runtime.cpp` is ordered this
  way deliberately. The host side (`sim_main.cpp`, `png_write.cpp`) avoids the
  problem entirely by never including Arduino headers — keep it that way.
- **`runtimeInit()` must not reset the clock *mode*.** It once set
  `g_virtualClock = false`, silently undoing the host's `useVirtualClock(true)`
  and dropping headless runs back onto the wall clock — captures stopped being
  reproducible and `--dt` was ignored, with no error anywhere.
- **`delay()` can't just call `Sleep()`.** Windows' default timer granularity
  is ~15.6ms, so the sketch's `delay(16)` really slept ~30ms and pinned the
  window at ~35fps instead of 60. `hostDelay()` raises the timer resolution
  (`timeBeginPeriod(1)`, hence `-lwinmm`) and spins out the last ~2ms.

**What it does NOT validate** — these all need the real board or its device
toolchain (i.e. `pio run`, not just `sim/build.sh`):
- **QSPI flush timing.** The sim's frame sink is a `memcpy`, effectively
  free. On hardware `canvas->flush()` measured ~54-57ms, well above the
  ~20-22ms theoretical bound at 40MHz (see "Rendering" above) — the sim's
  FPS counter says nothing about this.
- **True on-device frame rate.** Dominated by the flush cost above, not by
  draw complexity — expect far below the hundreds of fps the sim can hit on
  a desktop CPU in headless mode.
- **PSRAM allocation failure.** The sim uses regular heap memory, so it can
  never reproduce a `canvas->begin()` failure from PSRAM not initializing.
- **Touch controller quirks.** The sim's fake touch driver always reports
  exactly what the host tells it to; it has none of the real CST9217's
  coordinate-orientation or `isPressed()`-without-interrupt quirks (see
  "Touch input" above).
- **Header/macro collisions with the real toolchain.** The sim's
  `Arduino_GFX_Library.h` shim never pulls in real ESP-IDF/ROM headers, so a
  file-scope name colliding with one of their `#define`s compiles clean in
  the sim and fails only on `pio run` — concrete instance: `constexpr
  uint8_t TAG_SIZE = ...` in `usage-display/src/main.cpp` failed to
  compile because `esp32s3/rom/cache.h` `#define`s `TAG_SIZE` to `4`, reached
  transitively via `Arduino_GFX_Library.h` → `Arduino_ESP32RGBPanel.h`. Avoid
  short, generic, all-caps names for file-scope constants; a passing
  `pio run` is itself the exhaustive check (it preprocesses every name
  against the full ESP-IDF include tree), no separate grep audit needed once
  it's green.

See `sim/README.md` for CLI flags, controls, and script-file format.
