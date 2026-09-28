"""Lattice-sphere enclosure for the Waveshare ESP32-S3-Touch-AMOLED-1.75.

Rebuilds from scratch on every run: components `Enclosure` (Shell, Cap) and `Refs`
(ghost Plug/Speaker bodies for clearance checks - never exported).

Frame = the board STEP as imported: +Y is the viewing direction, board centred on the Y axis,
glass front at y = GLASS_FRONT_Y. USB-C mouth faces -X. The desk is below -Z, tilted back by `base_tilt`
(see base_down()) so the face looks up at the user.
All values mm.
"""
import math
import time

from wslib import (add_bodies, box, cone, cone_y, cut, cyl, cyl_y, fresh_component, intersect, obox,
                   sphere, union)

# ---- board facts (from boardmodel STEP; see CLAUDE.md) ----
GLASS_FRONT_Y = 2.78
GLASS_BACK_Y = -0.64
GLASS_D = 48.98
STANDOFF_BOTTOM_Y = -7.64
STANDOFFS_XZ = [(13.75, 14.7), (-13.75, 14.7), (0.0, -20.5)]
USB_MOUTH_X = -23.79
USB_CENTER_Y = -5.3

P = dict(
    # sphere
    sphere_d=88.0,
    wall=2.0,
    face_d=53.0,          # front cut diameter: just a thin rim round the glass, the lattice wraps to it
    rear_d=66.0,          # rear cut diameter (sphere cut)
    base_d=34.0,          # flat on the desk side
    base_tilt=30.0,       # deg the face leans back (0 = face vertical, desk flat at -Z)
    base_t=3.0,           # floor plate thickness inside the base flat
    # front: lip over the glass edge, glass pocket
    lip_d=46.0,           # clear opening (visible area is 44.16)
    lip_t=1.0,
    lip_chamfer=0.6,
    glass_pocket_d=49.1,  # press fit on the 48.98 glass
    collar_extra=0.5,     # pocket tube material below the glass back
    front_plate_t=1.6,    # solid front rim height (holds the lip)
    pocket_wall=1.6,      # tube around the glass pocket, from the plate down to the collar bottom
    # rear: collar the cap spigot presses into
    rear_bore_d=59.0,
    rear_collar_h=4.0,
    rear_cone_t=1.6,      # the 45 deg chamfer the snap hooks catch, as a thin cone wall (hollow behind)
    # cap
    cap_t=2.0,
    spigot_clearance=0.15,  # radial slip fit; the snap hooks do the retaining
    spigot_wall=1.6,
    # snap hooks: flex fingers in the spigot catch the shell's 45 deg rear-collar chamfer
    snap_n=4, snap_angle0=45.0, snap_w=10.0, snap_t=0.8, snap_slot=0.8,  # t=0.8: ~half the force of 1.0
    snap_int=0.3,         # radial hook interference with the bore (= finger deflection)
    snap_relief=1.0,      # finger root sunk into the flange for a longer, softer finger
    # pry slot: notch in the cap rim at the top (+Z), between two hooks; coin/screwdriver to open.
    # (The tilted base flat cuts the bottom of the rim, so it can't go on the desk side.)
    pry_angle=90.0, pry_w=10.0, pry_d=1.2,
    post_d=5.0,
    post_gap=0.0,         # posts are rigid columns (~1.6 kN/mm): keep 0, never preload
    pin_d=1.75,           # grips the M2 standoff thread (minor dia ~1.57)
    pin_len=2.5,
    # speaker (Waveshare 8R 2W "2030" cavity speaker), faces rearward through the cap
    spk_w=30.2, spk_h=20.2, spk_t=5.0, spk_z=-1.0, spk_frame=1.2,
    grille_slot_w=1.6, grille_pitch=3.4, grille_len=15.0,
    # USB-C female barrel of the FPC pigtail: pushed in from outside, flush with the cap face,
    # stops against an inner end plate with a slot for the ribbon. ESTIMATED from photos - measure!
    usb_x=-22.0, usb_z=0.0,
    usb_barrel_w=12.2,    # along Z
    usb_barrel_t=6.6,     # along X
    usb_barrel_len=20.0,
    usb_barrel_r=2.0,     # corner radius
    usb_fit=0.1,          # per side
    usb_sleeve_wall=1.2, usb_stop_t=1.2, usb_ribbon_slot=(2.0, 6.0),  # slot x, z
    # 90 deg up/down FPC plug head (chenyang B0FPCMK1J1): 3.5 past the mouth, 11.2 x 7.8
    plug_head_len=3.5, plug_head_w=11.2, plug_head_t=7.8, plug_head_top=3.4,  # top above plug centreline
    ribbon_w=5.0, ribbon_t=1.0,
    # lattice: HomePod/Siri-style knit (target/shell.py defaults) - two counter-rotating rib families,
    # which on a surface of revolution is exactly a staggered grid of diamond holes
    lattice=True,
    lat_pitch=2.1,        # rib spacing, measured square to the ribs, at the equator
    lat_angle=52.0,       # rib angle off the circumferential; >45 gives tall diamonds (steeper = better overhang)
    strut=0.65,           # rib width (the reference prints 0.65 on a 0.4 nozzle; strip gap fill, see fusion-export)
    lat_front_margin=0.3,  # below the front rim
    lat_rear_margin=0.5,   # above the rear collar band
    lat_base_margin=1.5,
)


def derived(p):
    d = dict(p)
    R = p["sphere_d"] / 2
    d["R"] = R
    d["Ri"] = R - p["wall"]
    d["y_face"] = GLASS_FRONT_Y + p["lip_t"]
    d["y_c"] = d["y_face"] - math.sqrt(R ** 2 - (p["face_d"] / 2) ** 2)
    d["y_rear"] = d["y_c"] - math.sqrt(R ** 2 - (p["rear_d"] / 2) ** 2)
    d["base_dist"] = math.sqrt(R ** 2 - (p["base_d"] / 2) ** 2)   # sphere centre to the desk plane
    t = math.radians(p["base_tilt"])
    d["down"] = (0.0, -math.sin(t), -math.cos(t))                 # model direction pointing into the desk
    d["y_collar_bottom"] = GLASS_BACK_Y - p["collar_extra"]
    d["y_plate_bottom"] = d["y_face"] - p["front_plate_t"]
    # rear chamfer: a 45 deg cone from the collar band out to the inner sphere; find where they meet
    y0, rb, t = d["y_rear"] + p["rear_collar_h"], p["rear_bore_d"] / 2, 0.0
    while rb + t < math.sqrt(max(d["Ri"] ** 2 - (y0 + t - d["y_c"]) ** 2, 0)):
        t += 0.05
    d["y_rear_collar_top"] = y0 + t
    return d


def build_shell(d, lattice=()):
    """Sphere wall, lattice cut into the bare wall, then the rims added so they stay solid."""
    R, Ri, yc = d["R"], d["Ri"], d["y_c"]
    c = (0, yc, 0)
    big = R + 5
    shell = sphere(c, R)
    cut(shell, sphere(c, Ri))
    for tool in lattice:
        cut(shell, tool)

    # front: thin rim (holds the lip) + a tube round the glass pocket
    plate = intersect(box(-big, d["y_plate_bottom"], -big, big, d["y_face"], big), sphere(c, R))
    union(shell, plate)
    union(shell, cyl_y(d["y_collar_bottom"], d["y_face"], d["glass_pocket_d"] / 2 + d["pocket_wall"]))
    # rear collar band the cap spigot seats in, then the 45 deg chamfer the snap hooks catch as a
    # thin cone wall out to the sphere - hollow behind it, so the lattice runs down to the band.
    # Built inside the wall only (Ri + a hair to fuse), so it doesn't fill the lattice holes.
    y0, rb = d["y_rear"] + d["rear_collar_h"], d["rear_bore_d"] / 2
    inner = Ri + 0.05
    rear = intersect(box(-big, d["y_rear"], -big, big, d["y_rear_collar_top"] + 1, big), sphere(c, inner))
    cut(rear, cone_y(y0, y0 + big, rb, rb + big))
    off = d["rear_cone_t"] * math.sqrt(2)                 # normal thickness -> radial offset
    hollow = intersect(box(-big, y0, -big, big, d["y_rear_collar_top"] + 2, big), sphere(c, inner))
    cut(hollow, cone_y(y0 - off, y0 - off + big, rb, rb + big))
    cut(rear, hollow)
    union(shell, rear)
    # the band itself is solid through the wall
    union(shell, intersect(box(-big, d["y_rear"], -big, big, y0, big), sphere(c, R)))
    # floor plate at the base flat
    floor = intersect(base_slab(d, d["base_dist"] - d["base_t"], d["base_dist"]), sphere(c, R))
    union(shell, floor)

    # trims
    cut(shell, box(-big, d["y_face"], -big, big, yc + big, big))          # front flat
    cut(shell, box(-big, yc - big, -big, big, d["y_rear"], big))          # rear opening
    cut(shell, base_slab(d, d["base_dist"], d["base_dist"] + 100))              # base flat

    # bores
    cut(shell, cyl_y(d["y_collar_bottom"] - 1, d["y_face"] + 1, d["lip_d"] / 2))
    cut(shell, cyl_y(d["y_collar_bottom"] - 1, d["y_face"] - d["lip_t"], d["glass_pocket_d"] / 2))
    ch = d["lip_chamfer"]
    if ch > 0:
        cut(shell, cone_y(d["y_face"] - ch, d["y_face"] + 0.01, d["lip_d"] / 2, d["lip_d"] / 2 + ch + 0.01))
    cut(shell, cyl_y(d["y_rear"] - 1, d["y_rear"] + d["rear_collar_h"], d["rear_bore_d"] / 2))
    return shell


def lattice_tools(d):
    """Yield one unioned tool body per row of diamond holes."""
    R, wall = d["R"], d["wall"]
    Rm = R - wall / 2
    ang = math.radians(d["lat_angle"])
    n = max(3, round(2 * math.pi * Rm * math.sin(ang) / d["lat_pitch"]))  # ribs per family = diamonds around
    t = d["strut"]
    yc = d["y_c"]
    # latitude limits on the outer surface (relative to sphere centre)
    y_top = (d["y_plate_bottom"] - d["lat_front_margin"]) - yc
    y_bot = (d["y_rear"] + d["rear_collar_h"] + d["lat_rear_margin"]) - yc
    dn = d["down"]
    reach = d["base_dist"] - d["base_t"] - d["lat_base_margin"]    # holes stop short of the floor
    lat_max = math.asin(y_top / R)
    lat_min = math.asin(y_bot / R)

    # row spacing from the rib angle: diamond half-height b = R*dlat = a*tan(angle) at the equator
    a_eq = math.pi * Rm / n
    dlat = a_eq * math.tan(ang) / Rm
    rows = []
    i = int(math.floor(lat_min / dlat))
    while i * dlat <= lat_max:
        rows.append(i)
        i += 1

    for i in rows:
        phi = i * dlat
        a = math.pi * Rm * math.cos(phi) / n
        b = Rm * dlat
        k = 1 - (t / 2) * math.hypot(a, b) / (a * b)
        if k <= 0.2:
            continue
        ah, bh = a * k, b * k
        # hole must fit in the latitude band
        if phi + bh / Rm > lat_max or phi - bh / Rm < lat_min:
            continue
        row_tool = None
        for j in range(n):
            th = (j + (0.5 if i % 2 else 0.0)) * 2 * math.pi / n
            r_hat = (math.cos(phi) * math.cos(th), math.sin(phi), math.cos(phi) * math.sin(th))
            u = (-math.sin(th), 0.0, math.cos(th))
            v = (-math.sin(phi) * math.cos(th), math.cos(phi), -math.sin(phi) * math.sin(th))
            ctr = (Rm * r_hat[0], yc + Rm * r_hat[1], Rm * r_hat[2])
            # skip holes reaching the base floor
            if Rm * _dot(r_hat, dn) + bh * abs(_dot(v, dn)) + ah * abs(_dot(u, dn)) > reach:
                continue
            h = wall + 3.0
            wdt = 2 * ah * bh / math.hypot(ah, bh)
            ln = 4 * (ah + bh)
            d1 = tuple(-ah * u[q] + bh * v[q] for q in range(3))
            d2 = tuple(ah * u[q] + bh * v[q] for q in range(3))
            n1 = _unit(_cross(r_hat, d1))
            n2 = _unit(_cross(r_hat, d2))
            b1 = obox(ctr, _unit(d1), n1, ln, wdt, h)
            b2 = obox(ctr, _unit(d2), n2, ln, wdt, h)
            intersect(b1, b2)
            if row_tool is None:
                row_tool = b1
            else:
                union(row_tool, b1)
        if row_tool is not None:
            yield row_tool


def _cross(p, q):
    return (p[1] * q[2] - p[2] * q[1], p[2] * q[0] - p[0] * q[2], p[0] * q[1] - p[1] * q[0])


def _dot(p, q):
    return sum(a * b for a, b in zip(p, q))


def base_slab(d, t0, t1, size=300.0):
    """Slab square to the desk normal, t0..t1 mm from the sphere centre along `down`."""
    dn, c = d["down"], (0.0, d["y_c"], 0.0)
    mid = tuple(c[q] + dn[q] * (t0 + t1) / 2 for q in range(3))
    return obox(mid, (1, 0, 0), (0, -dn[2], dn[1]), size, size, t1 - t0)


def _unit(p):
    m = math.sqrt(sum(c * c for c in p))
    return tuple(c / m for c in p)


def rrect_y(cx, cz, wx, wz, r, y0, y1):
    """Rounded-rectangle prism along Y."""
    r = min(r, wx / 2 - 0.01, wz / 2 - 0.01)
    b = box(cx - wx / 2 + r, y0, cz - wz / 2, cx + wx / 2 - r, y1, cz + wz / 2)
    union(b, box(cx - wx / 2, y0, cz - wz / 2 + r, cx + wx / 2, y1, cz + wz / 2 - r))
    for sx in (-1, 1):
        for sz in (-1, 1):
            px, pz = cx + sx * (wx / 2 - r), cz + sz * (wz / 2 - r)
            union(b, cyl((px, y0, pz), (px, y1, pz), r))
    return b


def _sector_box(angle, r_in, r_out, width, y0, y1):
    """Box spanning radii r_in..r_out at `angle` (deg, in XZ from +X), `width` tangential, y0..y1."""
    a = math.radians(angle)
    rad = (math.cos(a), 0.0, math.sin(a))
    tan = (-math.sin(a), 0.0, math.cos(a))
    rm = (r_in + r_out) / 2
    c = (rm * rad[0], (y0 + y1) / 2, rm * rad[2])
    return obox(c, (0, 1, 0), tan, y1 - y0, width, r_out - r_in)


def snap_geometry(d):
    """Returns (cut_tool, finger_bodies) for the spigot snap hooks."""
    yr = d["y_rear"]
    rb = d["rear_bore_d"] / 2
    ro = rb - d["spigot_clearance"]
    y0 = yr + d["rear_collar_h"]              # where the shell's 45 deg chamfer starts (r = rb)
    r_p = rb + d["snap_int"]                  # hook peak radius
    y_p = y0 + d["snap_int"] + 0.1            # peak sits just past the chamfer start
    y_t = y_p + 1.2                           # tip (lead-in ramp)
    y_root = yr - d["snap_relief"]
    ri = ro - d["snap_t"]
    cut_tool, fingers = None, []
    for k in range(d["snap_n"]):
        ang = d["snap_angle0"] + k * 360.0 / d["snap_n"]
        slot = _sector_box(ang, ro - d["spigot_wall"] - 0.6, rb + 0.5, d["snap_w"] + 2 * d["snap_slot"],
                           y_root, y_t + 1)
        cut_tool = slot if cut_tool is None else union(cut_tool, slot)
        finger = cyl_y(y_root, y_p, ro)
        hook = cone_y(y_p - (r_p - ro), y_p, ro, r_p)        # 45 deg catch face, mates the chamfer
        union(hook, cone_y(y_p - 0.01, y_t, r_p, ro - 0.3))  # lead-in ramp
        union(finger, hook)
        cut(finger, cyl_y(y_root - 1, y_t + 1, ri))
        intersect(finger, _sector_box(ang, ri - 1, r_p + 1, d["snap_w"], y_root - 1, y_t + 1))
        fingers.append(finger)
    return cut_tool, fingers


def build_cap(d):
    R, yc, yr = d["R"], d["y_c"], d["y_rear"]
    big = R + 5
    cap = intersect(box(-big, yr - d["cap_t"], -big, big, yr, big), sphere((0, yc, 0), R))
    cut(cap, base_slab(d, d["base_dist"], d["base_dist"] + 100))   # the desk flat runs through the cap rim
    ro = d["rear_bore_d"] / 2 - d["spigot_clearance"]
    top = yr + d["rear_collar_h"] - 0.2
    spig = cyl_y(yr - 0.01, top, ro)
    cut(spig, cyl_y(yr - 1, top + 1, ro - d["spigot_wall"]))
    union(cap, spig)
    # pry slot in the rim face that seats on the shell (outside the spigot)
    if d["pry_w"] > 0:
        rb = d["rear_bore_d"] / 2
        cut(cap, _sector_box(d["pry_angle"], rb, R + 2, d["pry_w"], yr - d["pry_d"], yr + 0.01))
    # snap hooks
    if d["snap_n"]:
        tool, fingers = snap_geometry(d)
        cut(cap, tool)
        union(cap, *fingers)
    # posts + locating pins (slightly oversize: they grip the M2 standoff threads), tapered tip
    post_top = STANDOFF_BOTTOM_Y - d["post_gap"]
    pr = d["pin_d"] / 2
    pin_top = post_top + d["pin_len"]
    for x, z in STANDOFFS_XZ:
        union(cap, cyl((x, yr - 0.01, z), (x, post_top, z), d["post_d"] / 2))
        union(cap, cyl((x, post_top - 0.01, z), (x, pin_top - 0.5, z), pr))
        union(cap, cone((x, pin_top - 0.51, z), pr, (x, pin_top, z), pr - 0.35))
    # speaker frame (speaker sits against the cap, facing out through the grille)
    sw, sh, st, sz, f = d["spk_w"], d["spk_h"], d["spk_t"], d["spk_z"], d["spk_frame"]
    frame = box(-sw / 2 - f, yr - 0.01, sz - sh / 2 - f, sw / 2 + f, yr + st, sz + sh / 2 + f)
    cut(frame, box(-sw / 2, yr - 1, sz - sh / 2, sw / 2, yr + st + 1, sz + sh / 2))
    union(cap, frame)
    # grille slots
    nslots = int((sw - 6) // d["grille_pitch"]) + 1
    x0 = -(nslots - 1) * d["grille_pitch"] / 2
    gl = min(d["grille_len"], sh - 3)
    for k in range(nslots):
        x = x0 + k * d["grille_pitch"]
        w = d["grille_slot_w"]
        cut(cap, box(x - w / 2, yr - d["cap_t"] - 1, sz - gl / 2, x + w / 2, yr + 1, sz + gl / 2))
    # USB-C female barrel sleeve: barrel goes in from outside, flush, stops on the end plate
    ux, uz = d["usb_x"], d["usb_z"]
    bt, bw = d["usb_barrel_t"] + 2 * d["usb_fit"], d["usb_barrel_w"] + 2 * d["usb_fit"]
    wl = d["usb_sleeve_wall"]
    y_out = yr - d["cap_t"]
    y_stop = y_out + d["usb_barrel_len"]
    union(cap, rrect_y(ux, uz, bt + 2 * wl, bw + 2 * wl, d["usb_barrel_r"] + wl, yr - 0.01,
                       y_stop + d["usb_stop_t"]))
    cut(cap, rrect_y(ux, uz, bt, bw, d["usb_barrel_r"] + d["usb_fit"], y_out - 1, y_stop))
    sx, sz_ = d["usb_ribbon_slot"]
    cut(cap, box(ux - sx / 2, y_stop - 1, uz - sz_ / 2, ux + sx / 2, y_stop + d["usb_stop_t"] + 1, uz + sz_ / 2))
    return cap


def build_refs(d):
    """Ghost bodies: FPC 90-degree plug head + ribbon stub, speaker, female USB barrel."""
    x0 = USB_MOUTH_X
    x1 = x0 - d["plug_head_len"]
    top = USB_CENTER_Y + d["plug_head_top"]
    hw = d["plug_head_w"]
    plug = box(x1, top - d["plug_head_t"], -hw / 2, x0, top, hw / 2)
    rw, rt = d["ribbon_w"], d["ribbon_t"]
    union(plug, box(x1 + 0.5, top - d["plug_head_t"] - 12, -rw / 2, x1 + 0.5 + rt,
                    top - d["plug_head_t"] + 0.01, rw / 2))
    yr = d["y_rear"]
    spk = box(-d["spk_w"] / 2 + 0.1, yr + 0.01, d["spk_z"] - d["spk_h"] / 2 + 0.1,
              d["spk_w"] / 2 - 0.1, yr + d["spk_t"], d["spk_z"] + d["spk_h"] / 2 - 0.1)
    y_out = yr - d["cap_t"]
    barrel = rrect_y(d["usb_x"], d["usb_z"], d["usb_barrel_t"] - 0.02, d["usb_barrel_w"] - 0.02,
                     d["usb_barrel_r"], y_out, y_out + d["usb_barrel_len"] - 0.01)
    return {"PlugGhost": plug, "SpeakerGhost": spk, "UsbBarrelGhost": barrel}


def build(overrides=None):
    t0 = time.time()
    p = dict(P)
    p.update(overrides or {})
    d = derived(p)
    tools = list(lattice_tools(d)) if p["lattice"] else []
    nrows = len(tools)
    shell = build_shell(d, tools)
    cap = build_cap(d)
    enc = fresh_component("Enclosure")
    add_bodies(enc, {"Shell": shell, "Cap": cap})
    refs = fresh_component("Refs")
    ref_bodies = add_bodies(refs, build_refs(d))
    for b in ref_bodies.values():
        b.opacity = 0.4
    print("built in %.1fs, lattice rows %d" % (time.time() - t0, nrows))
    print("sphere centre y=%.2f  face y=%.2f  rear y=%.2f  base %.1f mm at %g deg  depth=%.1f" % (
        d["y_c"], d["y_face"], d["y_rear"], d["base_dist"], d["base_tilt"], d["y_face"] - d["y_rear"] + d["cap_t"]))
    return d
