"""Shared helpers for Fusion scripts in this repo.

Fusion's internal length unit is cm; everything here takes and returns **mm**.
Import from an MCP runner script (see .claude/skills/fusion-build/SKILL.md).
"""
import math
import os

import adsk.core
import adsk.fusion

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

MM = 0.1  # mm -> cm


def app():
    return adsk.core.Application.get()


def design():
    d = adsk.fusion.Design.cast(app().activeProduct)
    if d is None:
        raise RuntimeError("No active Fusion design")
    return d


def root():
    return design().rootComponent


def tbm():
    return adsk.fusion.TemporaryBRepManager.get()


def P(x, y, z):
    """Point3D from mm."""
    return adsk.core.Point3D.create(x * MM, y * MM, z * MM)


def V(x, y, z):
    """Vector3D (unitless, not scaled)."""
    return adsk.core.Vector3D.create(x, y, z)


# ---------------------------------------------------------------- components

def find_occurrence(name, comp=None):
    comp = comp or root()
    for o in comp.occurrences:
        if o.component.name == name:
            return o
    return None


def fresh_component(name):
    """Delete any existing top-level component `name` and return a new empty one."""
    old = find_occurrence(name)
    if old:
        old.deleteMe()
    occ = root().occurrences.addNewComponent(adsk.core.Matrix3D.create())
    occ.component.name = name
    return occ.component


def add_bodies(comp, bodies):
    """Add {name: temp BRepBody} to `comp`. Works in parametric (via a base feature) and direct designs."""
    parametric = design().designType == adsk.fusion.DesignTypes.ParametricDesignType
    base = None
    if parametric:
        base = comp.features.baseFeatures.add()
        base.startEdit()
    out = {}
    for name, b in bodies.items():
        body = comp.bRepBodies.add(b, base) if base else comp.bRepBodies.add(b)
        body.name = name
        out[name] = body
    if base:
        base.finishEdit()
    return out


# ------------------------------------------------------ temp-BRep primitives (mm)

def sphere(center, r):
    return tbm().createSphere(P(*center), r * MM)


def cyl_y(y0, y1, r, x=0.0, z=0.0):
    """Cylinder along Y from y0 to y1."""
    return tbm().createCylinderOrCone(P(x, y0, z), r * MM, P(x, y1, z), r * MM)


def cone_y(y0, y1, r0, r1):
    """Cone/frustum along Y: radius r0 at y0, r1 at y1."""
    return tbm().createCylinderOrCone(P(0, y0, 0), r0 * MM, P(0, y1, 0), r1 * MM)


def cone(p0, r0, p1, r1):
    """Cone/frustum between two points (mm)."""
    return tbm().createCylinderOrCone(P(*p0), r0 * MM, P(*p1), r1 * MM)


def cyl(p0, p1, r):
    return tbm().createCylinderOrCone(P(*p0), r * MM, P(*p1), r * MM)


def box(xmin, ymin, zmin, xmax, ymax, zmax):
    c = P((xmin + xmax) / 2, (ymin + ymax) / 2, (zmin + zmax) / 2)
    obb = adsk.core.OrientedBoundingBox3D.create(
        c, V(1, 0, 0), V(0, 1, 0), (xmax - xmin) * MM, (ymax - ymin) * MM, (zmax - zmin) * MM)
    return tbm().createBox(obb)


def obox(center, length_dir, width_dir, length, width, height):
    """Oriented box: height runs along length_dir x width_dir."""
    obb = adsk.core.OrientedBoundingBox3D.create(
        P(*center), V(*length_dir), V(*width_dir), length * MM, width * MM, height * MM)
    return tbm().createBox(obb)


def _bool(target, tool, op):
    tbm().booleanOperation(target, tool, op)
    return target


def union(target, *tools):
    for t in tools:
        _bool(target, t, adsk.fusion.BooleanTypes.UnionBooleanType)
    return target


def cut(target, *tools):
    for t in tools:
        _bool(target, t, adsk.fusion.BooleanTypes.DifferenceBooleanType)
    return target


def intersect(target, *tools):
    for t in tools:
        _bool(target, t, adsk.fusion.BooleanTypes.IntersectionBooleanType)
    return target


def copy(b):
    return tbm().copy(b)


# ------------------------------------------------------------- inspection

def bbox_mm(entity):
    b = entity.boundingBox
    return tuple(round(v / MM, 2) for v in (
        b.minPoint.x, b.minPoint.y, b.minPoint.z, b.maxPoint.x, b.maxPoint.y, b.maxPoint.z))


def bodies_of(top_name):
    """All visible-tree BRep bodies (root-context proxies) under the top-level occurrence whose
    component is named `top_name` (e.g. 'Enclosure', 'Refs', or the board 'ESP32-S3-TOUCH-AMOLED-1_75_ASM')."""
    top = find_occurrence(top_name)
    if top is None:
        raise KeyError(top_name)
    out = list(top.bRepBodies)
    prefix = top.fullPathName + "+"
    for o in root().allOccurrences:
        if o.fullPathName.startswith(prefix):
            out.extend(o.bRepBodies)
    return out


def _bb_overlap(a, b):
    p, q = a.boundingBox, b.boundingBox
    return (p.minPoint.x < q.maxPoint.x and q.minPoint.x < p.maxPoint.x and
            p.minPoint.y < q.maxPoint.y and q.minPoint.y < p.maxPoint.y and
            p.minPoint.z < q.maxPoint.z and q.minPoint.z < p.maxPoint.z)


def clashes(bodies_a, bodies_b, min_volume_mm3=0.01):
    """Overlap volume between every body in A and every body in B.
    Returns [(nameA, occurrenceB, nameB, mm^3)]. Bounding-box prefilter, then temp-BRep intersection."""
    hits = []
    for a in bodies_a:
        for b in bodies_b:
            if not _bb_overlap(a, b):
                continue
            adsk.doEvents()   # scripts run on Fusion's UI thread: let it breathe between booleans
            x = tbm().copy(a)
            tbm().booleanOperation(x, tbm().copy(b), adsk.fusion.BooleanTypes.IntersectionBooleanType)
            vol = x.volume * 1000
            if vol > min_volume_mm3:
                occ = b.assemblyContext.name if b.assemblyContext else ""
                hits.append((a.name, occ, b.name, round(vol, 3)))
    return hits


def overlap_moved(body, mover, offset_mm):
    """Overlap volume (mm^3) between `body` and `mover` translated by offset_mm."""
    adsk.doEvents()
    m = tbm().copy(mover)
    t = adsk.core.Matrix3D.create()
    t.translation = V(*(c * MM for c in offset_mm))
    tbm().transform(m, t)
    x = tbm().copy(body)
    tbm().booleanOperation(x, m, adsk.fusion.BooleanTypes.IntersectionBooleanType)
    return x.volume * 1000


def min_distance(a, b):
    """Minimum distance in mm between two entities (bodies, faces, points)."""
    r = app().measureManager.measureMinimumDistance(a, b)
    return round(r.value / MM, 3)


# ----------------------------------------------------------------- export

def export_body(body, path, fmt=None):
    """Export a single body to STL/3MF/STEP (by extension)."""
    em = design().exportManager
    ext = (fmt or os.path.splitext(path)[1][1:]).lower()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if ext == "stl":
        o = em.createSTLExportOptions(body, path)
        o.meshRefinement = adsk.fusion.MeshRefinementSettings.MeshRefinementHigh
    elif ext == "3mf":
        o = em.createC3MFExportOptions(body, path)
    elif ext in ("step", "stp"):
        o = em.createSTEPExportOptions(path, body.parentComponent)
    else:
        raise ValueError(ext)
    em.execute(o)
    return path


def export_component(comp, path):
    """Export a component to STEP or F3D (by extension).
    STEP silently skips hidden bodies (a Shell hidden in the GUI gave a 277 KB file), so show them for the export."""
    em = design().exportManager
    ext = os.path.splitext(path)[1][1:].lower()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if ext in ("step", "stp"):
        o = em.createSTEPExportOptions(path, comp)
    elif ext == "f3d":
        o = em.createFusionArchiveExportOptions(path, comp)
    else:
        raise ValueError(ext)
    hidden = [b for b in comp.bRepBodies if not b.isLightBulbOn]
    for b in hidden:
        b.isLightBulbOn = True
    try:
        em.execute(o)
    finally:
        for b in hidden:
            b.isLightBulbOn = False
    return path


def deg(a):
    return math.radians(a)


# ------------------------------------------------------------ viewing

def clear_sections():
    sa = design().analyses.sectionAnalyses
    for i in range(sa.count - 1, -1, -1):
        sa.item(i).deleteMe()


def section(plane="XY", flip=False):
    """Replace any section analysis with one cut on a root origin plane ('XY', 'YZ' or 'XZ')."""
    clear_sections()
    sa = design().analyses.sectionAnalyses
    pl = {"XY": root().xYConstructionPlane, "YZ": root().yZConstructionPlane,
          "XZ": root().xZConstructionPlane}[plane]
    inp = sa.createInput(pl, 0.0)
    inp.flip = flip
    return sa.add(inp)


def set_visible(name, visible=True):
    """Show/hide a top-level component occurrence by component name."""
    occ = find_occurrence(name)
    if occ:
        occ.isLightBulbOn = visible


def view(eye, target=(0, -20, 0), up=(0, 1, 0), fit=True):
    """Point the camera: eye/target in mm."""
    vp = app().activeViewport
    cam = vp.camera
    cam.isSmoothTransition = False
    cam.eye = P(*eye)
    cam.target = P(*target)
    cam.upVector = V(*up)
    vp.camera = cam
    if fit:
        vp.fit()


def export_for_print(body, path, down=(0, 1, 0)):
    """Export `body` as STL oriented for the slicer: model direction `down` points at the bed (-Z),
    the part sits on z=0 and is centred in XY. Uses a throwaway component, deleted afterwards."""
    b = tbm().copy(body)
    dv = V(*down)
    dv.normalize()
    rot = adsk.core.Matrix3D.create()
    rot.setToRotateTo(dv, V(0, 0, -1))
    tbm().transform(b, rot)
    bb = b.boundingBox
    mv = adsk.core.Matrix3D.create()
    mv.translation = V(-(bb.minPoint.x + bb.maxPoint.x) / 2, -(bb.minPoint.y + bb.maxPoint.y) / 2, -bb.minPoint.z)
    tbm().transform(b, mv)
    tmp = fresh_component("_print_tmp")
    try:
        add_bodies(tmp, {body.name: b})
        # exporting a freshly added *body* silently writes nothing; exporting its component works
        em = design().exportManager
        o = em.createSTLExportOptions(tmp, path)
        o.meshRefinement = adsk.fusion.MeshRefinementSettings.MeshRefinementHigh
        em.execute(o)
        if not os.path.exists(path):
            raise RuntimeError("export wrote nothing: " + path)
    finally:
        find_occurrence("_print_tmp").deleteMe()
    return path
