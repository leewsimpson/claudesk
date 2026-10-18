# Display layout spec

The design contract for `src/main.cpp`. The wire format it consumes is
`../PROTOCOL.md`; this file covers only what the firmware draws.

Panel: 466×466 round AMOLED, `CX = CY = 233`. Three rings occupy the outer
band; **everything below lives inside the disc of radius 151** (the inner
edge of the innermost ring). Corners of the framebuffer are off-panel — see
CLAUDE.md "Round-screen design pattern" and reuse the `halfChordAt()`
half-chord bound rather than assuming a square text area.

## Typography

All text uses Montserrat GFXfonts from `include/fonts/` — `Montserrat12`,
`16`, `24`, `36`, `42`, `48` (see `tools/ttf_to_gfxfont.py` for how they are
generated from the OFL `Montserrat-Medium.ttf` in `vendor-repo/`). The 6×8
GLCD default font is **retired**; `setTextSize()` scaling of it is what made
the old readout look blocky.

Do not stack `setTextSize(n)` on top of a GFXfont — pick the next font down
the ladder instead. Auto-fit (the old `fitHeroText`) becomes "walk the font
ladder largest → smallest until it fits the width budget; if even the
smallest rung overflows, ellipsize with `..`". The hero ladder is
**48 → 42 → 36 → 24 → 16**.

Widths below are `getTextBounds` ink widths with `setTextWrap(false)` — the
same measurement the fitting code makes. They run a few px under the summed
`xAdvance`, because the final glyph's ink stops short of its advance.

| size | cap-height | yAdvance | `WAVESHARE` | `CLAUDE-USAGE-DISPLAY` |
|------|-----------|----------|-------------|------------------------|
| 12   | 9         | 16       | 83          | 158                    |
| 16   | 12        | 21       | 110         | 213                    |
| 24   | 17        | 31       | 163         | 316                    |
| 36   | 25        | 45       | 241         | 468                    |
| 42   | 30        | 52       | 282         | 549                    |
| 48   | 34        | 60       | 321         | 630                    |

Two consequences of those numbers, both load-bearing:

- **42, not 48, is the rung the common case lands on.** A 9-character
  uppercase name and both state banners overflow the ~296 px hero budget at
  48 and fit at 42. The 48 rung only serves names of ~7 chars or fewer. The
  36 → 48 gap without 42 in it wastes 18% of the available width, which is
  precisely the cap-height the move away from the blocky font was meant to
  buy back.
- **The ellipsize path is not theoretical.** A 20-character name overflows
  every rung above 16, so it *will* bottom out. It has to look deliberate.

`canvas->setTextWrap(false)` is a precondition of every measurement — with
wrap on, `getTextBounds` silently wraps a long line and inflates its reported
height. Also note `getTextBounds`'s `y1` is **baseline-relative and negative**
with a GFXfont, unlike the default font where it was 0.

## Vertical stack (non-offline faces)

| element      | centre y | font          | notes                                    |
|--------------|----------|---------------|------------------------------------------|
| model chip   | 145      | `Montserrat16`| pill, 30 px tall, coloured by model       |
| session dots | 180      | `Montserrat12`| one circle per live chat + `+N` overflow  |
| hero         | 215      | ladder ≤ 36   | project name, or the state banner         |
| sub-line     | 250      | `Montserrat16`| project name on `waiting`/`question` only |
| status       | 274      | `Montserrat16`| e.g. `Bash 4s`, with the state dot        |
| pet          | 335      | sprite 3x     | replaces the old feed rows (desk-pet.md)  |

Usable half-width at each row (`sqrt(151² - dy²)`): 180→139, 215→148,
274→143. On the feed tap page (below) **each row must measure its own
budget from the disc and ellipsize**; 40-char event text does not fit
verbatim and must not be assumed to.

## Faces

`active` / `idle` — hero is the project name (uppercased), no sub-line.
Status is `<tool> <n>s` / `idle <n>m` with the breathing green / dim dot.

`waiting` — hero is the banner **`YOUR TURN`** in `COL_WARN` amber,
sub-line is the project name, status is `waiting m:ss` with the amber pulse
dot. The oversized `>` caret from the previous design is gone; the banner
carries the same job with room left for the feed. This face is short-lived
by construction — the bridge only reports `waiting` for 10 s (PROTOCOL.md
"State semantics"), after which the chat reads `idle` — so it must land at a
glance rather than reward study.

`question` — hero is the banner **`ANSWER ME`** in `COL_CRIT` red, sub-line
is the project name, status is `asking m:ss` with the red urgent dot pulsing
faster than `waiting`'s. This face must read as strictly louder than
`waiting`: red over amber, faster pulse. That asymmetry is the whole point
of splitting the state — see PROTOCOL.md "State semantics".

`offline` — unchanged: `NO SIGNAL` + `LAST SEEN <n> AGO`, no chip, no circles,
no feed. Rings ghosted to grayscale at 25%.

Hold gesture (touch held past 250 ms; a shorter press is a tap that toggles
the feed page, see "Event feed") — swaps the centre for the weekly / 5-hour reset
times. Circles and pet are hidden while held; the model chip stays visible.
Four rows, top to bottom:

| element      | centre y | font                          | notes                        |
|--------------|----------|-------------------------------|-------------------------------|
| weekly label | 176      | `Montserrat16`, `COL_INK_DIM` | `WEEKLY RESETS`               |
| weekly value | 205      | ladder ≤ 48                   | e.g. `THU 8:00PM`, `COL_INK`  |
| 5-hour label | 238      | `Montserrat16`, `COL_INK_DIM` | `5-HOUR RESETS`               |
| 5-hour value | 267      | ladder ≤ 48                   | e.g. `3:45PM`, `COL_INK`      |

The two values are the reason for holding the screen, so each auto-fits
independently down `HERO_LADDER` (48 → 42 → 36 → 24 → 16, the same helper the
hero line uses) against its own row's width budget — a short value like
`3:45PM` routinely lands on a larger rung than an eleven-character
`THU 8:00PM`, and the two are not forced to match. The row centres are
spaced with clearance for the largest rung (48, cap-height 34) so a value on
the top rung never collides with its caption or the model chip's pill
(bottom edge at y≈160) above it — see the comment on `Y_HOLD_WK_LABEL`/etc.
in `src/main.cpp`.

## Model colours

The model chip's pill, border, dot, and text all take an accent colour from
the `md` badge text. Ring semantics own green/amber/red, so model accents
stay off those hues:

| model    | accent    |
|----------|-----------|
| Opus     | `#b98cff` violet |
| Sonnet   | `#4fd1ff` cyan   |
| Haiku    | `#ff8ac4` pink   |
| Fable    | `#ff9f6b` coral  |
| anything else | `#9aa8b4` slate |

Match on a substring of the uppercased badge, so `Opus 5`, `Opus 4.8` and a
future `Opus 6` all land on violet without a table update.

## Session circles

One circle per character of `ag` — one live chat each, not one subagent
each — centred as a row, pitch 26 px, radius 8. Cap at **6 circles**; if
`agn` exceeds what was drawn, append `+N` in `Montserrat12`, `COL_INK_DIM`,
where `N = agn - drawn`.

| char | colour                  | animation           |
|------|-------------------------|---------------------|
| `b`  | `COL_OK` green          | breathing pulse     |
| `q`  | `COL_CRIT` red          | urgent pulse        |
| `w`  | `COL_WARN` amber        | slow pulse          |
| `i`  | `COL_INK_DIM`           | static              |

An unrecognised char renders as `i`.

The circle at index `agi` — the chat the rest of the readout is about — wears
a **halo**: two concentric `COL_INK` strokes at radius `PIP_R + 3` and
`+ 4`. Two strokes for the same reason the retired done-ring needed two, a
single pixel at this radius on true black reads as a smudge. The halo is
what ties the hero and status lines to one specific circle, so that when the
display moves to another chat you can see which one it moved to.

`agi` is `-1` when there is nothing to highlight, and can also legitimately
point past the 6 drawn (more live chats than fit). Then nothing is haloed,
which is the honest rendering: the chat on screen is not one of these
circles. Do not clamp it into range — a halo on the wrong circle is worse
than no halo.

## Event feed

A ring buffer of the last 8 events (`{kind, agent, text}`), shown on a tap
page (the main face shows the desk pet instead): tap to open, tap again or
wait 10 s to return. The last 5 events are drawn as rows centred at
y = 183, 209, 235, 261, 287 (pitch 26), **newest at the bottom** like a
terminal; rings and model chip stay, hero/status/pips/pet are hidden. Empty
buffer: dim `no events yet`. Works offline.

Each row is: a 6×6 marker square coloured by kind, then the agent label in
`COL_INK_DIM` when `a` is non-empty, then the text in the kind's colour.
Since subagents lost their own circles, that label is now the only place a
subagent is named — it is doing real work, not decorating the line.

| kind      | colour              |
|-----------|---------------------|
| `prompt`  | `COL_INK` bright ink (the human speaking) |
| `reply`   | `#7fe0c0` mint      |
| `tool`    | `#7fb6c4` dim cyan  |
| `agent`   | `#b98cff` violet    |
| `done`    | `COL_OK` green      |
| `ask`     | `COL_CRIT` red      |
| `err`     | `COL_CRIT` red      |
| `skill`   | `COL_WARN` amber    |
| `todo`    | `COL_WARN` amber    |
| `web`     | `#4fd1ff` cyan      |
| `model`   | `#b98cff` violet    |
| `compact` | `COL_INK_DIM`       |
| unknown   | `COL_INK_DIM` — never drop an unrecognised kind |

`prompt` and `reply` are the pair that has to separate at a glance — they
are "you said" versus "Claude said", the feed's primary signal. `reply` was
originally `#9fd8c8`, which measured (156,219,206) against `prompt`'s
(230,243,247) and read close enough to the neutral unknown-kind colour to be
misread at 12 px. `#7fe0c0` measures (123,227,197) and separates cleanly.
Judge any future change to these two by sampling rendered pixels, not by
comparing hex values — a pale tint that looks distinct in a swatch does not
necessarily survive being 12 px tall on black.

### Scroll

When an event arrives, the rows slide up by one pitch over ~220 ms (only visible while the page is open): hold a
`scrollT` that snaps to 1.0 on arrival and decays to 0 by `dt`. Draw six
rows (the five visible plus the one leaving) at
`y = rowY[i] + scrollT * PITCH`, with the leaving row's colour scaled to
black by `scrollT` and the arriving row's scaled up from black.

Arduino_GFX has no clip rectangle, so the leaving row must be fully faded
before it would reach the status line — the fade *is* the clip. Keep the gap
between the status line and feed row 0 at least one pitch for that reason.

If several events land in one tick the animation restarts per event; that is
fine and reads as a burst.

## What must not regress

- Frame budget: the loop still ends on `delay(1)` minimum (watchdog — see
  CLAUDE.md "Loop timing").
- Rings still use the per-row `sqrtf` + binary-search rasteriser, not
  `fillArc` (CLAUDE.md "Rendering").
- Offline still freezes the rings at their last genuinely-live fill and tier.
- A snapshot missing any key still means "unchanged".
