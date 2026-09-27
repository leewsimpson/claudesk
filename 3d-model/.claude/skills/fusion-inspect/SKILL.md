---
name: fusion-inspect
description: Verify the enclosure in Fusion 360 with clash checks, clearance gaps, section views and screenshots. Use after every build, when checking fit or clearance, or when asked to show or screenshot the model.
---

# Inspecting the enclosure

## Standard pass (after every build)

1. **Checks.** Run `checks.run_checks()` with the `fusion-build` runner. It takes about 40 s with the lattice. It checks for clashes
   between Enclosure and every board body plus the ghosts, then the named gaps in `checks.GAPS`. Done when it prints
   `checks PASS`. On `CLASH`/`TIGHT`, fix the geometry and rebuild. Loosen a gap limit only when the user agrees.
2. **Look.** Take at least one exterior view and one section:
   - Exterior: `wslib.view(eye=(-90, 160, 60), target=(0, -20, 0), up=(0, 0, 1))`, then the MCP `screenshot`
     query with `direction: "current"`, 1000×900.
   - Section: `wslib.section('XY')` (cuts at z=0 through the USB plug) or `'YZ'`, then
     `wslib.view(eye=(0, -20, 300), target=(0, -20, 0))`. Call `wslib.clear_sections()` afterwards.
   - Rear/cap: `wslib.view(eye=(80, -200, 50), target=(0, -20, 0), up=(0, 0, 1))`.
   Done when you've compared the screenshot against `target/` and the intent of the change.

## Tools in `wslib`

- `bodies_of(top_component_name)`: root-context bodies under `Enclosure`, `Refs`, or the board
  `ESP32-S3-TOUCH-AMOLED-1_75_ASM`.
- `clashes(A, B)`: overlap volumes in mm³. Uses a bbox prefilter plus temp-BRep intersection. Fusion's
  `analyzeInterference` silently returns `None` on large body sets, so don't use it.
- `min_distance(a, b)`: gap in mm. `bbox_mm(entity)`.
- `set_visible('Refs', False)` hides the ghosts for clean screenshots.

To add a permanent clearance requirement (a new bought part, a cable path), add a ghost in `enclosure.build_refs`
and a row in `checks.GAPS`, so every later build checks it.
