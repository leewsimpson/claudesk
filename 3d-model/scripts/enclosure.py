"""Lattice-sphere enclosure for the Waveshare ESP32-S3-Touch-AMOLED-1.75.

Rebuilds from scratch on every run: components `Enclosure` (Shell, Cap) and `Refs`
(ghost Plug/Speaker bodies for clearance checks - never exported).

Frame = the board STEP as imported: +Y is the viewing direction, board centred on the Y axis,
glass front at y = GLASS_FRONT_Y. USB-C mouth faces -X. Base (desk) side is -Z.
All values mm.
"""
import math
import time

from wslib import (add_bodies, box, cone_y, cut, cyl, cyl_y, fresh_component, intersect, obox,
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
    face_d=72.0,          # flat front face diameter (sphere cut)
    rear_d=66.0,          # rear cut diameter (sphere cut)
    base_d=34.0,          # flat on the desk side
    base_t=3.0,           # floor plate thickness inside the base flat
    # front: lip over the glass edge, glass pocket
    lip_d=46.0,           # clear opening (visible area is 44.16)
    lip_t=1.0,
    lip_chamfer=0.6,
    glass_pocket_d=49.1,  # press fit on the 48.98 glass
    collar_extra=0.5,     # collar material below the glass back
    # rear: collar the cap spigot presses into
    rear_bore_d=59.0,
    rear_collar_h=4.0,
    # cap
    cap_t=2.0,
    spigot_clearance=0.1,  # radial; negative = interference
    spigot_wall=1.6,
    post_d=5.0,
    post_gap=0.0,         # gap between post top and standoff (0 = presses board forward)
    pin_d=1.5,
    pin_len=2.5,
    # speaker (Waveshare 8R 2W "2030" cavity speaker), faces rearward through the cap
    spk_w=30.2, spk_h=20.2, spk_t=5.0, spk_z=-1.0, spk_frame=1.2,
    grille_slot_w=1.6, grille_pitch=3.4, grille_len=15.0,
    # USB-C panel socket in the cap (vertical slot); set screw spacing 0 for none
    usb_x=-22.0, usb_z=0.0, usb_cut_w=3.8, usb_cut_l=9.6, usb_screw_spacing=0.0, usb_screw_d=2.4,
    # 90 deg up/down plug ghost (for clearance)
    plug_head_len=12.0, plug_head_w=12.5, plug_head_t=6.5, plug_boot_len=10.0, plug_boot_d=5.0,
    # lattice
    lattice=True,
    lat_n=36,             # diamonds around the circumference
    lat_aspect=1.3,       # diamond width / height
    strut=1.0,            # strut width between diamonds (>= 2 perimeters of a 0.4 nozzle)
    lat_front_margin=1.0,  # solid band below the front collar
    lat_rear_margin=2.0,
    lat_base_margin=3.0,
)


def derived(p):
    d = dict(p)
    R = p["sphere_d"] / 2
    d["R"] = R
    d["Ri"] = R - p["wall"]
    d["y_face"] = GLASS_FRONT_Y + p["lip_t"]
    d["y_c"] = d["y_face"] - math.sqrt(R ** 2 - (p["face_d"] / 2) ** 2)
    d["y_rear"] = d["y_c"] - math.sqrt(R ** 2 - (p["rear_d"] / 2) ** 2)
    d["z_base"] = -math.sqrt(R ** 2 - (p["base_d"] / 2) ** 2)
    d["y_collar_bottom"] = GLASS_BACK_Y - p["collar_extra"]
    # rear collar underside is a 45 deg cone (printable face-down without supports):
    # find where it meets the inner sphere
    y0, rb, t = d["y_rear"] + p["rear_collar_h"], p["rear_bore_d"] / 2, 0.0
    while rb + t < math.sqrt(max(d["Ri"] ** 2 - (y0 + t - d["y_c"]) ** 2, 0)):
        t += 0.05
    d["y_rear_collar_top"] = y0 + t
    return d


def build_shell(d):
    R, Ri, yc = d["R"], d["Ri"], d["y_c"]
    c = (0, yc, 0)
    big = R + 5
    shell = sphere(c, R)
    cut(shell, sphere(c, Ri))

    # front collar: solid disc under the face, lip + glass pocket bored out
    collar = intersect(box(-big, d["y_collar_bottom"], -big, big, d["y_face"], big), sphere(c, R))
    union(shell, collar)
    # rear collar the cap spigot seats in; 45 deg chamfered underside (overhang-free face-down)
    y0, rb = d["y_rear"] + d["rear_collar_h"], d["rear_bore_d"] / 2
    rear = intersect(box(-big, d["y_rear"], -big, big, d["y_rear_collar_top"] + 1, big), sphere(c, R))
    cut(rear, cone_y(y0, y0 + big, rb, rb + big))
    union(shell, rear)
    # floor plate at the base flat
    floor = intersect(box(-big, d["y_rear"], d["z_base"], big, d["y_face"], d["z_base"] + d["base_t"]), sphere(c, R))
    union(shell, floor)

    # trims
    cut(shell, box(-big, d["y_face"], -big, big, yc + big, big))          # front flat
    cut(shell, box(-big, yc - big, -big, big, d["y_rear"], big))          # rear opening
    cut(shell, box(-big, yc - big, -200, big, yc + big, d["z_base"]))           # base flat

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
    n = d["lat_n"]
    t = d["strut"]
    yc = d["y_c"]
    # latitude limits on the outer surface (relative to sphere centre)
    y_top = (d["y_collar_bottom"] - d["lat_front_margin"]) - yc
    y_bot = (d["y_rear_collar_top"] + d["lat_rear_margin"]) - yc
    z_min = d["z_base"] + d["base_t"] + d["lat_base_margin"]
    lat_max = math.asin(y_top / R)
    lat_min = math.asin(y_bot / R)

    # row spacing from equator pitch and aspect: half-height b = R*dlat = a/aspect
    a_eq = math.pi * Rm / n
    dlat = (a_eq / d["lat_aspect"]) / Rm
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
            if ctr[2] - bh * abs(v[2]) - ah * abs(u[2]) < z_min:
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


def _unit(p):
    m = math.sqrt(sum(c * c for c in p))
    return tuple(c / m for c in p)


def build_cap(d):
    R, yc, yr = d["R"], d["y_c"], d["y_rear"]
    big = R + 5
    cap = intersect(box(-big, yr - d["cap_t"], -big, big, yr, big), sphere((0, yc, 0), R))
    ro = d["rear_bore_d"] / 2 - d["spigot_clearance"]
    top = yr + d["rear_collar_h"] - 0.2
    spig = cyl_y(yr - 0.01, top, ro)
    cut(spig, cyl_y(yr - 1, top + 1, ro - d["spigot_wall"]))
    union(cap, spig)
    # posts + locating pins into the M2 standoffs
    post_top = STANDOFF_BOTTOM_Y - d["post_gap"]
    for x, z in STANDOFFS_XZ:
        union(cap, cyl((x, yr - 0.01, z), (x, post_top, z), d["post_d"] / 2))
        union(cap, cyl((x, post_top - 0.01, z), (x, post_top + d["pin_len"], z), d["pin_d"] / 2))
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
    # USB-C panel socket cut-out (slot long axis along Z)
    ux, uz = d["usb_x"], d["usb_z"]
    rw, rl = d["usb_cut_w"] / 2, d["usb_cut_l"] / 2
    cut(cap, box(ux - rw, yr - d["cap_t"] - 1, uz - (rl - rw), ux + rw, yr + 1, uz + (rl - rw)))
    for s in (-1, 1):
        cut(cap, cyl((ux, yr - d["cap_t"] - 1, uz + s * (rl - rw)), (ux, yr + 1, uz + s * (rl - rw)), rw))
    if d["usb_screw_spacing"] > 0:
        for s in (-1, 1):
            zz = uz + s * d["usb_screw_spacing"] / 2
            cut(cap, cyl((ux, yr - d["cap_t"] - 1, zz), (ux, yr + 1, zz), d["usb_screw_d"] / 2))
    return cap


def build_refs(d):
    """Ghost bodies: 90-degree up/down USB-C plug on the board, speaker on the cap."""
    x0 = USB_MOUTH_X
    x1 = x0 - d["plug_head_len"]
    ht, hw = d["plug_head_t"], d["plug_head_w"]
    plug = box(x1, USB_CENTER_Y - ht / 2, -hw / 2, x0, USB_CENTER_Y + ht / 2, hw / 2)
    bx = x1 + d["plug_boot_d"] / 2 + 1
    union(plug, cyl((bx, USB_CENTER_Y - ht / 2 + 0.01, 0), (bx, USB_CENTER_Y - ht / 2 - d["plug_boot_len"], 0),
                    d["plug_boot_d"] / 2))
    yr = d["y_rear"]
    spk = box(-d["spk_w"] / 2 + 0.1, yr + 0.01, d["spk_z"] - d["spk_h"] / 2 + 0.1,
              d["spk_w"] / 2 - 0.1, yr + d["spk_t"], d["spk_z"] + d["spk_h"] / 2 - 0.1)
    return {"PlugGhost": plug, "SpeakerGhost": spk}


def build(overrides=None):
    t0 = time.time()
    p = dict(P)
    p.update(overrides or {})
    d = derived(p)
    shell = build_shell(d)
    nrows = 0
    if p["lattice"]:
        for tool in lattice_tools(d):
            cut(shell, tool)
            nrows += 1
    cap = build_cap(d)
    enc = fresh_component("Enclosure")
    add_bodies(enc, {"Shell": shell, "Cap": cap})
    refs = fresh_component("Refs")
    ref_bodies = add_bodies(refs, build_refs(d))
    for b in ref_bodies.values():
        b.opacity = 0.4
    print("built in %.1fs, lattice rows %d" % (time.time() - t0, nrows))
    print("sphere centre y=%.2f  face y=%.2f  rear y=%.2f  base z=%.2f  depth=%.1f" % (
        d["y_c"], d["y_face"], d["y_rear"], d["z_base"], d["y_face"] - d["y_rear"] + d["cap_t"]))
    return d
