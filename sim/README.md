# sim -- desktop simulator for Waveshare-style Arduino sketches

Runs a PlatformIO firmware project's `src/main.cpp` unmodified on Windows, by
compiling it against an Arduino compatibility shim (`sim/shim/`,
`sim/src/sim_runtime.cpp`) instead of the real ESP32 hardware. `sim/src/`
(`sim_main.cpp`, `png_write.*`) is the host side: a Win32 window for
interactive play, a headless mode for scripted frame capture, and a
dependency-free PNG encoder for both.

This tool is project-agnostic -- it is not tied to any single sketch. Point
it at any PlatformIO project whose `src/main.cpp` implements `setup()`/
`loop()` against the Arduino/Arduino_GFX APIs the shim covers (see
"Using it with a new firmware project" below).

**Key property:** the sketch and the real Arduino_GFX rasterizer
(`vendor-repo/.../GFX_Library_for_Arduino`) are both compiled unmodified, so
rendering -- layout, colours, primitive edge behaviour -- is pixel-exact, not
a reimplementation. Only the panel driver, QSPI bus, touch controller, and
NVS storage are stubbed.

## Build

```bash
# bash / MSYS2, from the repo root
sim/build.sh                 # default project: usage-display -> sim/build/usage-display-sim.exe
sim/build.sh usage-display    # same, explicit
sim/build.sh other-project    # -> sim/build/other-project-sim.exe
sim/build.sh ../elsewhere/some-project   # relative paths resolve against the repo root
```

```powershell
# PowerShell 7, from the repo root
./sim/build.ps1
./sim/build.ps1 usage-display
./sim/build.ps1 other-project
```

Both scripts `cd` to the repo root (derived from their own location, not
hardcoded) and produce `sim/build/<basename-of-PROJECT_DIR>-sim.exe`
(`sim/build/` is created if missing). No CMake/make/ninja/SDL2/pkg-config --
just `g++` (MinGW-w64) and Win32 GDI, linked with `-lgdi32 -luser32 -lwinmm`.

If `PROJECT_DIR/src/main.cpp` doesn't exist, the build fails immediately with
the path it looked for.

## Run

```bash
./sim/build/usage-display-sim.exe                 # windowed, interactive
./sim/build/usage-display-sim.exe --headless      # 120 frames, no window, PNGs to sim/out/
```

## CLI flags

| Flag | Default | Meaning |
|---|---|---|
| `--headless` | off | No window; run `--frames` frames and exit |
| `--frames N` | `120` | Frames to run in headless mode |
| `--dt MS` | `16` | Virtual ms per frame in headless mode |
| `--every K` | `1` | Write every K-th frame in headless mode |
| `--out DIR` | `sim/out` | Output directory for PNGs (created if missing) |
| `--scale N` | `1` | Integer window scale, windowed mode |
| `--panel WxH` | `466x466` | Panel size in pixels (e.g. `320x240`) |
| `--shape round\|square` | `round` | `round` masks corners + draws a bezel ring; `square` presents the raw framebuffer |
| `--script FILE` | none | Input script (format below), works in both modes |
| `--serial-in FILE` | none | Timestamped serial RX replay script (format below); deterministic under the virtual clock |
| `--serial-tail FILE` | none | Poll `FILE` once per frame for appended bytes and push them into serial RX, realtime |
| `--seed N` | `1` | PRNG seed, for reproducible headless runs |
| `--nvs FILE` | `<out>/nvs.txt` | Preferences file; `--nvs none` = memory only (no persistence) |
| `--quiet` | off | Suppress `[serial] ...` lines |
| `-h`, `--help` | -- | Print usage and exit |

Unknown flags print usage and exit 2.

If the sketch's first flushed frame has different dimensions than `--panel`,
the sim prints a one-time warning to stderr and switches to the sketch's real
dimensions for masking, presentation, and (in windowed mode) resizes the
window -- the sketch is always the source of truth, `--panel` is only a
best-effort hint for the window's initial size before the first frame
arrives.

## Controls (windowed mode)

| Input | Effect |
|---|---|
| Left mouse button | Touch down/up at the cursor (flap / start / retry / whatever the sketch does with a tap) |
| Space | Same as a touch (down on press, up on release) |
| `S` | Screenshot to `<out>/shot-0001.png`, `shot-0002.png`, ... |
| Esc / close button | Quit |

The window title shows the panel size/shape and live FPS (e.g.
`466x466 round panel sim - 58 fps`), updated once a second -- drawn into the
title bar, never into the sketch's own framebuffer.

## Script file format

One event per line, `<milliseconds> <command> [x y]`. `#` starts a comment;
blank lines are ignored. Times are on the sim clock and should be ascending.

```
down          # touch down at the default point (panel centre)
up            # touch up
tap           # down, then automatically up 60ms later
tap 300 200   # tap at a specific panel coordinate (0..panelW-1, 0..panelH-1)
quit          # end the run early
```

Worked example -- start a game and tap twice:

```
# smoke-test script
50   tap            # tap to leave the start screen
600  tap 233 233    # tap once, mid-run
1200 tap             # tap again
5000 quit
```

Run it headless, dumping every 30th frame:

```bash
./sim/build/usage-display-sim.exe --headless --frames 300 --every 30 --script my.script.txt
```

Or drive the live window the same way:

```bash
./sim/build/usage-display-sim.exe --script my.script.txt
```

## Serial RX input (`--serial-in`, `--serial-tail`)

The shim's `Serial` gained a receive side (`available()`/`read()`/`peek()`),
backed by a host-fed byte queue (capped at 8KB, oldest dropped on overflow).
Two independent flags feed it -- both may be given together:

- **`--serial-in FILE`** -- a timestamped replay script, `<ms> <payload>` per
  line: an integer millisecond timestamp on the sim clock, a single space,
  then the rest of the line taken **verbatim** as the payload (so a payload
  containing its own `#`, e.g. embedded JSON, is never mistaken for a
  comment). A line is a comment only when its first non-space character is
  `#`; blank lines are skipped. Each event pushes `payload + "\n"` into the
  RX queue once the sim clock reaches `<ms>`. This is the deterministic path
  -- it's checked against the same clock as `--script`, so it replays
  bit-identically under `--headless`.

  ```
  # serial-in example -- exactly one space after the timestamp: the payload
  # is the rest of the line *verbatim*, so extra padding spaces become part
  # of the payload and can silently break strict-line parsers (e.g. the
  # usage-display bridge protocol requires lines to start with `{`)
  0 {"t":"u","st":"active","seq":1}
  250 {"t":"u","st":"waiting","seq":2}
  ```

  ```bash
  ./sim/build/usage-display-sim.exe --headless --frames 60 --serial-in usage.txt --out sim/out
  ```

- **`--serial-tail FILE`** -- realtime tailing: once per frame, the sim polls
  `FILE` for bytes appended since the last poll and pushes whatever arrived
  straight into the RX queue. The file is opened read-only with sharing
  enabled, so a concurrently-writing process (e.g. a Python bridge) is never
  blocked. If the file shrinks (truncated/recreated), the sim resets to the
  top and re-reads; if it doesn't exist yet, the sim just keeps polling --
  not an error. This is how a live bridge process drives the sim end-to-end
  with no board attached: point the bridge's own output file at this flag
  while it's writing to it.

  ```bash
  ./sim/build/usage-display-sim.exe --serial-tail C:/path/to/bridge-output.txt
  ```

## Using it with a new firmware project

A project needs:

- `src/main.cpp` implementing `setup()` and `loop()`, compiled unmodified
  against `sim/shim/` when built through `sim/build.sh`/`build.ps1`.
- `include/pin_config.h` (or any headers `src/main.cpp` includes from its own
  `include/` directory) -- the build passes `-I<PROJECT_DIR>/include`.

The shim currently covers:

- `Serial` (a minimal `Print`-compatible stream, TX and RX -- RX fed by
  `--serial-in`/`--serial-tail`, see above)
- `Wire` (stub I2C, enough to satisfy driver constructors)
- `Preferences` (backed by `sim::setNvsPath()` -- a flat text file standing
  in for NVS)
- `TouchDrvCST92xx` (fake touch controller driven by mouse/keyboard/script
  input via `sim::setTouch()`)
- `Arduino_CO5300` + `Arduino_ESP32QSPI` stubs (panel driver + QSPI bus --
  `canvas->flush()` lands in `sim::submitFrame()`)
- `millis()`/`micros()`/`delay()`/`random()`/`esp_random()`

A sketch that only uses these plus `Arduino_GFX`/`Arduino_Canvas` primitives
(compiled from the real, unmodified library) should build and run as-is.
A sketch using Arduino/driver APIs beyond this list -- a different sensor,
Bluetooth, WiFi, a different touch/display driver -- needs the shim
extended first; see `sim/include/sim_host.h` for the contract the shim and
host talk through.

## What the sim does NOT tell you

- **QSPI flush timing.** The sim's frame sink is a `memcpy` -- effectively
  free. On the Waveshare 1.75" AMOLED board (`usage-display/`),
  `canvas->flush()` was measured at **~57ms** on real hardware
  (`ESP32QSPI_MAX_PIXELS_AT_ONCE` default), well above the ~20-22ms
  theoretical bound for a 466x466 frame at the QSPI bus's 40MHz default --
  per-chunk driver overhead, not wire speed, is the gap. The sim's
  windowed-mode FPS counter is meaningless as a hardware performance
  estimate; it just tells you the sketch's own logic + rasterization is
  fast, not what a real flush will cost. Other panels/drivers will have
  their own flush cost, not measured here.
- **Actual on-device frame rate.** Real device FPS is generally dominated by
  the panel flush, not by draw complexity -- expect well under the 100s of
  fps the sim can hit in headless mode on a desktop CPU.
- **PSRAM allocation failures.** `Arduino_Canvas`'s framebuffer relies on
  PSRAM being initialized on real hardware; the sim just uses regular heap
  memory, so it can never reproduce a `canvas->begin()` failure from PSRAM
  not coming up.
- **Touch-controller quirks.** Real touch controllers need calibration
  (`setMaxCoordinates()`/`setMirrorXY()` for the CST92xx family) to line up
  raw coordinates with panel orientation, and interrupt-based readiness
  (`isPressed()`) is unreliable without a wired interrupt pin. The sim's
  fake touch driver has none of these failure modes -- `sim::setTouch()`
  always reports exactly what the host told it to, instantly and reliably.
- **Brightness.** `gfx->setBrightness()` calls land in `sim::setBrightness()`
  but the sim doesn't dim its rendering to match -- purely informational.

## Turning a headless capture into a GIF

`sim/tools/frames_to_gif.py` stitches a directory of `frame-NNNNN.png`
captures (from `--headless --every K`) into an animated GIF -- handy for
sharing a short clip of behaviour without a screen recorder. Run it with
`--help` for its options.
