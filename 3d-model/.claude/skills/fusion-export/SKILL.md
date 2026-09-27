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
for b in enc.bRepBodies:
    wslib.export_body(b, os.path.join(out, b.name.lower() + '.3mf'))   # or .stl
wslib.export_component(enc, os.path.join(wslib.REPO, 'cad', 'enclosure.step'))
```

- `exports/` holds printables and is gitignored. `cad/enclosure.step` is committed as the revision's CAD snapshot.
- Print orientation for the user:
  - Shell: print with the **front face down on the bed**. The lattice diamonds are self-supporting, and the lip over the glass is the first layers.
  - Cap: print with the **outer face down**. The posts stand vertical.
- Done when the files exist on disk. List them with their sizes.
