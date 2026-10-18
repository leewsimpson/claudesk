# Desk pet

A pixel-art pet is the main face's centrepiece: everything below the model
chip and project name. Its mood tracks what the selected session is doing; events trigger
short reactions. The user picks the pet in the bridge (tray menu / `--pet`).

## Placement

Sprites are 32×24 source pixels drawn at 7× (224×168), centred at y 278
(frame y 194..362), under the chip (y 112) and project name (y 158). The
status line and session circles were removed to make room; the pet's mood
is now the activity indicator. The frame's lower corners overhang the inner
disc, so the blit clips each pixel row to it — see display-layout.md
"Vertical stack".

## Moods

Base mood comes from the snapshot:

| condition                   | animation |
|-----------------------------|-----------|
| `st=active`                 | `work` (frame rate scales with `tps`) |
| `st=waiting`                | `wait` |
| `st=question`               | `ask` ("!" bounce) |
| `st=idle`, `idle` < 15 min  | `doze` |
| `st=idle`, `idle` >= 15 min | `sleep` |
| offline (either kind)       | `away` |
| otherwise / fallback        | `sit` |

One-shot reactions (~1.5 s, then back to the base mood) come from events:

| event `k`        | animation |
|------------------|-----------|
| `err`            | `oops` |
| `done`, `reply`  | `yay` |
| `compact`        | `dizzy` |
| `prompt`         | `sit` with ears-up frame (first frame of `wait`) |

A red `h5c` or `ctxc` tier (2) adds a "tired" overlay (sweat drop) to
whatever is playing.

## Animation contract

Every pet provides the same named animations, 2-4 frames each:
`sit`, `work`, `wait`, `ask`, `doze`, `sleep`, `oops`, `yay`, `dizzy`, `away`.
A missing animation falls back to `sit`. Adding a pet is art only.

## Asset pipeline

Sprites are authored as text grids under `usage-display/assets/pets/<pet>/`:
a palette legend plus one character per pixel, `.` = transparent.
`usage-display/tools/sprites_to_header.py` (Pillow optional, for PNG input
and preview output) converts them deterministically into palette-indexed
4bpp headers in `usage-display/include/pets/`. Like the font headers, these
are derived artifacts: regenerating reproduces them byte-for-byte. PNG input
is also accepted so Aseprite-drawn art can replace the text grids later.

The firmware blits with chroma key at an integer scale; the cost is trivial
next to the ~55 ms QSPI flush.

## Protocol

New optional snapshot key `pet` (string id, ≤ 12 chars, e.g. `cat`). Unknown
id → default pet (`cat`); a missing key leaves the current pet unchanged
(PROTOCOL.md's "missing keys mean unchanged"). The firmware persists the last received id
in `Preferences` so the right pet shows at boot and while offline.

## Event feed → tap page

The feed leaves the main face. A short tap (released < 250 ms,
`HOLD_MIN_MS`) toggles a feed page showing the last 5 events in the centre
(rings and model chip stay; hero and pet are hidden), newest at
the bottom, auto-returning after 10 s (`FEED_PAGE_MS`) with no tap; another
tap returns immediately. Empty buffer shows a dim "no events yet". It also
works offline (shows whatever was buffered). Hold still shows reset times,
but the overlay appears only after the press passes 250 ms so a tap doesn't
flash it; hold wins over the feed page while pressed, and a hold release does
not toggle. New events slide the rows up as before (`scrollT`). Rows are
centred at y = 183..287, pitch 26, each ellipsized to its own disc budget.
Sim script: `bridge/scripts/feed-tap.txt` (with `pet-tour.txt`).

## Bridge

`--pet <id>` flag and a "Pet" radio submenu in the tray, persisted in
`tray_session_config.json`.

## Phases

1. Pet engine + cat + `pet` key + `bridge/scripts/pet-tour.txt` sim capture. **Done.**
2. Feed → tap page, tap/hold disambiguation. **Done.**
3. Bridge flag, tray submenu, persistence, tests. **Done.**
4. Crab, Robot, Blob (art only). **Done**: `assets/pets/{crab,robot,blob}/sprites.txt`,
   all 11 animations each; `bridge/scripts/pet-switch.txt` walks every mood for
   each pet and switches pets mid-run; persistence verified in the sim (`--nvs`).
5. On-device check: `pio run`, flash, frame rate, tap timing feel.
