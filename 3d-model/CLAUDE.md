# 3d-model (enclosure)

A 3D-printable enclosure for the **Waveshare ESP32-S3-Touch-AMOLED-1.75** (round 1.75" AMOLED + touch).
We model it in **Fusion 360 through the Fusion MCP** (`mcp__fusion__*`), by running Python API scripts.

## Layout
- `boardmodel/`: the official Waveshare drawings (STEP, DWG, PDF). Treat them as the source of truth for board geometry. Don't edit them.
- `target/` (local only, gitignored — third-party images): reference photos of the design we're aiming for: a HomePod-mini-style sphere with a diamond lattice
  shell, a solid ring at the front holding the display flush, and a solid ring at the back opening.
- `scripts/`: **the source of truth for the model.**
  - `enclosure.py`: the `P` parameter dict, plus `build()`, which rebuilds the whole enclosure.
  - `checks.py`: the verification pass.
  - `wslib.py`: mm-based helpers for temp-BRep modelling, clash checks, views and export.
- `cad/enclosure.step`: a CAD snapshot of the current revision. `exports/`: 3MF/STL printables, committed so people can print without Fusion.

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
- **Parts:** lattice **Shell** + rear **Cap**. Everything loads from the rear, because the board with the plug fitted is
  about 50 mm wide and can't pass the Ø49 front.
  - **Retention stack:** the 1 mm front lip stops the glass going forward, and the Ø49.1 pocket locates it sideways.
  - The cap's 3 posts bear on the board's M2 standoffs. Their Ø1.75 pins grip the standoff threads, which also stops the
    board rotating.
  - The cap is held in by 4 **snap fingers** (0.8 mm thick, at 25°/115°/205°/295°, rotated from 45° on 2026-10-04 to clear the USB slide-in notch) whose 45° hooks catch the shell's
    45° rear-collar chamfer. Cap v3 (2026-10-04, after the v2 cap printed loose with weak clips): hooks 0.8 mm deep (was 0.3),
    seated 0.1 mm into the chamfer (`snap_preload`) so the fingers stay flexed and pull the cap tight and centred,
    fingers rooted 1.4 mm into the plate (~2.6% bending strain), spigot clearance 0.08 radial (was 0.15).
  - **Opening:** a pry slot (10 × 1.2 mm) in the cap rim at the top (+Z), between two hooks. It can't go on the desk side
    because the tilted base flat cuts the bottom of the rim. Twist a coin or
    flat screwdriver in it and the cap tilts out.
  - Posts are rigid columns (about 1.6 kN/mm), so keep `post_gap` at 0 and never preload them. Take up any slack with a thin
    foam pad.
- **Shell v1 was PRINTED (2026-09-27)** with a coarse 36-diamond lattice. **Shell v2 (reprint, asked 2026-09-28)** swaps
  in a Siri/HomePod-mini-style fine knit, from the reference `target/shell.py`: 2.1 mm pitch, 0.65 mm ribs at 52°, about 48% open.
  - **No flat front ring.** The sphere is cut at Ø53 (`face_d`), so the lattice curves all the way around to a thin rim
    at the glass (1.6 mm rim plate + a 1.6 mm tube around the pocket). The rear chamfer the hooks catch is a hollow
    1.6 mm cone, so the lattice runs down to the 4 mm rear band. Same Ø88 sphere, but depth grew from 56 to 66 mm.
  - **Tilted:** the desk flat is rotated so the screen leans back 30° (`base_tilt`) and faces the user. The cap gets the
    same flat cut.
  - **Printed rear-down**, not face-down.
  Once v2 is printed, set `SHELL_FROZEN_MM3` in `checks.py` to its volume. After that, treat the shell as frozen again,
  and only change shell parameters if the user asks for a reprint.
- **Internals:** the board plus a **speaker** on the board's speaker connector.
- **Retention:** press/friction fit. No screws.
- **USB:** internal pigtail cable, the chenyang 66 mm flat FPC cable (Amazon AU B0FPCMK1J1), USB 2.0, 65 W.
  - 90° male: head 11.2 wide × 7.8 tall, and only **3.5 mm deep** past the mouth. The 6.5 mm plug goes into the port.
  - The flat ribbon (5 × 1 mm) leaves the head along the plug's narrow axis, so it's an up/down angle.
    Insert it so the ribbon runs toward -Y (back).
  - The female end is a plain barrel with **no panel-mount ears**. The user measured it (2026-10-04) at 10.5 wide × 5.3 thick × 16.3 long
    (`usb_barrel_*`). Its corner radius wasn't measured, so the pocket uses a tight 1.0.
    - Both ends of the cable are fixed, so nothing can be threaded through. The barrel **slides into the sleeve
      sideways from +Z** (decided 2026-10-04), with the cap off the shell. The sleeve's +Z wall is open (5.6 wide), and so is the end plate's ribbon slot.
      The spigot is notched along the slide path, and the shell's rear band hides the notch.
    - The barrel sits on the cap plate's inner face between a 0.8 mm lip (`usb_lip_t`) and the end plate, so it has a
      positive stop both ways. It gets a drop of CA glue to stop it sliding back out.
    - From outside you see a 13.5 × 7.5 recess, 1.2 mm deep (`usb_recess`), for the plug's grip, and a 9.6 × 4.0 socket
      opening (`usb_mouth`). The plug seats about 0.8 mm deeper than it would in a flush socket.
    - `checks.SLIDES` checks that the slide path stays clear. Nothing passes through the cap's rear face or rim.
  - The whole cable is 66 mm, which leaves about 20 mm of ribbon slack to fold inside.
- Style: fine diamond-knit lattice sphere (see `target/siri speaker.png`), lattice right up to a thin rim at the glass and a thin band at the rear opening (see `target/`).
- **Speaker:** the official Waveshare 8Ω 2W **2030** cavity speaker (≈20×30×5 mm, MX1.25 2P lead).

## Sizing constraint (worked out 2026-09-27)
The plug hanging off the -X edge is the limiting factor. The sphere has to open up to about r≈38 mm (plus a 2 mm wall)
only about 5 mm behind the glass plane.
- A 90° up/down USB-C plug (head extends about 10–12 mm past the mouth) needs a sphere of about Ø86 with a flat front face of about Ø70.
  The current build is Ø88 (v2 cut at a Ø53 face). The real plug is only 3.5 mm deep, and clears the shell by 0.76 mm.
  Measure the real plug and update `plug_head_*`.
- A straight plug (extends about 25–30 mm) would need about Ø110 or more.
