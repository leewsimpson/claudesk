# 3d-model

A 3D-printable enclosure for the Waveshare ESP32-S3-Touch-AMOLED-1.75: a
fine-knit lattice sphere (`exports/shell.stl` / `shell.3mf`) with a rear
snap-fit cap (`exports/cap.stl`). The model is rebuilt from
`scripts/enclosure.py`; see [`CLAUDE.md`](CLAUDE.md) for the board geometry,
design brief and assembly details.

<p align="center"><img src="../docs/cad.png" width="480" alt="The enclosure in Fusion 360: a fine diamond-knit lattice sphere with a solid rim around the display opening and a flat base tilted back"></p>

## How it was made

I didn't model any of this by hand. Every change was a conversation with
Claude Code, which drove Fusion 360 directly through an MCP server, writing
and running the Python that builds the model.

I started by giving it Waveshare's official 3D files for the board and a
short brief: as small as possible, room for a speaker, and the USB cable
hidden.

From there the loop was print, look, prompt. "How does the board stay in
place?" got posts that hold it against the front. "How would I open it
again?" got a pry slot and softer clips.

A photo of Nic Splattstoesser's 3D-printed
[HomePod replacement mesh](https://github.com/UnbendableStraw/homepod-mesh),
plus the generator scripts Nic shared, became a second version with a fine
knit lattice that wraps right up to the screen, tilted back 30° to face me.

When the right-angle USB-C cable arrived, both ends turned out to be fixed
and too short to thread through anything. I measured it, and Claude
reworked the back cap so the socket slides in from the side. One more round
tightened a cap that printed loose.

Before every export, Claude ran its own checks in Fusion for parts colliding
or fits that were too tight, then handed me files ready to print.

## Credit

The lattice is based on [homepod-mesh](https://github.com/UnbendableStraw/homepod-mesh)
by Nic Splattstoesser / Nic's Fix ([nicsfix.com](https://nicsfix.com)). The
fine knit's pitch, rib width and angle come from Nic's generator.

## License

The models in `exports/` and `cad/` are licensed
[CC BY-NC-SA 4.0](LICENSE-MODELS): free to print, share and remix for
noncommercial use, with credit to Lee Simpson and to Nic Splattstoesser for the
lattice, and remixes under the same terms. The code in `scripts/` is MIT, like
the rest of the repo, with one exception.

[`scripts/strip_gapfill.py`](scripts/strip_gapfill.py) is Nic's script,
copied unchanged. It is **not** covered by this repo's MIT licence. It stays
under the [PolyForm Noncommercial License 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0).
Required Notice: Copyright 2026 Nic Splattstoesser.
