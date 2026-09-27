"""Standard verification pass for the enclosure. Run after every build (see fusion-inspect skill)."""
import time

import wslib

BOARD = "ESP32-S3-TOUCH-AMOLED-1_75_ASM"

# (label, body in Enclosure, body in Refs, minimum acceptable gap mm)
GAPS = [
    ("plug head to shell", "Shell", "PlugGhost", 0.5),
    ("plug head to cap", "Cap", "PlugGhost", 0.5),
]


def run_checks():
    t = time.time()
    enc = wslib.bodies_of("Enclosure")
    refs = wslib.bodies_of("Refs")
    board = wslib.bodies_of(BOARD)
    ok = True

    hits = wslib.clashes(enc, board + refs)
    for h in hits:
        print("CLASH %s x %s/%s: %.3f mm^3" % h)
    ok &= not hits

    byname = {b.name: b for b in enc + refs}
    for label, a, b, need in GAPS:
        gap = wslib.min_distance(byname[a], byname[b])
        flag = "ok" if gap >= need else "TIGHT"
        ok &= gap >= need
        print("gap %-22s %6.2f mm (need %.1f) %s" % (label, gap, need, flag))

    for b in enc:
        print("%-6s bbox %s  vol %.1f cm^3" % (b.name, wslib.bbox_mm(b), b.volume))
    print("checks %s in %.1fs" % ("PASS" if ok else "FAIL", time.time() - t))
    return ok
