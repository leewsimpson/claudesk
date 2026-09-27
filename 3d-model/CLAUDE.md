# waveshare-model

A 3D-printable enclosure for the **Waveshare ESP32-S3-Touch-AMOLED-1.75** (round 1.75" AMOLED + touch).
We model it in **Fusion 360 through the Fusion MCP** (`mcp__fusion__*`), by running Python API scripts.

## Layout
- `boardmodel/`: the official Waveshare drawings (STEP, DWG, PDF). Treat them as the source of truth for board geometry. Don't edit them.
- `target/`: reference photos of the design we're aiming for: a HomePod-mini-style sphere with a diamond lattice
  shell, a solid ring at the front holding the display flush, and a solid ring at the back opening.
- `scripts/`: Fusion API Python scripts used to build the model. Keep these reproducible: each script defines
  `run(_context)`, and dimensions are Fusion user parameters rather than magic numbers.
- `cad/`: exported Fusion archives (`.f3d`) and STEP of the enclosure.
- `exports/`: STL/3MF for printing (gitignored).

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
- Includes µSD socket, 2× JST battery/speaker connectors, and a PMMA spacer between the glass and the PCB.

## Fusion MCP notes
- Internal units are **cm**, so multiply by 10 when printing mm.
- Don't catch exceptions in scripts. Let them surface so failures are visible.
- Check the result after each step with a `screenshot` query.

## Design brief (agreed with user 2026-09-27)
- **Size:** as small as possible. The limit is fitting a USB-C plug and its cable bend inside and routing the cable out
  hidden (out the back/bottom, not visible from the front).
- **Parts:** a single lattice shell (simplest). The display drops in from the front.
- **Internals:** the board plus a **speaker** on the board's speaker connector.
- **Retention:** press/friction fit. The glass seats on a lip in the front ring and is clamped/held from behind. No screws.
- Style: diamond lattice sphere, a solid flat front ring around the glass, and a solid ring at the rear opening (see `target/`).
- **Speaker:** the official Waveshare 8Ω 2W **2030** cavity speaker (≈20×30×5 mm, MX1.25 2P lead).

## Sizing constraint (worked out 2026-09-27)
The plug hanging off the -X edge is the limiting factor. The sphere has to open up to about r≈38 mm (plus a 2 mm wall)
only about 5 mm behind the glass plane.
- A 90° up/down USB-C plug (head extends about 10–12 mm past the mouth) needs a sphere of about Ø86 with a flat front face of about Ø70.
- A straight plug (extends about 25–30 mm) would need about Ø110 or more.
