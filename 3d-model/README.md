# 3d-model

A 3D-printable enclosure for the Waveshare ESP32-S3-Touch-AMOLED-1.75: a
fine-knit lattice sphere (`exports/shell.stl` / `shell.3mf`) with a rear
snap-fit cap (`exports/cap.stl`). The model is rebuilt from
`scripts/enclosure.py`; see [`CLAUDE.md`](CLAUDE.md) for the board geometry,
design brief and assembly details.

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

A photo of a Siri-style speaker I found online, plus the files its designer
had shared, became a second version with a fine knit lattice that wraps
right up to the screen, tilted back 30° to face me.

When the right-angle USB-C cable arrived, both ends turned out to be fixed
and too short to thread through anything. I measured it, and Claude
reworked the back cap so the socket slides in from the side. One more round
tightened a cap that printed loose.

Before every export, Claude ran its own checks in Fusion for parts colliding
or fits that were too tight, then handed me files ready to print.
