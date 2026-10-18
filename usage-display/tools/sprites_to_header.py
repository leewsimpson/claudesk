#!/usr/bin/env python3
"""sprites_to_header.py -- pet sprite assets -> palette-indexed 4bpp C headers.

Sources live in usage-display/assets/pets/<pet>/ (the folder name is the pet
id: 1-12 chars of [a-z0-9]). Output goes to usage-display/include/pets/:

    pet_types.h     shared structs / animation ids (fixed content)
    pet_<id>.h      one per pet: RGB565 palette + packed pixels + anim table
    pets.h          registry + petFind(id) -- the only file main.cpp includes

Output is deterministic: no timestamps, stable ordering, so regenerating
reproduces the headers byte-for-byte (same contract as ttf_to_gfxfont.py).
Adding a pet is "add assets/pets/<id>/ and rerun this script".

TEXT GRID FORMAT (any *.txt in the pet folder, read in name order):

    # comment                     blank lines and '#' lines are ignored
    pet cat                       optional; must equal the folder name
    pal K 6b3414                  palette legend: one char -> RRGGBB hex
    anim sit 3                    start an animation: name, frames/second
    frame                         start a frame; the next 24 lines are rows
    ................................   exactly 32 chars per row,
    ...                                '.' = transparent, other chars must
                                       be declared by a `pal` line

Animation names are fixed (see ANIMS): sit work wait ask doze sleep oops yay
dizzy away, plus `tired`, the one-frame-set sweat-drop overlay drawn on top
of whatever is playing. 1-4 frames each; a pet may omit animations (the
firmware falls back to `sit`; a missing `tired` just means no overlay).
At most 15 distinct colours per pet (index 0 is transparent).

PNG INPUT (optional, needs Pillow): <anim>.png in the pet folder is a
horizontal strip of N 32x24 frames (alpha < 128 = transparent). Its fps comes
from an `anim <name> <fps>` line with no frames in a .txt (default 4). Text
and PNG sources can be mixed; PNG colours are appended to the palette in
sorted RGB order after the text legend's colours (in declaration order).

PREVIEW (optional, needs Pillow): --preview DIR writes <id>_sheet.png (every
animation, every frame, 6x on black) and one <id>_<anim>.gif per animation.

Usage:
    python tools/sprites_to_header.py                  # regenerate everything
    python tools/sprites_to_header.py --preview DIR    # ...and render previews
    python tools/sprites_to_header.py --check          # exit 1 if headers are stale
"""
import argparse
import os
import re
import sys

SPRITE_W, SPRITE_H = 32, 24
ANIMS = ["sit", "work", "wait", "ask", "doze", "sleep", "oops", "yay", "dizzy", "away", "tired"]
MAX_FRAMES = 4
MAX_COLORS = 15
DEFAULT_PET = "cat"
DEFAULT_PNG_FPS = 4.0
ID_RE = re.compile(r"^[a-z0-9]{1,12}$")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, ".."))


class SpriteError(Exception):
    pass


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

class Pet:
    def __init__(self, pet_id):
        self.id = pet_id
        self.legend = {}      # char -> (r, g, b)
        self.legend_order = []
        self.fps = {}         # anim -> float
        self.frames = {}      # anim -> list of frames; frame = list of rows of (r,g,b)|None


def parse_hex(tok, where):
    if not re.fullmatch(r"[0-9a-fA-F]{6}", tok):
        raise SpriteError(f"{where}: bad colour '{tok}' (want RRGGBB)")
    return tuple(int(tok[i:i + 2], 16) for i in (0, 2, 4))


def parse_text(pet, path):
    with open(path, "r", encoding="ascii") as f:
        lines = f.read().split("\n")
    cur = None            # current anim name
    rows_left = 0
    frame = None
    for n, raw in enumerate(lines, 1):
        where = f"{os.path.basename(path)}:{n}"
        line = raw.rstrip("\r")
        if rows_left:
            if len(line) != SPRITE_W:
                raise SpriteError(f"{where}: frame row must be exactly {SPRITE_W} chars, got {len(line)}")
            row = []
            for ch in line:
                if ch == ".":
                    row.append(None)
                elif ch in pet.legend:
                    row.append(pet.legend[ch])
                else:
                    raise SpriteError(f"{where}: '{ch}' is not declared by a `pal` line")
            frame.append(row)
            rows_left -= 1
            continue
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        tok = s.split()
        if tok[0] == "pet":
            if len(tok) != 2 or tok[1] != pet.id:
                raise SpriteError(f"{where}: `pet {tok[1:]}` must equal the folder name '{pet.id}'")
        elif tok[0] == "pal":
            if len(tok) != 3 or len(tok[1]) != 1 or tok[1] == ".":
                raise SpriteError(f"{where}: want `pal <char> RRGGBB` (char may not be '.')")
            if tok[1] in pet.legend:
                raise SpriteError(f"{where}: palette char '{tok[1]}' declared twice")
            pet.legend[tok[1]] = parse_hex(tok[2], where)
            pet.legend_order.append(tok[1])
        elif tok[0] == "anim":
            if len(tok) != 3 or tok[1] not in ANIMS:
                raise SpriteError(f"{where}: want `anim <name> <fps>` with name in {ANIMS}")
            try:
                fps = float(tok[2])
            except ValueError:
                raise SpriteError(f"{where}: bad fps '{tok[2]}'")
            if fps <= 0:
                raise SpriteError(f"{where}: fps must be > 0")
            cur = tok[1]
            pet.fps[cur] = fps
            pet.frames.setdefault(cur, [])
        elif tok[0] == "frame":
            if cur is None:
                raise SpriteError(f"{where}: `frame` before any `anim`")
            frame = []
            pet.frames[cur].append(frame)
            rows_left = SPRITE_H
        else:
            raise SpriteError(f"{where}: unknown directive '{tok[0]}'")
    if rows_left:
        raise SpriteError(f"{os.path.basename(path)}: file ends inside a frame ({rows_left} rows missing)")


def parse_png(pet, path, anim):
    try:
        from PIL import Image
    except ImportError:
        raise SpriteError(f"{path}: PNG input needs Pillow (python -m pip install pillow)")
    im = Image.open(path).convert("RGBA")
    w, h = im.size
    if h != SPRITE_H or w % SPRITE_W or w == 0:
        raise SpriteError(f"{path}: want a strip of {SPRITE_W}x{SPRITE_H} frames, got {w}x{h}")
    frames = []
    px = im.load()
    for fi in range(w // SPRITE_W):
        fr = []
        for y in range(SPRITE_H):
            fr.append([(px[fi * SPRITE_W + x, y][:3] if px[fi * SPRITE_W + x, y][3] >= 128 else None)
                       for x in range(SPRITE_W)])
        frames.append(fr)
    pet.frames[anim] = frames
    pet.fps.setdefault(anim, DEFAULT_PNG_FPS)


def load_pet(pet_dir):
    pet = Pet(os.path.basename(os.path.normpath(pet_dir)))
    if not ID_RE.match(pet.id):
        raise SpriteError(f"pet folder '{pet.id}': id must match [a-z0-9]{{1,12}}")
    names = sorted(os.listdir(pet_dir))
    for name in names:
        if name.endswith(".txt"):
            parse_text(pet, os.path.join(pet_dir, name))
    for name in names:
        if name.endswith(".png"):
            anim = name[:-4]
            if anim not in ANIMS:
                raise SpriteError(f"{name}: PNG name must be one of {ANIMS}")
            if pet.frames.get(anim):
                raise SpriteError(f"{name}: animation '{anim}' already has text-grid frames")
            parse_png(pet, os.path.join(pet_dir, name), anim)
    for anim, frs in list(pet.frames.items()):
        if not frs:
            del pet.frames[anim]
            pet.fps.pop(anim, None)
            continue
        if len(frs) > MAX_FRAMES:
            raise SpriteError(f"{pet.id}/{anim}: {len(frs)} frames (max {MAX_FRAMES})")
    if "sit" not in pet.frames:
        raise SpriteError(f"{pet.id}: every pet needs a `sit` animation (it is the fallback for all others)")
    return pet


# ---------------------------------------------------------------------------
# Palette + packing
# ---------------------------------------------------------------------------

def build_palette(pet):
    """Colours in a stable order: used legend colours in declaration order,
    then any other (PNG) colours sorted by RGB. Returns list of (r,g,b)."""
    used = set()
    for anim in ANIMS:
        for fr in pet.frames.get(anim, []):
            for row in fr:
                used.update(c for c in row if c is not None)
    pal = []
    for ch in pet.legend_order:
        c = pet.legend[ch]
        if c in used and c not in pal:
            pal.append(c)
    pal += sorted(used - set(pal))
    if len(pal) > MAX_COLORS:
        raise SpriteError(f"{pet.id}: {len(pal)} colours used, max {MAX_COLORS} (index 0 is transparent)")
    return pal


def rgb565(c):
    r, g, b = c
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def pack_pixels(pet, pal):
    idx = {c: i + 1 for i, c in enumerate(pal)}
    data = bytearray()
    table = {}   # anim -> (first_frame, count, frame_ms)
    nframe = 0
    for anim in ANIMS:
        frs = pet.frames.get(anim)
        if not frs:
            continue
        table[anim] = (nframe, len(frs), max(1, int(round(1000.0 / pet.fps[anim]))))
        for fr in frs:
            for row in fr:
                for x in range(0, SPRITE_W, 2):
                    a = idx[row[x]] if row[x] is not None else 0
                    b = idx[row[x + 1]] if row[x + 1] is not None else 0
                    data.append((a << 4) | b)   # even x in the high nibble
            nframe += 1
    return bytes(data), table


# ---------------------------------------------------------------------------
# Header emission
# ---------------------------------------------------------------------------

TYPES_H = """\
// GENERATED by tools/sprites_to_header.py -- do not edit.
//
// Shared types for the desk-pet sprite headers (pets/pet_<id>.h).
// Pixels are palette-indexed 4bpp: a nibble of 0 = transparent, 1..15 index
// PetDef::palette directly (slot 0 is unused). Two pixels per byte, even x
// in the HIGH nibble,
// rows top to bottom, frames of PET_SPRITE_W x PET_SPRITE_H back to back.
#pragma once

#include <stdint.h>

constexpr int PET_SPRITE_W = 32;
constexpr int PET_SPRITE_H = 24;
constexpr int PET_FRAME_BYTES = PET_SPRITE_W * PET_SPRITE_H / 2;

// Order matches ANIMS in the generator. PET_ANIM_TIRED is an overlay (the
// sweat drop), not a mood.
enum PetAnimId : uint8_t {
%s  PET_ANIM_COUNT
};

struct PetAnimDesc {
  uint16_t firstFrame; // index into the pet's frame array
  uint8_t frameCount;  // 0 = this pet has no such animation
  uint16_t frameMs;    // base time per frame
};

struct PetDef {
  const char *id;
  const uint16_t *palette; // 16 RGB565 entries, [0] unused (transparent)
  const uint8_t *pixels;
  PetAnimDesc anims[PET_ANIM_COUNT];
};
"""


def emit_types():
    body = "".join(f"  PET_ANIM_{a.upper()},\n" for a in ANIMS)
    return TYPES_H % body


def c_bytes(data, per_line=16):
    lines = []
    for i in range(0, len(data), per_line):
        lines.append("  " + ", ".join(f"0x{b:02x}" for b in data[i:i + per_line]) + ",")
    return "\n".join(lines)


def emit_pet(pet, pal, data, table):
    up = pet.id.upper()
    pal565 = [0] + [rgb565(c) for c in pal]
    pal565 += [0] * (16 - len(pal565))
    anim_rows = []
    for a in ANIMS:
        f, n, ms = table.get(a, (0, 0, 0))
        anim_rows.append(f"    {{{f}, {n}, {ms}}}, // {a}")
    return (
        f"// GENERATED by tools/sprites_to_header.py from assets/pets/{pet.id}/ -- do not edit.\n"
        f"// {len(pal)} colours, {len(data) // 384} frames, {len(data)} bytes of pixels.\n"
        f"#pragma once\n\n"
        f"#include \"pet_types.h\"\n\n"
        f"static const uint16_t PET_{up}_PALETTE[16] = {{\n  "
        + ", ".join(f"0x{c:04x}" for c in pal565) + "\n};\n\n"
        f"static const uint8_t PET_{up}_PIXELS[] = {{\n{c_bytes(data)}\n}};\n\n"
        f"static const PetDef PET_DEF_{up} = {{\n"
        f"  \"{pet.id}\", PET_{up}_PALETTE, PET_{up}_PIXELS,\n"
        f"  {{\n" + "\n".join(anim_rows) + "\n  }\n};\n"
    )


def emit_registry(ids):
    inc = "".join(f"#include \"pet_{i}.h\"\n" for i in ids)
    ents = "".join(f"  &PET_DEF_{i.upper()},\n" for i in ids)
    return (
        "// GENERATED by tools/sprites_to_header.py -- do not edit.\n"
        "//\n"
        "// Pet registry: main.cpp includes only this file. Add a pet by adding\n"
        "// assets/pets/<id>/ and rerunning the generator.\n"
        "#pragma once\n\n"
        "#include <string.h>\n"
        f"{inc}\n"
        f"#define PET_DEFAULT_ID \"{DEFAULT_PET}\"\n\n"
        f"static const PetDef *const PET_REGISTRY[] = {{\n{ents}}};\n"
        f"constexpr int PET_REGISTRY_LEN = {len(ids)};\n\n"
        "// nullptr when `id` names no known pet.\n"
        "static const PetDef *petFind(const char *id) {\n"
        "  for (int i = 0; i < PET_REGISTRY_LEN; i++)\n"
        "    if (!strcmp(PET_REGISTRY[i]->id, id)) return PET_REGISTRY[i];\n"
        "  return nullptr;\n"
        "}\n"
    )


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------

def render_previews(pets, outdir):
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        print("preview skipped: Pillow not installed", file=sys.stderr)
        return
    os.makedirs(outdir, exist_ok=True)
    scale = 6
    for pet in pets:
        pal = build_palette(pet)

        def frame_image(fr):
            im = Image.new("RGB", (SPRITE_W * scale, SPRITE_H * scale), (0, 0, 0))
            d = ImageDraw.Draw(im)
            for y, row in enumerate(fr):
                for x, c in enumerate(row):
                    if c is not None:
                        d.rectangle([x * scale, y * scale, x * scale + scale - 1, y * scale + scale - 1],
                                    fill=tuple(c))
            return im

        anims = [a for a in ANIMS if a in pet.frames]
        pad = 8
        cw, ch = SPRITE_W * scale + pad, SPRITE_H * scale + pad
        sheet = Image.new("RGB", (pad + MAX_FRAMES * cw, pad + len(anims) * ch), (24, 24, 28))
        dr = ImageDraw.Draw(sheet)
        for r, a in enumerate(anims):
            ims = [frame_image(f) for f in pet.frames[a]]
            for c, im in enumerate(ims):
                sheet.paste(im, (pad + c * cw, pad + r * ch))
            dr.text((pad + 2, pad + r * ch + 2), a, fill=(120, 140, 140))
            ims[0].save(os.path.join(outdir, f"{pet.id}_{a}.gif"), save_all=True, append_images=ims[1:],
                        duration=int(round(1000.0 / pet.fps[a])), loop=0)
        sheet.save(os.path.join(outdir, f"{pet.id}_sheet.png"))
        print(f"preview: {os.path.join(outdir, pet.id + '_sheet.png')} ({len(anims)} animations, {len(pal)} colours)")


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--assets", default=os.path.join(ROOT, "assets", "pets"))
    ap.add_argument("--out", default=os.path.join(ROOT, "include", "pets"))
    ap.add_argument("--preview", metavar="DIR", help="also render a contact sheet + GIFs here (needs Pillow)")
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 if the headers on disk are stale")
    args = ap.parse_args()

    try:
        dirs = sorted(d for d in os.listdir(args.assets) if os.path.isdir(os.path.join(args.assets, d)))
        pets = [load_pet(os.path.join(args.assets, d)) for d in dirs]
        if not pets:
            raise SpriteError(f"no pet folders under {args.assets}")
        if DEFAULT_PET not in [p.id for p in pets]:
            raise SpriteError(f"the default pet '{DEFAULT_PET}' is missing")
        outputs = {"pet_types.h": emit_types()}
        for pet in pets:
            pal = build_palette(pet)
            data, table = pack_pixels(pet, pal)
            outputs[f"pet_{pet.id}.h"] = emit_pet(pet, pal, data, table)
        outputs["pets.h"] = emit_registry([p.id for p in pets])
    except SpriteError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    stale = []
    for name, text in outputs.items():
        path = os.path.join(args.out, name)
        old = None
        if os.path.exists(path):
            with open(path, "r", newline="") as f:
                old = f.read()
        if old != text:
            stale.append(name)
            if not args.check:
                os.makedirs(args.out, exist_ok=True)
                with open(path, "w", newline="\n") as f:
                    f.write(text)
    if args.check:
        if stale:
            print("stale: " + ", ".join(stale), file=sys.stderr)
            return 1
        print("headers up to date")
    else:
        print(f"wrote {len(stale)} of {len(outputs)} headers to {args.out}")
    if args.preview:
        render_previews(pets, args.preview)
    return 0


if __name__ == "__main__":
    sys.exit(main())
