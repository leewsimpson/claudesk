#!/usr/bin/env python3
"""Assemble frame-*.png captures from a headless sim run into an animated GIF.

    python sim/tools/frames_to_gif.py sim/out -o sim/out/run.gif --fps 30 --scale 1

Frames are sorted by name, so the sim's zero-padded frame-%05d.png naming
gives the right order. Requires Pillow (already installed).
"""
import argparse
import glob
import os
import sys

try:
    from PIL import Image
except ImportError:
    sys.exit("Pillow is required: python -m pip install pillow")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("indir", help="directory of frame-*.png files")
    ap.add_argument("-o", "--out", default=None, help="output .gif (default <indir>/run.gif)")
    ap.add_argument("--fps", type=float, default=30.0)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--pattern", default="frame-*.png")
    ap.add_argument("--max-frames", type=int, default=0, help="0 = all")
    args = ap.parse_args()

    paths = sorted(glob.glob(os.path.join(args.indir, args.pattern)))
    if not paths:
        sys.exit(f"no files matching {args.pattern} in {args.indir}")
    if args.max_frames:
        paths = paths[: args.max_frames]

    frames = []
    for p in paths:
        im = Image.open(p).convert("RGB")
        if args.scale != 1.0:
            w, h = im.size
            im = im.resize((int(w * args.scale), int(h * args.scale)), Image.NEAREST)
        # GIF is 256-colour; dither off keeps the flat game art clean.
        frames.append(im.convert("P", palette=Image.ADAPTIVE, colors=256, dither=Image.NONE))

    out = args.out or os.path.join(args.indir, "run.gif")
    frames[0].save(
        out,
        save_all=True,
        append_images=frames[1:],
        duration=max(20, int(round(1000.0 / args.fps))),
        loop=0,
        optimize=True,
        disposal=2,
    )
    print(f"{len(frames)} frames -> {out} ({os.path.getsize(out) / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
