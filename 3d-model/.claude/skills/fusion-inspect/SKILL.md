---
name: fusion-inspect
description: Verify the enclosure in Fusion 360 with clash checks, clearance gaps, section views and screenshots. Use after every build, when checking fit or clearance, or when asked to show or screenshot the model.
---

# Inspecting the enclosure

## Standard pass (after every build)

1. **Checks.** Run `checks.run_checks()` with the `fusion-build` runner. It takes about 3 min with the v2 fine lattice. It checks for clashes
   between Enclosure and every board body plus the ghosts, Shell vs Cap, the frozen printed-shell volume, then the named
   gaps in `checks.GAPS`. Designed-in interference (the pins gripping the standoffs) is listed in `checks.EXPECTED`
   and prints as `expected`. Done when it prints `checks PASS`. On `CLASH`/`TIGHT`, fix the geometry and rebuild. Loosen a gap limit only when the user agrees.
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

To inspect a feature that isn't on an origin plane (e.g. the snap fingers at 45°), add a temporary construction
plane with `constructionPlanes.createInput().setByAngle(root.yConstructionAxis, '<angle> deg', root.xYConstructionPlane)`,
section on it, zoom with `camera.setExtents(w_cm, h_cm)`, then delete the plane and the section.

To add a permanent clearance requirement (a new bought part, a cable path), add a ghost in `enclosure.build_refs`
and a row in `checks.GAPS`, so every later build checks it.
