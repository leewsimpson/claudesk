---
name: fusion-export
description: Export the enclosure's printable parts (STL/3MF) and CAD (STEP/F3D) from Fusion 360. Use when the user wants files to print, slice, share, or archive a design revision.
---

# Exporting

Only export a build that passed `fusion-inspect`. Ghost bodies in `Refs` are never exported.

Run with the `fusion-build` runner:

```python
import os
enc = wslib.find_occurrence('Enclosure').component
out = os.path.join(wslib.REPO, 'exports')
down = {'Shell': (0, 1, 0), 'Cap': (0, -1, 0)}   # model direction that faces the print bed
for b in enc.bRepBodies:
    wslib.export_for_print(b, os.path.join(out, b.name.lower() + '.stl'), down[b.name])
wslib.export_component(enc, os.path.join(wslib.REPO, 'cad', 'enclosure.step'))
```

- `export_for_print` writes STLs **already in print orientation**: the part sits on z=0 and is centred in XY, so the user
  doesn't have to rotate anything in the slicer. When you add a new body, add its bed-facing direction to `down`.
  - Shell: **front face down**. The lattice diamonds are self-supporting, the lip is the first layers, and the rear
    collar has a 45° underside so it needs no supports.
  - Cap: **outer face down**. The posts stand vertical.
  - Any new geometry must print in these orientations without supports. Keep downward-facing surfaces at ≥45°.
- Gotcha: `exportManager` silently writes **nothing** for a body that was just added to a component (native or
  proxy). Export the component instead, which is what `export_for_print` does, and assert the file exists afterwards.
- `exports/` holds printables and is gitignored. `cad/enclosure.step` is committed as the revision's CAD snapshot.
- Done when the files exist on disk and pass a sanity check: 0 non-manifold edges, min z = 0, and volume matches the body.
  List them for the user with their sizes.
