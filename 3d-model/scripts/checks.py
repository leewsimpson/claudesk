"""Standard verification pass for the enclosure. Run after every build (see fusion-inspect skill)."""
import time

import wslib

BOARD = "ESP32-S3-TOUCH-AMOLED-1_75_ASM"

# (label, body in Enclosure, body in Refs, minimum acceptable gap mm)
GAPS = [
    ("plug head to shell", "Shell", "PlugGhost", 0.5),
    ("plug head to cap", "Cap", "PlugGhost", 0.5),
]

# Assembly paths: (enclosure body, ghost, direction, travel mm). The ghost must slide this far with no overlap.
SLIDES = [
    ("Cap", "UsbBarrelGhost", (0, 0, 1), 18.0),   # the USB barrel slides in sideways from +Z
]

# Designed-in interference: (enclosure body, occurrence-name prefix, max mm^3 each). Anything else is a CLASH.
EXPECTED = [
    ("Cap", "SMTSO-M2-3_5ET", 0.2),   # oversize Ø1.75 pins grip the M2 standoff threads
]
# Shell x Cap: the snap hooks sit snap_preload (0.1) into the rear chamfer so they pull the cap tight.
# 4 hooks x ~0.78 mm^3 = 3.13 at 2026-10-04. Anything above this is a CLASH.
SHELL_CAP_PRELOAD_MM3 = 3.5

# Printed-shell volume: any change is a regression unless the user asks for a reprint.
# v1 (36-diamond lattice) printed 2026-09-27 at 39990.1. v2 = Siri-style fine knit (reprint asked 2026-09-28):
# v2 printed, frozen 2026-10-04.
SHELL_FROZEN_MM3 = 28970.5


def run_checks():
    t = time.time()
    enc = wslib.bodies_of("Enclosure")
    refs = wslib.bodies_of("Refs")
    board = wslib.bodies_of(BOARD)
    ok = True

    hits = []
    for h in wslib.clashes(enc, board + refs):
        if any(h[0] == a and h[1].startswith(pre) and h[3] <= mx for a, pre, mx in EXPECTED):
            print("expected %s x %s/%s: %.3f mm^3" % h)
        else:
            hits.append(h)
            print("CLASH %s x %s/%s: %.3f mm^3" % h)
    ok &= not hits

    byname = {b.name: b for b in enc + refs}
    hits = []
    for h in wslib.clashes([byname["Shell"]], [byname["Cap"]]):
        if h[3] <= SHELL_CAP_PRELOAD_MM3:
            print("expected %s x %s/%s: %.3f mm^3 (snap hook preload)" % h)
        else:
            hits.append(h)
            print("CLASH %s x %s/%s: %.3f mm^3" % h)
    ok &= not hits

    vol = byname["Shell"].volume * 1000
    if SHELL_FROZEN_MM3 is None:
        print("shell volume %.1f mm^3 (not frozen yet: set SHELL_FROZEN_MM3 once this revision is printed)" % vol)
    else:
        frozen = abs(vol - SHELL_FROZEN_MM3) < 1.0
        ok &= frozen
        print("shell volume %.1f mm^3 (printed %.1f) %s" % (vol, SHELL_FROZEN_MM3, "unchanged" if frozen else "CHANGED"))
    for label, a, b, need in GAPS:
        gap = wslib.min_distance(byname[a], byname[b])
        flag = "ok" if gap >= need else "TIGHT"
        ok &= gap >= need
        print("gap %-22s %6.2f mm (need %.1f) %s" % (label, gap, need, flag))

    for a, g, dirn, travel in SLIDES:
        worst = max(wslib.overlap_moved(byname[a], byname[g], tuple(c * s for c in dirn))
                    for s in [travel * k / 9 for k in range(10)])
        ok &= worst <= 0.01
        print("slide %s out of %s %.0f mm: worst overlap %.3f mm^3 %s" % (
            g, a, travel, worst, "ok" if worst <= 0.01 else "BLOCKED"))

    for b in enc:
        print("%-6s bbox %s  vol %.1f cm^3" % (b.name, wslib.bbox_mm(b), b.volume))
    print("checks %s in %.1fs" % ("PASS" if ok else "FAIL", time.time() - t))
    return ok
