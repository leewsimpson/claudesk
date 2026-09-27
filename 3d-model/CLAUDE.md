# waveshare-model

A 3D-printable enclosure for the **Waveshare ESP32-S3-Touch-AMOLED-1.75** (round 1.75" AMOLED + touch).
We model it in **Fusion 360 through the Fusion MCP** (`mcp__fusion__*`), by running Python API scripts.

## Layout
- `boardmodel/`: the official Waveshare drawings (STEP, DWG, PDF). Treat them as the source of truth for board geometry. Don't edit them.
- `target/`: reference photos of the design we're aiming for: a HomePod-mini-style sphere with a diamond lattice
  shell, a solid ring at the front holding the display flush, and a solid ring at the back opening.
- `scripts/`: **the source of truth for the model.**
  - `enclosure.py`: the `P` parameter dict, plus `build()`, which rebuilds the whole enclosure.
  - `checks.py`: the verification pass.
  - `wslib.py`: mm-based helpers for temp-BRep modelling, clash checks, views and export.
- `cad/enclosure.step`: a CAD snapshot of the current revision. `exports/`: 3MF/STL printables (gitignored).

## Skills: use these to work on the model
- `fusion-build`: the MCP runner snippet and modelling conventions. Use it for any geometry or parameter change.
- `fusion-inspect`: the clash/gap checks, section views and screenshots. Run it after every build.
- `fusion-export`: printables and STEP, with print orientation.
When you find a new reusable technique or gotcha, add it to the relevant skill (or `wslib`) so the next session has it.

## Board geometry (from the STEP, as imported into Fusion, mm)
Axes as imported: **+Y is the display face / viewing direction**, and the X-Z plane is the face plane. The board is centred on the origin.
- Cover glass (H0175Y003AMT003): Ø48.98 OD, Y -0.64 → +2.78. Datasheet: Ø48.96 TP OD, Ø44.16 visible area, Ø43.76 active area.
- PCB: Ø46.0.
- Overall stack: Y -9.96 → +2.78, about 12.75 mm deep. The header pins stick out furthest, to -9.95.
- 3× M2 SMT standoffs (SMTSO-M2-3.5ET), bottom face at Y -7.64, centres ≈ (±13.75, 14.7) and (0, -20.5) in X/Z.
  See the PDF for exact positions.
- 1×8 2.54 mm female header along the +Z edge (Z 17.5 → 19.9).
- **USB-C** receptacle on the **-X edge**, opening facing -X: mouth at X -23.79, body Y -7.38 → -3.22 (centreline Y≈-5.3,
  about 8.1 mm behind the glass front), Z ±4.8.
- 2× MX1.25 2P connectors (battery, speaker) near -Z edge, Y down to -8.93.
- Also has a µSD socket, and a PMMA spacer between the glass and the PCB.

## Design brief (agreed with user 2026-09-27)
- **Size:** as small as possible. The limit is fitting a USB-C plug and its cable bend inside and routing the cable out
  hidden (out the back/bottom, not visible from the front).
- **Parts:** lattice **Shell** + press-fit rear **Cap**. This changed from the single shell: the board with the 90° plug
  fitted is about 59 mm wide and can't pass the Ø49 front, so everything loads from the rear. The glass seats against a
  1 mm lip at the front. The cap's 3 posts press on the board's M2 standoffs (with locating pins in their holes).
- **Internals:** the board plus a **speaker** on the board's speaker connector.
- **Retention:** press/friction fit. No screws.
- **USB:** internal pigtail cable, the chenyang 66 mm flat FPC cable (Amazon AU B0FPCMK1J1), USB 2.0, 65 W.
  - 90° male: head 11.2 wide × 7.8 tall, and only **3.5 mm deep** past the mouth. The 6.5 mm plug goes into the port.
  - The flat ribbon (5 × 1 mm) leaves the head along the plug's narrow axis, so it's an up/down angle.
    Insert it so the ribbon runs toward -Y (back).
  - The female end is a plain barrel with **no panel-mount ears**, about 12 × 6.5 × 20 mm (estimated from photos).
    The cap needs a pocket/clamp for it. Get the user to measure it once it arrives.
  - The whole cable is 66 mm, which leaves about 20 mm of ribbon slack to fold inside.
- Style: diamond lattice sphere, a solid flat front ring around the glass, and a solid ring at the rear opening (see `target/`).
- **Speaker:** the official Waveshare 8Ω 2W **2030** cavity speaker (≈20×30×5 mm, MX1.25 2P lead).

## Sizing constraint (worked out 2026-09-27)
The plug hanging off the -X edge is the limiting factor. The sphere has to open up to about r≈38 mm (plus a 2 mm wall)
only about 5 mm behind the glass plane.
- A 90° up/down USB-C plug (head extends about 10–12 mm past the mouth) needs a sphere of about Ø86 with a flat front face of about Ø70.
  The current build is Ø88 with a Ø72 face, which gives 0.78 mm between the 12 mm plug ghost and the shell.
  Measure the real plug and update `plug_head_*`.
- A straight plug (extends about 25–30 mm) would need about Ø110 or more.
