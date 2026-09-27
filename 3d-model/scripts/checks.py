"""Standard verification pass for the enclosure. Run after every build (see fusion-inspect skill)."""
import time

import wslib

BOARD = "ESP32-S3-TOUCH-AMOLED-1_75_ASM"

# (label, body in Enclosure, body in Refs, minimum acceptable gap mm)
GAPS = [
    ("plug head to shell", "Shell", "PlugGhost", 0.5),
    ("plug head to cap", "Cap", "PlugGhost", 0.5),
]

# Designed-in interference: (enclosure body, occurrence-name prefix, max mm^3 each). Anything else is a CLASH.
EXPECTED = [
    ("Cap", "SMTSO-M2-3_5ET", 0.2),   # oversize Ø1.75 pins grip the M2 standoff threads
]

# Shell v1 is already printed (2026-09-27): any change to it is a regression unless the user asks for a reprint.
SHELL_FROZEN_MM3 = 39990.1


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
    hits = wslib.clashes([byname["Shell"]], [byname["Cap"]])
    for h in hits:
        print("CLASH %s x %s/%s: %.3f mm^3" % h)
    ok &= not hits

    vol = byname["Shell"].volume * 1000
    frozen = abs(vol - SHELL_FROZEN_MM3) < 1.0
    ok &= frozen
    print("shell volume %.1f mm^3 (printed v1 %.1f) %s" % (vol, SHELL_FROZEN_MM3, "unchanged" if frozen else "CHANGED"))
    for label, a, b, need in GAPS:
        gap = wslib.min_distance(byname[a], byname[b])
        flag = "ok" if gap >= need else "TIGHT"
        ok &= gap >= need
        print("gap %-22s %6.2f mm (need %.1f) %s" % (label, gap, need, flag))

    for b in enc:
        print("%-6s bbox %s  vol %.1f cm^3" % (b.name, wslib.bbox_mm(b), b.volume))
    print("checks %s in %.1fs" % ("PASS" if ok else "FAIL", time.time() - t))
    return ok
