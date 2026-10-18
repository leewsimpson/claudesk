#!/usr/bin/env python3
"""Convert a TrueType font to an Adafruit-style GFXfont C header.

Adafruit's GFXfont format (used by Arduino_GFX's `setFont(const GFXfont*)`,
see `Arduino_GFX::drawChar()` in
vendor-repo/examples/arduino/libraries/GFX_Library_for_Arduino/src/Arduino_GFX.cpp)
packs every glyph's bitmap as 1 bit per pixel, MSB-first, row-major, with NO
padding between rows -- the bit stream runs continuously across a glyph's
rows and only byte-aligns once the *next* glyph starts. Confirmed against
`drawChar()`'s bit-unpacking loop: `bit` is a free-running counter across
the whole glyph, only refilling `bits` from the next PROGMEM byte every 8
bits regardless of row boundaries.

Per glyph: {bitmapOffset, width, height, xAdvance, xOffset, yOffset}
  - width/height: tight ink bounding box in pixels (0/0 for a blank glyph,
    e.g. space -- drawChar's per-row loop just does nothing when height==0).
  - xAdvance: pen advance in pixels.
  - xOffset: ink bbox left edge, relative to the pen position.
  - yOffset: ink bbox top edge, relative to the BASELINE, negative above it
    (confirmed via drawChar(): `curY = y + yo` where the incoming `y` is the
    baseline row -- no separate top-of-glyph adjustment happens there).

This script renders each codepoint with Pillow, using `anchor="ls"` (left,
baseline) so the drawn image's pixel grid is already baseline-relative --
the ink bbox's offset from the anchor point falls out directly as
xOffset/yOffset with no extra math.

Usage:
    python ttf_to_gfxfont.py <font.ttf> --size <px> --name <CIdentifier> \
        --out <path.h> [--first 0x20] [--last 0x7E] [--threshold 128]

Stdlib + Pillow only.
"""
import argparse
import datetime
import math
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# Generous, fixed-size scratch canvas per glyph. Baseline is placed well
# away from every edge so ascenders, descenders, and any anti-aliasing
# overshoot can never be clipped, even at the largest size this script is
# used for (36px) -- cheap to over-allocate since it's per-glyph and small.
CANVAS_MARGIN_MULT = 4


def render_glyph(font: ImageFont.FreeTypeFont, ch: str, size: int, threshold: int):
    """Render one character and return (width, height, xoff, yoff, advance, rows).

    rows is a list of `width`-long lists of 0/1 ints (row-major), or [] if
    the glyph is blank. width/height/xoff/yoff/advance are ints already
    rounded to whole pixels, matching the GFXglyph field types.
    """
    canvas = size * CANVAS_MARGIN_MULT
    img = Image.new("L", (canvas, canvas), 0)
    draw = ImageDraw.Draw(img)
    origin_x = size  # fixed pen origin within the scratch canvas
    origin_y = canvas // 2  # baseline row
    draw.text((origin_x, origin_y), ch, font=font, fill=255, anchor="ls")

    advance = int(round(draw.textlength(ch, font=font)))

    # Threshold to 1-bit before computing the ink bbox, so the bbox we
    # report exactly matches the bitmap we pack below (no off-by-one from
    # anti-aliased edge pixels that fall below the cut but still nudge
    # Image.getbbox()).
    bw = img.point(lambda p: 255 if p >= threshold else 0)
    bbox = bw.getbbox()
    if bbox is None:
        return 0, 0, 0, 0, advance, []

    left, upper, right, lower = bbox
    width = right - left
    height = lower - upper
    xoff = left - origin_x
    yoff = upper - origin_y

    cropped = bw.crop(bbox)
    pixels = cropped.load()
    rows = [
        [1 if pixels[x, y] else 0 for x in range(width)]
        for y in range(height)
    ]
    return width, height, xoff, yoff, advance, rows


def pack_bits(rows):
    """Pack row-major 0/1 pixels MSB-first into bytes, no per-row padding.

    The bit stream runs continuously across all rows of one glyph; only the
    final byte of the whole glyph is zero-padded out to a full byte, so the
    next glyph starts on a fresh byte boundary (matches drawChar()'s
    free-running `bit` counter, which only refills from a new PROGMEM byte
    every 8 bits regardless of row boundaries).
    """
    out = bytearray()
    cur = 0
    nbits = 0
    for row in rows:
        for b in row:
            cur = (cur << 1) | (1 if b else 0)
            nbits += 1
            if nbits == 8:
                out.append(cur)
                cur = 0
                nbits = 0
    if nbits:
        cur <<= (8 - nbits)
        out.append(cur)
    return bytes(out)


def c_char_comment(cp: int) -> str:
    ch = chr(cp)
    if ch == "\\":
        disp = "'\\\\'"
    elif ch == "'":
        disp = "'\\''"
    else:
        disp = f"'{ch}'"
    return f"0x{cp:02X} {disp}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ttf", help="path to source .ttf file")
    ap.add_argument("--size", type=int, required=True, help="pixel size to render at")
    ap.add_argument("--name", required=True, help="C identifier base name (e.g. Montserrat24)")
    ap.add_argument("--out", required=True, help="output .h path")
    ap.add_argument("--first", type=lambda s: int(s, 0), default=0x20, help="first codepoint (default 0x20)")
    ap.add_argument("--last", type=lambda s: int(s, 0), default=0x7E, help="last codepoint (default 0x7E)")
    ap.add_argument("--threshold", type=int, default=128, help="0-255 coverage cutoff for the 1bpp bitmap (default 128)")
    ap.add_argument("--license", default="SIL Open Font License 1.1", help="license string for the header comment")
    args = ap.parse_args()

    ttf_path = Path(args.ttf)
    font = ImageFont.truetype(str(ttf_path), args.size)
    ascent, descent = font.getmetrics()
    y_advance = ascent + descent  # line height; already whole pixels from Pillow

    bitmaps = bytearray()
    glyphs = []  # (offset, w, h, xadvance, xoff, yoff, codepoint)
    for cp in range(args.first, args.last + 1):
        w, h, xoff, yoff, xadvance, rows = render_glyph(font, chr(cp), args.size, args.threshold)
        offset = len(bitmaps)
        if rows:
            bitmaps += pack_bits(rows)
        glyphs.append((offset, w, h, xadvance, xoff, yoff, cp))

    name = args.name
    lines = []
    lines.append(f"#ifndef {name}_H")
    lines.append(f"#define {name}_H")
    lines.append("")
    lines.append("// Generated by usage-display/tools/ttf_to_gfxfont.py -- do not hand-edit.")
    lines.append(f"// Source font : {ttf_path.as_posix()}")
    lines.append(f"// License     : {args.license}")
    lines.append(f"// Pixel size  : {args.size}")
    lines.append(f"// Generated   : {datetime.date.today().isoformat()}")
    cmdline = (
        f"python tools/ttf_to_gfxfont.py {ttf_path.as_posix()} --size {args.size} "
        f"--name {name} --out {Path(args.out).as_posix()} "
        f"--first 0x{args.first:02X} --last 0x{args.last:02X}"
    )
    lines.append(f"// Regenerate  : {cmdline}")
    lines.append("")
    lines.append("#ifdef __AVR__")
    lines.append("#include <avr/io.h>")
    lines.append("#include <avr/pgmspace.h>")
    lines.append("#elif defined(ESP8266)")
    lines.append("#include <pgmspace.h>")
    lines.append("#undef PROGMEM")
    lines.append("#define PROGMEM STORE_ATTR")
    lines.append("#elif defined(__IMXRT1052__) || defined(__IMXRT1062__)")
    lines.append("// PROGMEM is defefind for T4 to place data in specific memory section")
    lines.append("#undef PROGMEM")
    lines.append("#define PROGMEM")
    lines.append("#else")
    lines.append("#define PROGMEM")
    lines.append("#endif")
    lines.append("")

    # Bitmaps array, 12 bytes per line like the reference header.
    lines.append(f"const uint8_t {name}Bitmaps[] PROGMEM = {{")
    if bitmaps:
        per_line = 12
        for i in range(0, len(bitmaps), per_line):
            chunk = bitmaps[i:i + per_line]
            body = ", ".join(f"0x{b:02X}" for b in chunk)
            suffix = "," if i + per_line < len(bitmaps) else ""
            lines.append(f"  {body}{suffix}")
    lines.append("};")
    lines.append("")

    lines.append(f"const GFXglyph {name}Glyphs[] PROGMEM = {{")
    for i, (offset, w, h, xadvance, xoff, yoff, cp) in enumerate(glyphs):
        comma = "," if i + 1 < len(glyphs) else " };"
        lines.append(
            f"  {{ {offset:6d}, {w:3d}, {h:3d}, {xadvance:3d}, {xoff:4d}, {yoff:4d} }}{comma}"
            f"   // {c_char_comment(cp)}"
        )
    lines.append("")

    lines.append(f"const GFXfont {name} PROGMEM = {{")
    lines.append(f"  (uint8_t  *){name}Bitmaps,")
    lines.append(f"  (GFXglyph *){name}Glyphs,")
    lines.append(f"  0x{args.first:02X}, 0x{args.last:02X}, {y_advance} }};")
    lines.append("")
    approx_bytes = len(bitmaps) + len(glyphs) * 7 + 12
    lines.append(f"// Approx. {approx_bytes} bytes")
    lines.append("")
    lines.append(f"#endif // {name}_H")
    lines.append("")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="ascii")

    cap_h = None
    for (offset, w, h, xadvance, xoff, yoff, cp) in glyphs:
        if cp == ord("H"):
            cap_h = h
            break
    print(f"{out_path}: {len(glyphs)} glyphs, {len(bitmaps)} bitmap bytes, "
          f"yAdvance={y_advance}, cap-height(H)={cap_h}", file=sys.stderr)


if __name__ == "__main__":
    main()
