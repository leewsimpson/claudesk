# Requirements

What the Claude Code usage display must do, and why. This is a functional
spec, not an implementation guide — for wire-format details see
`../PROTOCOL.md`, for exact pixel positions see `display-layout.md`.

## System shape

The board (ESP32-S3, 466×466 round AMOLED) cannot reach
`api.anthropic.com` and cannot read `~/.claude/**` — it has no network
credentials and no filesystem access to the host. A **bridge** process on
the PC does both jobs and streams a compact snapshot down USB serial; the
board only parses newline-delimited JSON and draws. This split is a
requirement, not an implementation choice: no credentials may ever live on
the device, and all date/timezone handling must happen on the bridge, since
the firmware has none.

- **Data sources.** The bridge tails every live session transcript under
  `~/.claude/projects/` for per-turn state (model, project, tool activity,
  context usage) and polls `GET https://api.anthropic.com/api/oauth/usage`
  for the 5-hour and weekly allocation numbers. Transcript data is
  sub-second fresh. The usage endpoint **must be polled sparingly** — every
  few minutes, with backoff on failure — because it 429s aggressively; a
  correct `User-Agent: claude-code/<version>` header is required just to
  avoid being rate-limited outright.
- **Freshness contract.** The board must show the truth about its own link,
  not just relay whatever the bridge last said: if no well-formed line of
  any kind arrives for 10 seconds, the board goes `offline` on its own,
  regardless of the last state it was told. A display that keeps showing a
  stale number because the bridge died silently is worse than one that
  admits it lost the link.
- **Snapshot, not delta.** The bridge sends a complete state snapshot every
  tick (~250ms). The board keeps no history it can't rebuild from the most
  recent line, and a missing key means "unchanged."

## The three rings

Outer to inner: **weekly allocation**, **5-hour window**, **context
window**. Each fills clockwise from 12 o'clock; fill angle is always the
raw percentage.

Fill *colour* is a tier (green/amber/red) computed on the bridge and sent
as a number, not derived on the board:

- **Weekly and 5-hour rings colour by pace, not magnitude** — whether usage
  is ahead of or behind the burn rate that would exhaust the window exactly
  at its reset time. 90% used with an hour left in a 7-day window is green
  (paced correctly); 20% used ten minutes into a 5-hour window is red (will
  run dry long before reset). This needs the reset timestamp, the window
  length, and the current time in the user's timezone — none of which the
  board has, which is why the tier is computed on the bridge and sent as a
  plain 0/1/2. Guards: below 5% actual usage always reads green (a low pace
  ratio at near-zero usage is meaningless), and at 99%+ actual usage always
  reads red regardless of pace (the window is effectively gone).
- **The context ring colours by fixed thresholds** — under 50% green, 50-74%
  amber, 75%+ red — because context has no reset clock to pace against; it
  only clears on compaction. Sent for consistency with the other two rings,
  even though the board could in principle compute it itself.
- If the bridge omits a tier (an older bridge), the board falls back to its
  own percentage thresholds so the display still shows something sensible
  rather than nothing.
- The track underneath each ring is always drawn, dimmed, so an empty ring
  still reads as a ring.
- **Offline holds the rings at their last genuinely live reading**, fill and
  tier both, ghosted to grayscale. A snapshot that arrives while the bridge
  itself is up but reports no session found must not zero out or silently
  overwrite what a real session last showed.

## Session states

Every live session is in exactly one of five states, in descending
urgency: **question > waiting > active > idle > offline.**

| state | means |
|---|---|
| `question` | the turn ended on a question to the user (`AskUserQuestion`/`ExitPlanMode`) — blocked on one specific answer |
| `waiting` | the turn ended and nothing new has happened, within the last 10 seconds |
| `active` | a tool call or streamed token in the last ~5 seconds, a turn still open, or subagents still running underneath it |
| `idle` | 5+ minutes of silence, or a `waiting` that has expired |
| `offline` | no live session found — or, on the board itself, no serial line in 10 seconds regardless of what the bridge last said |

Two rules exist because "the turn ended" turns out to be a weak signal for
"it's your move":

- **`waiting` expires.** It holds for exactly 10 seconds, then degrades to
  `idle`. Without an expiry, a chat you answered hours ago would keep
  outranking every session doing real work, and the display would just sit
  on "YOUR TURN" forever. `question` is exempt — it names something
  specific to answer and keeps naming it until answered, however long that
  takes.
- **Subagents keep their parent `active`.** A turn that ends while
  background subagents are still working hasn't really ended — the agent is
  blocked on them, not on the user — so the session must never show
  `waiting` or `idle` while its subagents run. `question` is not overridden
  this way: being asked something specific outranks any amount of
  background work.

**`question` must outrank `waiting` everywhere the two are compared** — in
which session gets shown when several are live, and in how loudly the
board renders it. Both states mean "Claude is blocked on you," but a
question names something concrete, so it must never hide behind a session
that merely finished its turn.

## Choosing which session to show

Multiple Claude Code sessions can be live at once, and the system shows
exactly one at a time on the readout (though every live session is
represented in the roster of circles — see below). Three selection modes
exist:

- **Priority** (default) — shows whichever session most needs attention:
  `question` beats `waiting` beats `active` beats `idle`, ties broken by
  most-recently-touched. This is the default because a question or a
  finished turn is exactly the thing this display exists to surface from
  across a room; neither should ever be buried behind another session's
  ongoing work.
- **Rotate** — cycles through every live project on a timer. If the
  currently-shown project drops out of the candidate pool entirely, it
  switches away immediately rather than waiting for the next scheduled
  tick.
- **Pinned** — always shows one named project. If that project currently
  has no live session, the display reads `offline` rather than silently
  substituting something else — a pin that doesn't resolve should read as
  "not found," not as a different session in disguise.

**Selection is per project, not per transcript.** Reopening a chat leaves
several transcript files on disk for the same project; those collapse to
one candidate (whichever of that project's sessions is currently most
relevant), so the same project never shows up as multiple, confusing
choices.

**A session untouched for a while drops out of consideration entirely**,
so a bridge left running for days doesn't keep offering up sessions that
finished hours or days ago as live candidates.

**Subagent transcripts are never selectable** in any mode — a session's
model, context, and activity shown on the board must always be the actual
top-level chat the user is having, never a background subagent's, even
though a subagent's transcript file is very often the most recently
modified file on disk.

**The 5-hour and weekly rings are account-wide.** Switching which session
is displayed must never change those two numbers or trigger an extra poll
of the usage endpoint — they belong to the account, not the session.

## Project identity

The project name shown on screen must be **stable for the life of a
session** — the same session must not appear to change projects mid-turn
just because a tool call `cd`'d into a subdirectory. It is derived from the
session's own working directory the first time it's recorded, not the most
recent one.

## Center readout

Below the rings, the readout shows, top to bottom: a model badge, a hero
line (the project name), and the desk pet, which fills the rest of the disc
(desk-pet.md). The event feed is one tap away.
Exact positions and fonts are `display-layout.md`'s job; this section
covers what each element must communicate.

### Model badge

Shows the active model, coloured by model family (a distinct accent per
model — currently violet/cyan/pink/coral for Opus/Sonnet/Haiku/Fable, slate
for anything unrecognised) so the model in use is identifiable at a
glance without reading text. Ring colour semantics (green/amber/red) are
reserved for ring state and must not be reused for model accents.

### Session circles (roster) — retired from the display

The pet took this row's space; the bridge still computes and sends the
roster (`ag`/`agn`/`agi`), so the rules below still govern that data and
apply again if the row is brought back (e.g. onto the feed page).


One circle per **live chat** (project), not per subagent and not per
transcript file — the question this row answers is "how many chats do I
have going, and what is each one doing." Two busy chats must show as two
green circles whether or not either is the one currently on screen. Each
circle is coloured by that chat's state (busy/asking/waiting/idle); the
circle for the chat the readout is currently describing carries a visible
highlight, so it's always clear which chat the hero/status text belongs
to — and that highlight must never land on the wrong circle: if the
described chat isn't one of the circles actually drawn (e.g. it fell past
the display's circle cap), nothing is highlighted rather than guessing.

The row is capped at a small fixed number of circles (currently 6); any
live chats beyond that show as a single `+N` count rather than being
silently dropped from the total.

**Subagents never get their own circle.** A subagent's activity folds into
its parent chat's state (a busy subagent keeps the parent looking busy —
see "Session states" above) and is instead surfaced by name in the event
feed.

Circles are ordered by urgency first (question, then busy, then waiting,
then idle) and by how long they've been in that group second, so a chat
that's actively working never gets pushed into the overflow count by an
older chat that's gone quiet, and circles don't visibly reshuffle position
every time some other chat's state changes.

### Hero / status / faces

The hero line shows the project name in every live state, and the pet's
mood carries what the session is doing; there is no separate status line.

- **`active`/`idle`** — project name in white; the pet works, dozes or
  sleeps.
- **`waiting`** — the project name turns amber and pulses, the pet looks up
  expectantly. This face is deliberately short-lived (10 seconds, per the
  state's own expiry) and must be readable at a glance, not something that
  rewards close reading.
- **`question`** — the project name turns red with a pulse that is visibly
  faster than `waiting`'s, and the pet shows a "!". This face must read as strictly louder
  than `waiting` — different colour and a faster pulse — since both mean
  "blocked on you" but a question is more specific and doesn't expire.
- **`offline`** — "NO SIGNAL" plus how long it's been since the last
  genuinely live snapshot (not just the last line of any kind, since the
  bridge can still be sending non-live lines while reporting no session
  found), with the pet shown away. The model badge and event feed are hidden
  in this face — there is nothing live to show alongside a dead link.

Any text that doesn't fit its space (an unusually long project name, a
long event line) must shrink to fit rather than get clipped or truncated
mid-character, and if even the smallest usable size doesn't fit, it
ellipsizes rather than overflowing the display.

### Event feed

A small scrolling log of what's actually happening — prompts, tool calls,
subagent spawns and completions, questions, errors, replies, model
changes, compactions — so the display is something to watch, not just a
number to check. Shows the last several events, newest at the bottom, each
colour-coded by kind, with an animated scroll when a new one arrives.
Events fire only when something actually happens, never on a timer.

Requirements on the feed's content:

- **No history replay.** Adopting a session (board plugged in, or the
  bridge switching to a different session) must never dump that session's
  backlog into the feed — only genuinely new events from that point on.
- Events come only from the currently-selected session and its subagents;
  switching sessions does not replay the new session's history either.
- **An event kind the board doesn't recognise must still show**, in a
  neutral colour, rather than being silently dropped — so a newer bridge
  adding an event kind degrades gracefully on older firmware.
- A subagent's own turn ending is reported distinctly from the main
  session's ("finished" vs. a spoken reply) — a subagent's closing remark
  is addressed to the orchestrating agent, not to the person watching the
  display, so what matters there is simply that it's done.

## Touch-and-hold: reset times

Holding a touch anywhere on the panel for more than 250 ms (a shorter press is a tap, which toggles the event-feed page — see desk-pet.md; the overlay never appears during the first 250 ms)
swaps the center readout for the two allocation reset times: when the
weekly window resets and when the 5-hour window resets. This works from
any state, including `offline`. The pet is
hidden while held (there's nothing to show alongside a value the user
specifically asked to see large); the model badge stays visible. Releasing
returns to the normal face immediately.

Each reset time is shown in the largest text that fits its own row,
independently of the other — a short value like `3:45PM` routinely renders
larger than a longer one like `THU 8:00PM`, and the two are not forced to
match sizes. This is the reason for holding the screen in the first place:
the values must be legible at a glance, not just present.

## Audible alerts

The board beeps through its onboard speaker on two events, so a state
change that matters doesn't require watching the screen. The sound must
come from the board itself, not the PC: the PC's audio may be muted or
its user away from it, and the display exists to be noticed across a room
— a beep that depends on the machine it mirrors would defeat that. (The
board's own ES8311 codec and speaker carry the audio; no PC audio path is
involved.)

- **A single beep** when the displayed session's state transitions into
  `waiting` — its turn just finished.
- **A distinct two-note rising beep** when it transitions into `question` —
  audibly different from the finish beep, so the two are distinguishable
  without looking, matching `question`'s generally louder treatment
  elsewhere on the display.

A beep fires only on an actual state transition (not merely because a
state was re-reported unchanged), and is suppressed when the state change
is really a **session switch** rather than the same session changing state
— detected by the project name changing alongside the state — since
"a different chat is now on screen and it happens to be waiting" is not
the same event as "your chat just finished." It is also suppressed on
boot and on recovery from `offline`, so reconnecting a bridge or powering
on the board doesn't immediately beep about whatever state the first
snapshot happens to report.

## Simulator

A desktop build of the firmware exists as a test surface: it compiles the
same `src/main.cpp` against a host-side Arduino shim instead of the real
ESP32 toolchain, and renders with the same underlying graphics library, so
on-screen output is pixel-accurate to the real board. Its purposes:

- **Iterating on rendering and layout without a flash cycle.**
- **Deterministic regression testing.** Given a fixed input script and a
  virtual clock, a run reproduces bit-identical output every time — this is
  what makes automated visual regression checks possible at all.
- **Driving the display end-to-end without hardware**, by pointing it at
  the bridge's live output file instead of a real serial port — useful for
  developing and demoing the bridge independent of board availability.

It does **not** validate device-only concerns: real QSPI flush timing, true
on-device frame rate, PSRAM allocation, or the touch controller's real
quirks. Those require the actual board.

## Tray supervisor

A Windows tray front-end can supervise the bridge process and expose its
live health as a system-tray icon — distinguishing at a glance between
each session state, a paused/manually-stopped emitter, and a genuine error
(worker crash, dropped serial port, or no update produced in a while). This
exists because a usage display that silently stops updating is worse than
one that's honestly offline: the board only notices a dead link after 10
seconds of silence, and a bridge that's stuck rather than fully dead
(e.g. hung on a poll) might not even trip that. The tray also exposes
switching the session-selection mode and pinning a project without
restarting the bridge, and can optionally launch at Windows startup.

## Not yet implemented

The following ideas exist in project notes but are not part of the current
system, and are listed here only so they aren't mistaken for a shipped
requirement:

- A dedicated "recent" session-selection mode (whichever session was
  touched most recently) — existed early on, removed once priority mode
  covered the same need with better defaults.
