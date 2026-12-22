# claude_usage_bridge.py

Host-side bridge for the Claude Code hardware usage display. Gathers usage
state on this PC and emits it as newline-delimited JSON snapshots matching
`../usage-display/PROTOCOL.md` — one line per tick (~250ms default), a full snapshot every
time, never a delta.

Standard library only, except `pyserial`, which is imported lazily and only
required if you pass `--port` (writing to a real serial port with `--out` or
debugging with `--stdout` needs no extra install).

## Install

```sh
pip install -r requirements.txt   # only needed for --port
```

## Modes

Pick a data source (`--fake` or the real thing, on by default) and one or
more outputs (`--out`, `--port`, `--stdout` — any combination, at least one
required unless you're only using `--script`).

### Fake data (no real files or network touched)

```sh
python claude_usage_bridge.py --fake --stdout
```

Cycles through `active` → `waiting` → `question` → `idle` → `offline` →
`active` on a 60s loop, with `ctx` sawtoothing up and dropping (simulating a
compaction) on its own 22s period, `tok/s` fluctuating while active, and the
tool name rotating through a realistic set. A synthetic session roster
(`ag`/`agn`/`agi`) oscillates 1→5→1 circles on its own 50s period, with the
`agi` highlight walking along the row every 4s and a deliberate spike to
`agn:15` (past the 12-char `ag` cap, to exercise the firmware's `+N`
overflow marker) partway through. A rotating cast of fake events — one per
`FakeGenerator.EVENT_PERIOD` (2.5s) — cycles through every event kind in
`PROTOCOL.md`'s table in turn. All of it deterministic given `--seed`
(default 42) and tick timing.

### Real data

```sh
python claude_usage_bridge.py --out feed.jsonl
```

Tails every live top-level session transcript under `~/.claude/projects/`
(never a subagent's — see "Session selection" below) and polls
`GET https://api.anthropic.com/api/oauth/usage` every 5 minutes
(`--usage-interval` to change; floor of 60s enforced regardless). Add
`--no-usage` to skip the network call entirely (h5/wk report `-1`) — useful
offline or while iterating on transcript parsing without spending polls.

### Drive the desktop simulator

```sh
python bridge/claude_usage_bridge.py --fake --out sim/out/usage/bridge-feed.txt
sim/build/usage-display-sim.exe --serial-tail sim/out/usage/bridge-feed.txt
```

(Or use `--out` with real data instead of `--fake` for an end-to-end test
against your actual session.) `usage-display/run-local.sh` / `run-local.ps1`
wrap exactly this pairing.

### Drive the real board

```sh
python claude_usage_bridge.py --port COM5
```

Reconnects with exponential backoff (1s → 30s cap) if the port drops.

### Record a deterministic regression script

```sh
python claude_usage_bridge.py --fake --script scripts/demo-tour.txt --duration 60
```

Writes the sim's `--serial-in` timestamped format (`<ms> <json>` per line)
instead of raw JSONL. `scripts/demo-tour.txt` in this directory is exactly
this command's output — 60s, all five states (including `question`), ctx
ranging ~11-95%, a session roster growing to 5 circles with a walking `agi`
highlight and spiking to a 12-char-cap overflow (`agn:15`), and all twelve
event kinds. Replay it deterministically
with:

```sh
sim/build/usage-display-sim.exe --serial-in bridge/scripts/demo-tour.txt
```

`--script` can be combined with any of `--out`/`--port`/`--stdout`, or used
alone.

## Session selection

You often have several Claude Code sessions running at once. The bridge
tails all of them (`MultiSessionTracker` in `claude_usage_bridge.py`) and
picks exactly one to display, per `--session-mode`:

- **`priority`** (default) — whichever session most needs attention:
  `question` beats `waiting` beats `active` beats `idle`. Ties within the
  same state go to whichever was touched most recently. This is the default
  because `waiting`/`question` are the faces this display is specifically
  designed to be noticed from across the room — neither should ever be
  hidden behind another session's turn. `question` outranks `waiting` too:
  both mean "Claude is blocked on you", but a question names something
  specific to answer (see PROTOCOL.md's "State semantics").

  A `waiting` session wins **for 10 seconds** (`WAITING_HOLD_SECONDS`),
  then degrades to `idle` and stops competing. Without the expiry, a chat
  you finished with in the morning outranked every session doing real work
  for the rest of the day, and the display just sat on YOUR TURN. A
  `question` is deliberately exempt: it stays top-ranked until answered
  (or until the 5-minute idle floor, which is checked first and wins
  outright).
- **`rotate`** — cycles through every live **project** on a timer
  (`--rotate-interval`, default 3s) — see "Per-project collapsing" below for
  why it's projects, not raw sessions. If the currently-shown project drops
  out of the candidate pool entirely (its last session ages out or its file
  disappears), it switches away immediately rather than waiting for the
  next scheduled tick; losing just one of several sessions belonging to the
  currently-shown project does not force an early switch.
- **`pinned`** — always shows one specific project, matched by name
  (`--pin <project>`, case-insensitive; matches what `pj` would show, with a
  fallback match against the raw sanitized project-directory name for the
  rare case a session has no `cwd` yet). If the pinned project currently has
  no live session, the bridge reports `offline` rather than silently
  falling back to a different one — a pin that doesn't resolve to the
  project you asked for should read as "not found", not as something else
  in disguise. `--session-mode pinned` without `--pin` is a CLI-level
  error.

(A fourth mode, `recent` — whichever session was touched most recently,
minus subagent transcripts — existed early on but was removed once
`priority` covered the same "just show me the live one" need with better
defaults; `VALID_SESSION_MODES` is now `(priority, rotate, pinned)`. A
persisted `tray_session_config.json` from before the removal is handled
gracefully: `BridgeSupervisor` validates the loaded mode against the
*current* `VALID_SESSION_MODES` and falls back to the default rather than
handing an unknown mode to the tracker — see
`test_session_precedence.py::test_persisted_config_naming_removed_recent_mode_falls_back_to_default`.)

**The 5-hour and weekly rings are account-wide** — one `UsagePoller`, not
per-session — so switching which session is displayed never changes
`h5`/`wk`/`h5r`/`wkr`, and never triggers an extra poll.

### Per-project collapsing

**`--pin` matches a project name, so several sessions of the same project
are the same action, not distinct choices.** This is the fix for a real bug
report: the tray's Pin submenu showed 13 entries for what should have been
3 projects — `localllm` ten times, `localllm2` once, `waveshare` twice —
and clicking any of the ten identical `localllm` rows did exactly the same
thing. `MultiSessionTracker` now groups
candidates by `pj` (`_group_by_project`) and collapses each group to one
representative (`_project_representative`) before any selection mode or
`list_sessions()` (what the tray's Pin submenu reads) ever sees them —
**the same representative rule everywhere**: whichever session in the group
is currently most relevant, by the identical waiting > active > idle +
most-recent-tiebreak ranking `priority` mode already used. Concretely:
- `list_sessions()` / the Pin submenu: one row per project.
- `rotate`: cycles projects, one stop per project, not one stop per session
  — this is also what stops it from looking exactly like the flip bug (see
  "Subagent transcripts" above) when a project happens to have several
  sessions open.
- `pinned`: if several sessions match the pinned project, shows whichever
  one is currently most relevant, not an arbitrary match.
- `priority`: unaffected in practice — it already picks the single best
  session across everything, and the overall best is by construction also
  its own project's representative, so grouping first changes nothing about
  which session wins (kept ungrouped in the code for that reason, rather
  than adding a layer of indirection that wouldn't change the answer).

**Sessions untouched for longer than `--session-max-age` (default 1h) drop
out of the candidate pool entirely.** This was 6h; real data on this
machine showed that generous a window pulling in 9 same-project sessions
last touched 3+ hours ago (finished work, not concurrent use) into the
candidate pool, which `rotate` mode then dutifully cycled through — looking
exactly like the flip bug this tracker exists to prevent, just for a
different underlying reason. A session silent for an hour is now treated
as gone, not idle-but-still-live. (Even at 1h, a genuinely active
local-model workflow can still show 2-3 concurrent sessions for one
project — that's real concurrent use, not staleness, and per-project
collapsing above is what keeps that from becoming menu clutter or
rotate churn.)

**Subagent transcripts are never candidates**, in any mode. This is the fix
for a bug seen live on hardware: with a team of subagents running, a
subagent's own transcript file (`<session>/subagents/<agent>.jsonl`) is
frequently the most-recently-modified `*.jsonl` in the whole tree, so the
old single-session "whichever file is newest" tracker would silently start
showing a subagent's model/context instead of the user's actual session —
every number displayed was real, just not about the session the user
thought they were looking at. `is_subagent_transcript()` filters on any
`subagents` path component (not a fixed depth), applied before *any*
selection mode sees the candidate list — so no mode (the now-removed
`recent` included, back when it existed) can ever chase a subagent's mtime
into showing its data instead of the main session's.

Sessions untouched for longer than `--session-max-age` (default 6h) drop out
of the candidate pool entirely, so a bridge left running for days doesn't
accumulate every session that ever existed.

```sh
python claude_usage_bridge.py --out feed.jsonl --session-mode rotate --rotate-interval 5
python claude_usage_bridge.py --out feed.jsonl --session-mode pinned --pin waveshare
```

## Project identity (`pj`)

`pj` is meant to answer "which of my projects is this?" at a glance — it's
the label under the hero number, and it's how the user tells two
simultaneously-visible sessions apart, which the whole point of "Session
selection" above depends on. It must be **stable for the life of the
session**, not a live reading of wherever the agent happens to be right now.

It's derived from the transcript's own `cwd` field, same as before, but now
from the **first** `cwd` any entry in the session ever recorded, locked in
permanently the moment it's seen — not the most recent one. This is the fix
for a real bug found on hardware: a tool call `cd`s into a subdirectory
(`.../waveshare/claude-usage-display/bridge`, say), and `pj` used to follow
it there and stay there, so the same session read `pj:"waveshare"` an hour
ago and `pj:"bridge"` now. `SessionState._find_first_cwd()` reads forward
from the true start of the file specifically for this (not the bounded
tail-replay window `_rebuild_state()` uses for the rest of derived state,
which could miss a long session's actual first entry), and
`_consume_entry()`'s cwd handling is now `if cwd and not self.project` —
set once, never touched again, live entries included.

**Fallback, for the practically-nonexistent case a session never records a
`cwd` in any entry at all:** `decode_project_dir_name()` best-effort-decodes
the `~/.claude/projects/<dir>` name the transcript lives in itself (e.g.
`C--Github--experiment-waveshare` → `waveshare`). This is deliberately a
fallback, not the primary source, because the encoding — every `:`, `\`,
`/`, `_` becomes a literal `-`, everything else (including a real hyphen
already in a folder name, e.g. `addictive-game-test`) passes through
unchanged — is genuinely ambiguous to invert in the general case: a `-` in
the encoded name could be a real path separator or a literal hyphen in the
project's own name, and both look identical. The exact, unambiguous `cwd`
field is already right there in every real transcript, so there's no reason
to guess when an exact answer is available. The decoder strips a leading
drive letter and then a small set of intermediate folder names known not to
contain hyphens themselves (`Github`, optionally then `_experiment`) — it
got all 29 real project directories on the development machine exactly
right (see "What was verified" below), but that's specific to how this
machine's owner organizes repos, not a general solution, which is exactly
why it stays a last resort.

## Context window size detection (`ctx`)

`ctx` is `(input + cache_creation + cache_read + output tokens) / limit`,
where `limit` is the hard part: nothing in a real transcript says outright
"this session has a 1M context window." Confirmed by reading real
`~/.claude/projects/` data on this machine (not guessed) before writing any
detection logic — searched every entry type and every key for a dedicated
field (`context_window`, a `beta` header, anything) and found none; and
`claude-opus-5`/`claude-sonnet-5` sessions here routinely exceed 200k tokens
in the raw usage sum (up to ~720k observed) with **no `[1m]` suffix anywhere
in the model id** — the one signal this bridge originally relied on for 1M
detection essentially never appears in practice.

Two bugs came out of that, and the fix has two halves.

**Half 1 — the model table (`MODEL_CONTEXT_WINDOWS`), the primary
signal.** The suffix isn't the mechanism Claude Code itself uses: several
models are *natively* 1M, with no suffix involved. The table here is
transcribed from Claude Code's own model capability records (the
`context: {window, native_1m, …}` blocks inside the `claude.exe` binary,
v2.1.239, re-checked against v2.1.302), which is the same authority the
CLI's own ctx% uses — so it's copied fact, not inference. Natively 1M:
`claude-sonnet-5`, `claude-sonnet-5-5`, `claude-opus-5`, `claude-opus-5-5`,
`claude-haiku-5-5`, `claude-opus-4-7`, `claude-opus-4-8`, `claude-fable-5`,
`claude-fable-5-1`, `claude-mythos-5`. 200k: everything older (`claude-sonnet-4-6` and below,
`claude-opus-4-6` and below, `claude-haiku-4-5`, `claude-3-*`).
`context_limit_for_model()` applies the CLI's own rule — explicit `[1m]`
suffix wins, else the model's own window — after canonicalising the id
(strips a provider prefix like `us.anthropic.` and a trailing `-20251001`
date stamp). An id the table doesn't list falls back to its family by
dropping one trailing version segment (`claude-opus-5-6` → `claude-opus-5`),
so a new point release inherits its family's window instead of silently
dropping to 200k — which is exactly what the 5.5/5.1 releases did before
they were added (a 92k Opus 5.5 session read 46%). Only one segment is
dropped: 4.x windows differ by release, and there's no bare `claude-opus-4`
key to guess from. A `<vendor>/<model>` route (OpenRouter-style) is deliberately
*not* looked up: a third-party route to a natively-1M model doesn't
necessarily carry the 1M window, so it stays on 200k and lets half 2
correct it.

Without this, a 1M session sitting *below* 200k under-reads by ~5x for its
entire life, and nothing ever corrects it — half 2 can only fire above 200k.
That was the second reported bug: a `claude-sonnet-5` session at 92,052
tokens showed 46% while `/context` said 9%.

**Half 2 — self-correction from observed usage**, for when the table is
wrong or the model is unknown: `resolve_context_limit(current_limit,
observed_total)` only ever lands on one of `CONTEXT_LIMIT_TIERS =
(200_000, 1_000_000)` — the known, real context sizes. This is what caught
the *first* reported bug, when the table didn't exist yet: a real 255k-token
session computed `255427 / 200000 = 128%`, clamped to a confidently-wrong
100% solid red. Per session (`SessionState.context_limit_tokens`): starts at
200k, is replaced by the model's real window whenever an assistant entry
names a *new* model — the first one, or a `/model` switch, which can lower
it (a 1M → 200k switch that kept the old limit read 150k tokens as 15%
instead of 75%) and also drops any upgrade observed under the old model —
and the moment an observed total exceeds the current
assumption, it's raised to the smallest known tier that actually fits.
While the model stays the same it **never lowers** — context legitimately drops after a
compaction, but the session's real *limit* doesn't shrink back down just
because usage did, so a later smaller reading (post-compaction) doesn't
undo an earlier upgrade. If a total somehow exceeds even the largest known
tier (1M), the limit clamps there rather than inventing a bigger number —
this is also the guard against one anomalous reading latching some
arbitrary huge limit: whatever happens, the result is always one of the
few sanctioned tiers, never a number derived directly from a single
(possibly corrupted) value. Entries with a zero usage total — notably
`<synthetic>` assistant entries, which Claude Code writes for API errors
and usage-limit notices — are skipped entirely: they used to drop `ctx` to
0% and, from above 25%, fire a false `compact` event. `ctx` itself is separately clamped to 0-100 no
matter what, as a safety net — never the detection mechanism, so a bad
limit can't silently hide behind the clamp.

**One-time stderr warnings**, per session, so a limit correction is visible
without being spammy: one when the assumed limit is raised (an expected,
self-correcting event, still worth knowing about since it means the
original per-model guess was wrong), and a separate, more serious one if a
total exceeds even the largest known tier (that's always a detection bug —
an unknown future tier, or corrupted data — never a real state).

**Override**: `--context-limit TOKENS` forces a specific limit for every
session, live mode only, pre-empting all of the above — for when detection
is ever wrong and the user just wants to say so.

## Ring colour tiers (`wkc`/`h5c`/`ctxc`)

The two allocation rings (weekly, 5-hour) colour by **pace**, not
magnitude: are you ahead of or behind the burn rate that would exhaust the
window exactly at its reset? 90% used with an hour left in the week is
green (paced it right); 20% used ten minutes into the session window is
red (will run dry long before reset). The fill angle still shows raw
utilization; only the colour carries pace. `ctxc` is the exception — fixed
thresholds (<50 ok, 50-74 warn, ≥75 crit), since context has no reset clock
to pace against (it clears on compaction, not on a timer).

```
elapsed_frac = 1 - (time_until_reset / window_length)
expected_pct = elapsed_frac * 100
ratio        = actual_pct / expected_pct
```
`ratio <= 1.0` → 0 (ok), `1.0 < ratio <= 1.25` → 1 (warn), `ratio > 1.25` →
2 (crit). `time_until_reset` comes from the same `resets_at` timestamp
already parsed for `h5r`/`wkr` — no separate window-start tracking.
Window lengths: `FIVE_HOUR_WINDOW_SECONDS` (5h) and
`SEVEN_DAY_WINDOW_SECONDS` (7 days).

**Guards** (`pace_tier()` in `claude_usage_bridge.py`), in order:
- **Unknown `h5`/`wk` (`-1`) or no reset time** → always tier 0 (ok).
  Chosen deliberately: colouring a ring red because the OAuth endpoint was
  unreachable would look like a usage crisis when it's actually a network
  problem — exactly the kind of misleading reading this field exists to
  avoid.
- **Floor**: `actual_pct < 5` → always 0. "300% of pace" at 2% used says
  nothing.
- **Ceiling**: `actual_pct >= 99` → always 2, regardless of pace — the
  window's effectively gone.
- **Clock skew / stale cache**: `time_until_reset` is clamped to
  `[0, window_seconds]` before use, so a negative value (clock skew, or a
  cached reset time from a window that already rolled over — this happens
  to a stale cache the moment a window resets) or one exceeding the window
  length never produces a garbage ratio. The one remaining edge (clamped
  `time_until_reset` lands exactly on `window_seconds`, making
  `expected_pct` exactly 0) is guarded explicitly rather than raising
  `ZeroDivisionError` — since `actual_pct` already cleared the floor guard
  to reach that point, having used ≥5% of a window that's (per the clamped
  clock) just started is itself meaningfully ahead of pace, so it resolves
  to crit rather than crashing.

**Computed on the bridge, never the board** — the firmware has no
timezone/date handling, same rule as `h5r`/`wkr`. `UsagePoller.tiers(now_utc)`
recomputes `h5c`/`wkc` fresh on every tick (not just after a poll succeeds),
since the ratio moves continuously with time even when the cached `h5`/`wk`
percentages don't. `--fake` mode exercises the real `pace_tier()`/
`context_tier()` functions too (fed a synthetic reset time that sweeps a
full window every 40s, decorrelated between the two rings) rather than a
separate ad-hoc tier generator, so the demo output is a genuine exercise of
the production code path.

## Question state (`st:"question"`)

A turn that ends on `AskUserQuestion`/`ExitPlanMode` reads as `question`,
not `waiting` — both mean "Claude is blocked on you", but a question names
something specific to answer, so it must never be hidden behind a session
that's merely at the end of its turn. `SessionState.awaiting_question` is
the flag: set when a turn ends with `stop_reason=="tool_use"` on one of
those two tools (same detection `HUMAN_INPUT_TOOLS` already used for the
pre-`question` "read as waiting, not active" fix), cleared when either a
genuine human reply arrives, the *answer itself* arrives (see below), or
any later turn ends on an ordinary tool call or `end_turn` — so a session
never reads `question` forever after one `AskUserQuestion`. `question`
outranks `waiting` everywhere the two are compared:
`MultiSessionTracker._project_representative`'s `rank` dict
(`{"question": 0, "waiting": 1, "active": 2, "idle": 3}`) is the single
place that ordering lives, so `priority` mode and the per-project
representative used by `rotate`/`pinned`/the Pin menu all pick it up
automatically.

**Answering the question does not look like a human reply.** Typing an
ordinary prompt produces a `"user"` transcript entry with
`origin.kind=="human"` — that's the case above. But *answering*
`AskUserQuestion`/`ExitPlanMode` produces a plain `tool_result` for that
tool_use id, in a `"user"` entry with no `origin` key at all. The original
`question`-state implementation only cleared `awaiting_question` on a
human-origin entry or the next assistant `stop_reason`, so an answered
question stayed stuck reading `question` — right through the
`ACTIVE_RECENCY_SECONDS` grace window — for as long as it took the agent to
emit its next message (worse with a slow first tool call or long
thinking). `SessionState._detect_question_answered` is the fix: it
correlates the `tool_result`'s `tool_use_id` back through
`_tool_name_by_id` to confirm it answers a `HUMAN_INPUT_TOOLS` call, clears
`awaiting_question`, and sets `pending_turn = True` so the session reads
`active` (the agent is now working on the answer) rather than reverting to
`waiting`. If the id isn't in the cache (trimmed, or the tool_use predates
`_rebuild_state`'s tail-replay window), it falls back to treating any
`tool_result` arriving while `awaiting_question` is set as the answer —
safe, because nothing else could still be outstanding while a session is
parked on a human-input tool. See
`test_session_selection.py::QuestionAnsweredViaToolResultTests`.

## Session roster (`ag`/`agn`/`agi`)

One character per **live chat**, built by
`MultiSessionTracker.session_roster()`. The row of circles on the board
answers "how many chats have I got going, and what is each one doing" —
which means a second busy chat has to be a second green circle whether or
not it's the one on screen. It previously showed the selected session plus
its subagents, so it couldn't answer that question at all: with two chats
running you got one green circle.

One circle per **project**, not per transcript, via the same
`_project_representative` stand-in that selection uses — so a circle can
never disagree with the face you'd get by pinning that project.
`roster_char(st)` is the whole mapping (`b`usy/`q`uestion/`w`aiting/`i`dle).
The old subagent-only `d`one char is gone with the subagent pips.

`agi` is the index of the chat the snapshot describes, which the firmware
haloes. It's `-1` when there's nothing to highlight, including the case
where the on-screen chat didn't survive the 12-char cap — an unresolvable
index would silently halo the wrong circle, so `clamp_roster_index()`
validates against the *truncated* `ag`, not the full roster.

Ordering is **urgency-grouped, then first-seen**: `question` → busy →
waiting → idle (`ROSTER_RANK`), stable within a group. Grouping is
load-bearing, not cosmetic — `ag` caps at 12 and the firmware draws 6, so
without it, chats that have gone quiet hold the early slots by seniority
and push the working ones into the `+N` overflow. Stability within a group
is what keeps the circles from swapping places under the halo whenever a
state changes; `_project_order` is the first-seen list that provides it.

### Subagents fold into their parent instead

A session with subagents still working reports `active`, never `waiting` or
`idle` — a turn that ended while background agents run hasn't really ended,
and showing YOUR TURN for it is wrong twice over: the face is a lie, and an
unexpiring `waiting` outranks every genuinely working session in selection.

`SessionState.refresh_subagent_busy()` is the detector, and it's an **mtime
probe**, not a state machine: is any `subagents/agent-*.jsonl` newer than
the parent's own last entry (and within `--agent-max-age`)? That's exact
rather than approximate, because the two are coupled — while a subagent
runs the parent transcript is silent, and the instant it finishes its
result lands in the parent, putting the parent back in front. The max-age
floor bounds the one failure mode (a subagent killed without the parent
noticing) to a window that already exists. It's a probe rather than a full
tail because `poll_all()` now needs this for *every* live session, not just
the selected one, and one glob+stat per session per tick is affordable
where a file handle per subagent per session is not.

### `SubagentRoster` — still there, for events

`SubagentRoster` discovers a session's subagents by the real on-disk
layout, `<project>/<session-uuid>/subagents/agent-<hash>.jsonl` with a
sibling `.meta.json`, and exists purely to surface their **events** now
that they have no circles. Each is tailed via a plain
`SessionState(is_subagent=True, agent_label=...)` -- reusing the exact same
state machine and event detection as the main session, not a parallel
deriver, so the two can never drift apart in how they read a transcript.
One thing a subagent's `SessionState` explicitly skips: the full-file
forward cwd scan (`_find_first_cwd`), since a subagent's `pj` is never used
for anything.

`_load_label()` fills the event stream's `a` field. Real `.meta.json` files
from an unnamed spawn look like `{"agentType": "general-purpose",
"description": "...", "model": "sonnet"}` — with **no `name` key at all**,
despite that being the field the code originally looked for. Falling
straight through to the filename stem gave every agent in a run the same
useless label: the stem is `agent-<hash>`, which `EVENT_AGENT_MAXLEN` clips
to `agent-a2ce` before it reaches the feed. `agentType` is the fallback —
short, and it says what the thing is.

`SubagentRoster.refresh()` is keyed to whichever session is **currently
selected** — switching the displayed session resets the roster outright
(`_reset()`), so a subagent's event data never leaks across a session
switch. A subagent untouched for longer than `--agent-max-age` (default
300s) drops off entirely, evicted at the point it's no longer found in a
fresh directory scan or its mtime falls outside the window -- same shape as
`MultiSessionTracker`'s own `--session-max-age` handling for top-level
sessions.

## Event stream (`"t":"e"`)

Events are detected inline, as `SessionState._consume_entry()` processes
each transcript line -- no separate pass over the file. Every kind in
PROTOCOL.md's table has a dedicated text builder in `claude_usage_bridge.py`
(`tool_event_text`, `agent_event_text`, `ask_event_text`, `skill_event_text`,
`todo_event_text`, `web_event_text`, `reply_event_text`); `classify_tool_use()`
is the dispatch table that picks one for an ordinary `tool_use` block.
`sanitize_event_text()` -- ASCII-only, whitespace collapsed, backticks
stripped, truncated to 40 chars ending `..` -- is applied exactly once, at
the point an event enters `EventQueue`, so none of the per-kind builders
need to worry about the wire format themselves.

**No history replay**: `SessionState._suppress_events` is `True` for the
whole of `open_and_rebuild()`'s tail-replay (`_rebuild_state()`) and `False`
for the rest of the object's life -- adopting a transcript (main session or
subagent) never dumps its backlog at the event feed. `poll()` is what
actually returns newly-detected events (`[(kind, text), ...]`), which is
also how "events come from the selected session only" is enforced without
extra bookkeeping: `MultiSessionTracker.poll_all()` polls *every* live
session each tick (it always has, for `st`/`list_sessions()`), but
`run_loop()` only ever pushes the events belonging to whichever session
`select()` actually chose that tick into the shared `EventQueue` --
`MultiSessionTracker.poll_and_select()` is the one place that ties the two
together (used by both `derive()`, for tests and any state-only caller, and
`run_loop`'s richer pipeline, so there's only one poll+select per tick, not
two racing against each other's rotate-mode side effects).

`EventQueue` (one instance per bridge run, fake or live) holds `id`
monotonic from 1 and never reused -- even a dropped event keeps its number,
so a gap in `id` on the wire is itself meaningful to the firmware. Capped
at 32 (`EVENT_QUEUE_MAXLEN`); on overflow the *oldest* unsent events are
dropped, never the newest. `run_loop()` drains at most 4
(`EVENTS_PER_TICK`) per tick, writing each as its own `t:"e"` line right
after that tick's `t:"u"` snapshot.

`--fake` mode pushes into the exact same `EventQueue` as live mode (via
`FakeGenerator.poll_events()`, cycling through every kind on a 2.5s
cadence) specifically so the queue's overflow/drain-cap behavior is
exercised identically by both paths -- only *detection* differs between
fake and live.

## Tray

`tray.py` is a Windows system-tray front-end that supervises the bridge's
emit loop on a background thread inside its own process and shows its live
state as a tray icon. It exists mainly to make one failure mode *visible*:
a usage display that silently stops updating is worse than no display,
because the panel keeps showing a stale number that looks live -- the tray
icon exists so that failure shows up on the PC, not just (eventually, after
10s of serial silence) on the board.

```sh
pip install -r requirements-tray.txt   # pystray + Pillow; NOT needed by
                                        # claude_usage_bridge.py itself
pythonw tray.py --port COM5            # the real invocation: no console window
python tray.py --fake --stdout         # dev/test: keeps your console
```

`tray.py` accepts and passes through every one of the bridge's own flags
unchanged (`--fake`, `--port`, `--out`, `--no-usage`, `--usage-interval`,
etc.) -- it calls `claude_usage_bridge.parse_args()`/`build_outputs()`
directly, no separate flag set of its own.

**Icon** -- readable at 16x16, shape/fill vary (not just colour):
- `active` -- solid filled green disc with a small white core.
- `question` -- solid filled orange disc (same solid shape as `active`, so
  it reads as at least as urgent) with a white "?" drawn from primitives
  (arc + line + dot, not a font) -- deliberately louder than `waiting`,
  matching PROTOCOL.md's "question outranks waiting" rule.
- `waiting` -- amber disc, bottom half filled, outlined -- a "half" silhouette.
- `idle` -- thin hollow gray ring, no fill.
- `offline` -- hollow gray ring with a short horizontal dash (an "off" mark,
  not a "broken" one) -- offline is a legitimate healthy reading (link fine,
  no session), so it deliberately reads as calm, not alarming.
- `error` -- a red **square** with a white "!" -- shape, not just colour,
  set apart from every legitimate state (offline included) since it means
  the numbers on the panel are lying: worker thread died, a `--port` serial
  connection is currently down, or no snapshot has been produced in
  `STALE_AFTER_SECONDS` (20s, 2x the firmware's own 10s offline timeout).
- A pause overlay (two small dark bars) layers onto whichever state icon is
  current when emitting is paused, so a paused display is never mistaken
  for a live one.

**Tooltip**: current state, ctx/5h/weekly percentages, and seconds since
the last successful update; an error tooltip names the specific problem
(thread crash message, "serial port disconnected", or "no update in Ns").

**Usage notifications**: the firmware draws an unknown `h5`/`wk` (`-1`) as
an empty ring, which looks the same as 0% usage. So the tray shows a Windows
notification when the 5-hour and weekly data stops being real, and another
when it comes back. Needing a sign-in notifies immediately, since it never
fixes itself (see "Sign-in" below, which also covers the notifications about
a sign-in's progress and end date). Network, 403, 429 and 5xx failures only
notify once they have lasted
`USAGE_PROBLEM_GRACE_SECONDS` (30 min). The reason also appears as a
`Usage: ...` line in the tooltip and menu. You are notified once per outage,
plus once at each tray start while the problem is still there.

**Menu**: a live (non-clickable) status summary (including which session
mode is active, and the pinned project name when relevant), a **Session
mode** submenu (radio-style: Priority / Rotate / Pinned, see
"Session selection" above), a **Pin session** submenu listing every
currently-live session by project name and state (e.g. `waveshare
[active]`) -- picking one both pins it and switches into pinned mode, since
pinning a project that isn't also the active mode would otherwise do
nothing visible; the submenu re-reads the live session list fresh each time
it's opened (via `run_loop`'s `on_sessions` callback into the supervisor,
not a fixed snapshot). Then Pause/Resume emitting (freezes writes to
outputs while the worker keeps tracking state -- overlays the pause icon so
this is never silent), Restart bridge worker (stops and re-creates the
worker thread and its outputs from scratch -- the fix for a `--port` that
needs a fresh connection), Open log/feed file (opens `--out`'s file if set,
else `tray.log` next to this script), Start with Windows (see below), and
Quit.

**Session mode/pin persist across restarts**, in `tray_session_config.json`
next to `tray.py` (i.e. `bridge/tray_session_config.json`) -- only the tray
writes this file; plain `claude_usage_bridge.py` is stateless and takes
`--session-mode`/`--pin` fresh each run, nothing is read back on its own.

**Precedence at tray startup: an explicit `--session-mode`/`--pin` flag
always wins, then the persisted file, then the documented default
(`priority`, no pin)** -- standard "flag beats stored state" precedence, the
same as almost any CLI tool with a config file. This is deliberate and was
chosen over the reverse specifically because the reverse is a nasty,
invisible failure mode: pin a session in the tray on Monday and forget
about it, then on Friday run `--session-mode rotate` from a terminal and
watch it stay stubbornly pinned instead, with nothing on screen to suggest
a JSON file you've never looked at is the reason. If the tray's behavior
ever looks wrong and you didn't expect a mode/pin to be sticking, check (and
if needed delete) `bridge/tray_session_config.json`.

Mechanically: `claude_usage_bridge.parse_args()` leaves `--session-mode`/
`--rotate-interval`/`--pin` as `None` when the flag genuinely wasn't typed
(rather than filling in "priority"/`3.0` itself), specifically so `tray.py`
can tell "not passed" apart from "the default value" and resolve the chain
above; `run_loop()` is where `None` finally becomes the real default, for
both the plain-CLI path and (after the tray has already done its own
resolution and written the result into `args`) the tray path.

Picking a mode or pinning a project **from the tray menu still always wins
for the rest of that run**, and still persists, regardless of whether this
launch had an explicit flag -- a click is the most recent explicit
instruction there is, so it applies immediately (the next tick, no
restart) and is saved for next time. The precedence rule above is about
*startup* only: which source seeds the initial mode/pin, not what a later
menu click does.

**Desk pet**: every `"t":"u"` snapshot carries a `pet` key (`cat` default,
`crab`, `robot`, `blob`; the list is `PET_IDS` in `claude_usage_bridge.py`).
Pick it with `--pet <id>` or the tray's **Pet** radio submenu; a menu click
applies on the next tick (no restart) and is saved as `pet` in
`tray_session_config.json`. Startup precedence matches session mode: explicit
`--pet` > persisted choice > `cat`.

**Autostart**: toggling "Start with Windows" creates or removes a
`.lnk` in `shell:startup` (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\ClaudeUsageBridgeTray.lnk`)
pointing at `pythonw.exe tray.py <your flags>`, via a `WScript.Shell` COM
call shelled out through PowerShell -- no new dependency. The checkbox
reflects whether that exact file currently exists each time the menu opens,
so it stays correct if you delete or move the shortcut by hand.

**Design note**: `claude_usage_bridge.py`'s emit loop is
`run_loop(args, outputs, script_writer, on_snapshot=None, stop_event=None,
should_emit=None, get_session_mode=None, get_pin_project=None,
on_sessions=None)`; `main()` is a thin wrapper around it. All extra
parameters are optional and no-ops by default -- `main()`'s own behavior is
unchanged. `tray.py` supplies `get_session_mode`/`get_pin_project` (polled
once per tick, live mode only) so the tray's Session mode/Pin menus take
effect without a worker restart, and `on_sessions` (also once per tick) to
keep `BridgeSupervisor.live_sessions` -- and so the Pin submenu -- in sync.
`tray.py` is the only file that imports `pystray`/`Pillow`;
`claude_usage_bridge.py` stays importable and runnable with the standard
library alone (checked by blocking both imports and re-running the whole
bridge, including its own test suite).

### What was verified (tray)

- **All four fake states + transitions**: ran `tray.py --fake` for 70s
  real-time; the log shows the icon changing `active` (t=0) -> `waiting`
  (+19s) -> `idle` (+14s) -> `offline` (+14s) -> `active` (+14s), matching
  `FakeGenerator`'s documented 18/14/14/14s segments.
- **Error icon on a real thread crash**: monkeypatched `FakeGenerator.snapshot`
  to raise on the 4th call, ran a real `BridgeSupervisor`, and confirmed
  `display_state()` flips to `error` within one tick, with the crashing
  exception's message in the tooltip line and the full traceback in
  `tray.log`; confirmed the worker thread is actually dead afterward
  (`thread.is_alive() == False`).
- **Autostart, both directions, for real**: `AutostartManager.enable()`
  created the `.lnk`; read back its `TargetPath`/`Arguments`/`WorkingDirectory`
  via a second PowerShell/WScript.Shell call and confirmed they're
  `pythonw.exe`, the exact CLI args passed in, and this directory;
  `disable()` removed the file; confirmed absent from `shell:startup`
  afterward. Left disabled at the end of the session.
- **`pythonw` produces no console window**: launched `pythonw.exe tray.py
  --fake --stdout`, and via `Get-Process` confirmed `MainWindowHandle` is
  `0`/no title for that PID (a notification-area icon has no top-level
  window at all, which is expected) -- no new `cmd.exe`/`conhost.exe`
  appeared for it. Also fixed the specific crash this launch mode causes if
  unhandled: under `pythonw`, `sys.stdout`/`sys.stderr` are `None` (no
  console attached), and the bridge's own `eprint()` would crash the first
  time anything logs; `tray.py` redirects both to `tray.log` whenever
  there's no real console, so `pythonw` runs never hit this.
- **Pause/resume**: paused a running supervisor mid-stream and confirmed the
  `--out` file's line count froze for a full second, then grew again after
  resuming; confirmed `display_state()` stays a real state (not `error`)
  while paused, with `paused=True` surfaced separately.
- **Restart**: called `restart()` on a live supervisor and confirmed the old
  worker thread was stopped (`is_alive() == False`) and a new one was
  started (`seq` restarts from 1, proving fresh generator/output state, not
  a resumed one).
- **Wire protocol unaffected**: `tools/check_protocol.py` reports 0
  violations against a fresh `--fake` run and against `scripts/demo-tour.txt`,
  after the `run_loop` refactor (both the original one and the later
  session-selection one).
- **Existing test suite**: all 11 `test_usage_poller.py` tests still pass
  unchanged; 13 new `test_session_selection.py` tests added (see "Session
  selection" above and "What was verified" below).
- **Session mode/Pin menus, end-to-end, without a GUI loop**: instantiated a
  real `BridgeSupervisor` against synthetic multi-session transcript
  fixtures (two live sessions), let the worker thread run for real, and
  confirmed: `sup.live_sessions` populates from the `on_sessions` callback;
  `set_session_mode()`/`set_pin()` update state, persist to
  `tray_session_config.json`, and take effect on the *next* tick with no
  restart; `build_session_mode_menu()`/`build_pin_menu()` produce the right
  item text and exactly one `checked=True` radio item each; simulating a
  real click (`MenuItem.__call__(icon)`) on a Pin submenu item both pinned
  that project and flipped the mode to `pinned`; a corrupt/pystray-invalid
  action signature was actually caught this way -- see "a pystray gotcha"
  below.
- **A pystray gotcha, caught and fixed by the above**: `MenuItem`'s action
  callable is validated by raw `__code__.co_argcount`, which counts
  *declared* parameters regardless of default values -- a closure written
  as `def _click(icon, item, p=proj): ...` (3 declared params) raises
  `ValueError` even though `p` has a default and every real call site only
  ever passes 2 args. Fixed by using a proper closure factory (`p` captured
  from the enclosing scope, not a default arg) so the returned function's
  signature is exactly `(icon, item)`. `build_session_mode_menu()`'s
  `make_setter()` already did this correctly; `build_pin_menu()` initially
  didn't -- this was only caught by actually constructing the menu and
  iterating it, not by reading the code.
- **Startup precedence (explicit flag > persisted config > default)**:
  `tests/test_session_precedence.py`, 13 tests, all passing (also verified
  by hand against real `BridgeSupervisor` instances before being written up
  as tests). `resolve_session_settings()` — the small function
  `claude_usage_bridge.py` now factors this resolution into — is checked on
  its own: neither flag passed resolves to `SESSION_MODE_DEFAULT`/
  `ROTATE_INTERVAL_DEFAULT`, an explicit `--session-mode`/`--rotate-interval`
  passes straight through unchanged, and `--pin` has no baked-in default
  either. The `--session-mode pinned` / `--pin` cross-check is confirmed to
  still validate against the *raw* CLI args (a bare `--session-mode pinned`
  still errors; no flag at all never trips it, since that check has no
  business reaching into a persisted JSON file). Then `tray.py`'s
  `BridgeSupervisor`, against a synthetic multi-session fixture: no flag +
  a persisted `pinned`/`proj-two` config -> the persisted value wins;
  explicit `--session-mode rotate` + that same persisted config -> the flag
  wins for mode, while `--pin` (not passed this run) still falls back to
  the persisted project -- proving the two fields resolve independently;
  no flag + no persisted file -> the documented default (`priority`, no
  pin); an explicit `--pin` overrides a persisted one even when the mode
  flag wasn't passed. Finally, that a menu click always wins immediately
  and persists regardless of how the run started: an explicit
  `--session-mode priority` at startup, then a simulated click to `rotate`
  mid-run, wins on the very next read and is written to
  `tray_session_config.json`; a simulated Pin-submenu click both pins and
  switches to `pinned` mode, and persists both fields together.
- **`claude_usage_bridge.py` stays dependency-free**: blocked `pystray`/`PIL`
  imports via a `builtins.__import__` shim and confirmed the bridge module
  still imports and `main()` still runs `--fake --stdout` end to end;
  separately confirmed `tray.py` itself, under the same block, prints one
  clean actionable line (`tray.py requires pystray and Pillow...`) and exits
  2 -- no traceback either way.
- **Not verified**: the tray running against the real board on `--port
  COM5` (the board is physically attached to the test machine, but another
  agent may have been using that port with nothing flashed yet, so `--port`
  was never opened during this work -- only `--fake`/`--out` and a
  deliberately-invalid `--port COM5` string baked into an autostart
  shortcut's *arguments*, which never opens the port). The `SerialOutput`
  reconnect-with-backoff path itself was already verified against the real
  board by the agent that wrote `claude_usage_bridge.py` (see "What was
  verified" above in this file) and is unchanged by this work; only the
  tray's *detection* of a down `SerialOutput` (`o.ser is None` -> the error
  icon) is new and was verified by code inspection, not a live cable-pull.
  Also not screenshotted: the actual rendered tray icon pixels in the
  Windows notification area (no screenshot tooling for the OS tray was
  available in this session) -- verified instead via the state-transition
  log above, which proves the icon-update calls ran without exception on
  every transition, plus a visual read of each `icon_*()` function's drawing
  code. This still holds for the Session mode/Pin submenus added later: not
  screenshotted, but every item's text/checked state and every click path
  was exercised programmatically (see the session-mode bullet above), and a
  live board was never touched (COM5 has another agent's bridge running
  against it throughout this work -- not opened, not killed).

## Tests

```sh
python -m unittest discover -s tests -v
```

`tests/test_usage_poller.py` (stdlib `unittest`, no pytest needed) exercises
`UsagePoller`'s backoff/caching behavior against a scripted stub HTTP seam —
no real network call — plus `fetch_usage()` itself (the seam that makes the
real call) against a monkeypatched `urllib.request.urlopen`.
`tests/test_session_selection.py` exercises `MultiSessionTracker` --
subagent exclusion (the hardware bug fix), the three selection modes, and
the `question` state's precedence over `waiting` -- against synthetic
transcript fixtures under a temp directory, never real `~/.claude/projects`
files. `tests/test_session_precedence.py` covers the
`--session-mode`/`--rotate-interval`/`--pin` resolution chain itself
(`resolve_session_settings()` in `claude_usage_bridge.py`, plus
`tray.py`'s `BridgeSupervisor`, including a persisted config still naming
the removed `recent` mode falling back to the default) -- its tray-dependent
half is automatically skipped if `pystray`/`Pillow` aren't installed, so
`claude_usage_bridge.py` stays testable without them. `tests/test_ring_tiers.py`
covers `pace_tier()`/`context_tier()`/`UsagePoller.tiers()` -- every guard,
both exact ratio boundaries, clock-skew clamping, unknown inputs, and the
two scenarios named in the requirement (90% late = green, 20% early = red).
`tests/test_context_limit.py` covers `resolve_context_limit()` and the
context-window-detection bug fix. `tests/test_events_and_roster.py` covers
the event stream added in protocol v2 -- `roster_char()`, event text
sanitization/truncation, `EventQueue` overflow/draining, history-replay
suppression, `SessionState`'s per-kind event detection
(prompt/reply/done/err/model/compact/ask), and `SubagentRoster`'s real
on-disk layout, `agentType` labelling, stable ordering, session-switch
reset, and max-age eviction. `tests/test_session_roster.py` covers the
session roster row and the two state rules feeding it: the
`WAITING_HOLD_SECONDS` expiry (including that it does *not* apply to a
subagent, whose `waiting` means "finished"), the busy-subagent mtime probe
and its overrides, and `session_roster()`'s urgency ordering, stability,
per-project collapsing, `agi` targeting, and cap behaviour -- see "What was
verified" below for exactly what each asserts.

## All flags

Run `python claude_usage_bridge.py --help` for the full list. Notable ones
not covered above: `--tick-ms` (default 250), `--duration` (stop after N
seconds; default runs forever), `--projects-root` (override
`~/.claude/projects`), `--credentials` (use one specific login file; see
"ClauDesk's own login" below), `--cli-version` (override the
`claude-code/<version>` User-Agent sent to the usage endpoint; default asks
the installed `claude --version`), `--session-mode`/`--rotate-interval`/
`--pin`/`--session-max-age` (see "Session selection" above),
`--context-limit` (see "Context window size detection" above),
`--agent-max-age` (default 300s; see "Session roster" above).

## State-machine interpretation

PROTOCOL.md's four states leave one edge case underspecified — what to show
when a tool call has been running quietly for a while (past the 5s "active"
recency window, but the turn clearly isn't finished). This bridge resolves
it as: `idle` (5+ min of total silence) is checked first and wins outright;
within that window, `active` covers both "something was appended in the last
~5s" *and* "an assistant turn is still open" (no terminal `stop_reason` seen
yet since the last human message); `waiting` only applies once a turn has
genuinely ended and the 5s grace period has passed. See the docstring on
`SessionState` in `claude_usage_bridge.py` for the exact logic. (This is
per-session — see "Session selection" above for how the bridge picks which
session's state actually gets shown when several are running at once.)

Two rules narrow `waiting` further, both because "the turn ended" turned out
to be a much weaker signal for "your move" than it looks:

- **It expires.** `waiting` holds for `WAITING_HOLD_SECONDS` (10s) past the
  grace window, then reads `idle`. `question` is exempt.
- **Running subagents beat it.** If the session's `subagents/*.jsonl` are
  newer than its own last entry, it reads `active` — the agent is blocked
  on them, not on you. This also overrides `idle`, since a long fan-out
  leaves the parent transcript silent for minutes. It does *not* override
  `question`.

Note both rules apply to main sessions only. A subagent's `waiting` means
"finished", which is a permanent fact rather than a request for attention,
so it neither goes stale nor gets overridden.

## What was verified

- **The session roster row, measured against live transcripts before
  changing anything.** With three finished and two running subagents under
  this project, a probe using the bridge's own classes reported
  `ag="bdddbb"` — main busy, two busy subagents, three finished ones held
  on the roster for the full 300s max-age. Two things fell out of that
  reading, and both are now fixed: finished subagents occupied the *earliest*
  pip slots (first-seen order), so with a few more completions the running
  ones would have been pushed past the firmware's 6-pip limit into the `+N`
  overflow; and a second live *chat* contributed nothing to the row at all,
  which is the reported "two agents running, one green icon". The row is now
  one circle per project, urgency-ordered.
- **`.meta.json` has no `name` key.** Read from the real files rather than
  assumed: an unnamed spawn writes `{"agentType": "general-purpose",
  "description": "...", "toolUseId": "...", "spawnDepth": 1, "model":
  "sonnet"}`. `_load_label()` had been looking for `name` and falling
  through to the filename stem, so every subagent in a run was labelled
  `agent-a2ce` (the `agent-<hash>` stem, clipped by `EVENT_AGENT_MAXLEN`).
  Now falls back to `agentType`.
- **Both `end_turn` and `tool_use` really do occur as the trailing
  `stop_reason` while background subagents are alive** — checked across all
  ten of this project's transcripts (e.g. one with 301 `tool_use` / 76
  `end_turn`), including the exact sequence the busy-subagent rule exists
  for: `tool_use: Agent` → an immediate tool_result saying the agent is
  running → a text-only `end_turn` ~10s later while the subagent works on.
  So "the main agent has stopped" cannot be read off `stop_reason` alone,
  which is what `refresh_subagent_busy()` is for.
- **The halo, by headless capture**, replaying the regenerated
  `scripts/demo-tour.txt` through the sim: two green circles with the halo
  on the current one, the halo walking to the next circle as `agi`
  advances, and the overflow case (`agn:15`) drawing six circles plus `+9`
  with no halo at all — `agi` was 7-8, past what the firmware draws, and a
  halo on the wrong circle would be worse than none.
- **`--fake` mode**: ran for several seconds via `--stdout`, and generated
  the full 60s `scripts/demo-tour.txt` — confirmed all four states appear,
  `ctx` ranges from 11 to 94, model badge cycles across the loop boundary,
  and every line is well under the 512-byte cap (max observed: 191 bytes,
  after `wkc`/`h5c`/`ctxc` were added — see below).
- **Per-project collapsing (the "Pin menu shows `localllm` ten times" bug)**:
  real-data investigation first — counted actual transcripts modified in
  the last 6h to distinguish "the subagent fix regressed" from "this is a
  different bug": `waveshare` had 2 top-level sessions and 5 recent
  *subagent* transcripts, none of the five showing up as candidates
  (confirming the subagent exclusion is still sound); `d--localllm` had 9
  top-level sessions in that window, only 4 of them under 70 minutes old.
  Fixed with `_group_by_project()`/`_project_representative()` in
  `MultiSessionTracker`, applied consistently to `list_sessions()`,
  `rotate`, and `pinned` (see "Per-project collapsing" above for the
  representative rule and why `priority` needed no change). 6 new tests in
  `test_session_selection.py`'s `ProjectDedupTests`: 9 sessions across 2
  projects collapse to exactly 2 `list_sessions()` rows; the collapsed
  entry shows the *waiting* session's state, not a co-located idle one's;
  `rotate` visits exactly 2 projects over 12 ticks, not 4+ raw sessions;
  removing one of a project's several sessions doesn't force `rotate` to
  switch away early (the project is still live via its other session);
  `pinned` picks the active session over an idle one when both match the
  pinned project; `priority` is unaffected by duplicate sessions in a
  project. Live: rebuilt the exact reported shape synthetically (9
  `localllm` sessions, 2 `waveshare`) via `MultiSessionTracker` directly and
  via a scratch copy of `tray.py`'s actual `build_pin_menu()` — both
  produced exactly 2 entries; `rotate` visited exactly `['localllm',
  'waveshare']` over 8 ticks. Also lowered `--session-max-age`'s default
  6h → 1h based on the real-data finding above (documented under "Session
  selection").
- **Context window size detection (the "ctx pinned at 100%" bug)**: fixed
  and verified two ways. Real-data investigation (before writing any fix):
  grepped every real `~/.claude/projects/**/*.jsonl` for a dedicated
  context-size field — none found — then computed the max observed raw
  usage total per model across all real transcripts: `claude-sonnet-5` up
  to ~721,665 and `claude-opus-5` up to ~621,782 (both need the 1M tier;
  neither ever carries a `[1m]` suffix), versus `claude-haiku-4-5` maxing at
  ~83,614 and `claude-fable-5` at ~92,473 (both consistent with staying at
  200k). Live: reran the bridge against real transcripts (`--no-usage`) —
  `ctx` for the session that used to read 100 now reads 28, with the
  expected one-time stderr warning explaining the correction.
- **Per-model context windows (the "Sonnet 5 reads 46% when `/context` says
  9%" bug)**: the follow-up to the above, for 1M sessions *below* 200k,
  where the observation-based correction can never fire. Source of truth is
  Claude Code's own model capability table, read out of the installed
  `claude.exe` (v2.1.239) rather than inferred — including its rule for
  which models are 1M without a `[1m]` suffix (`native_1m`). Verified live
  against the real transcript that triggered the report
  (`claude-sonnet-5`, 92,052 tokens): now resolves a 1M limit and reports
  `ctx:9`, matching that session's own `/context` readout (91.6k/967k, 9%);
  previously 46%. Synthetic coverage in `tests/test_context_limit.py`:
  every natively-1M model id, every 200k one, date-stamped and
  provider-prefixed ids, an explicit `[1m]` suffix overriding a 200k model,
  and `<vendor>/<model>` routes plus unknown ids falling back to 200k.
- **`resolve_context_limit()` itself** (`tests/test_context_limit.py`): on
  its own (unchanged/at-boundary/upgrade/beyond-every-known-tier, and that
  it never lowers); the exact reported numbers (255,427 tokens for
  `claude-opus-5`) resolving to 1M and `ctx:26`, not 100 (now via the model
  table, which reaches the same answer without waiting for the 200k
  crossing — the warning-fires-once test uses `claude-sonnet-4-6`, a real
  200k model, so it still exercises the observation path); a genuine 195,000
  token session under a real 200k limit still correctly reporting `ctx:98`
  (not reinterpreted as needing 1M just because it's a big number); the
  `--context-limit` override winning outright even when detection would
  otherwise trigger an upgrade; `ctx` never exceeding 100 even for a total
  beyond every known tier; the limit staying at 1M after a later
  (post-compaction) entry reports far fewer tokens; and the upgrade warning
  firing exactly once across three qualifying entries in the same session.
- **Ring colour tiers (`wkc`/`h5c`/`ctxc`)**: `tests/test_ring_tiers.py`, 25
  tests, all passing, pure arithmetic (no clock/network needed) —
  `pace_tier()`/`context_tier()`/`UsagePoller.tiers()` directly:
  - the two scenarios the requirement names by hand: 90% used with an hour
    left *in the weekly window* → tier 0 (an hour is a small slice of 7
    days: `elapsed_frac≈0.994`, `expected_pct≈99.4`, `ratio≈0.905`); 20%
    used ten minutes into the *session* window → tier 2
    (`elapsed_frac≈0.033`, `expected≈3.3%`, `ratio≈6.0`) — worth noting
    explicitly which window each example uses, since the requirement's
    prose doesn't say and it only comes out green/red respectively for the
    window it implicitly means.
  - both guards: `actual_pct=4` never trips red even with a reset time that
    would otherwise force a huge ratio (floor); `actual_pct=5` exactly is
    *not* floored and reaches the real ratio math; `actual_pct=99` is
    always crit even when the honest ratio would compute green (ceiling);
    `actual_pct=98` is not ceiling-forced.
  - all three ratio bands, both exact boundaries: against a fixed
    `expected_pct=50` setup, `actual=50` → ratio 1.0 exactly → tier 0 (not
    1); `actual=62.5` → ratio 1.25 exactly → tier 1 (not 2); plus one value
    just inside and just outside each boundary.
  - clock skew / stale cache: a reset time already in the past clamps
    `time_until_reset` to 0 rather than going negative; one far beyond the
    window clamps to the full window rather than exceeding it (and the
    `expected_pct==0` divide-by-zero edge that clamp creates resolves to
    crit, not a crash); a reset time ~11.5 days in the past doesn't crash
    either.
  - unknown inputs: the `-1` sentinel, a missing `resets_at`, and `None`
    actual — alone and combined — all resolve to tier 0, per the "don't
    paint red over a network problem" choice documented above.
  - `ctxc`'s fixed thresholds at both boundaries (49.9/50, 74.9/75) and a
    non-numeric input.
  - `UsagePoller.tiers()`: reports 0/0 before any successful poll; after
    one, reflects the cached `h5`/`wk` against the *current* `now_utc`
    passed to `tiers()` each call (not a value frozen at poll time) — the
    same cached 90%/1h-left reading is warn right after the poll and ok two
    hours later once the (unrefreshed) cached reset time is in the past.
  - Live: reran the bridge against real transcripts (`--no-usage`, so no
    extra network calls) — confirmed `ctx:100` correctly produced `ctxc:2`,
    and `h5:-1`/`wk:-1` (unknown, since `--no-usage`) correctly produced
    `h5c:0`/`wkc:0`.
  - `tools/check_protocol.py` updated (it's unowned, per the task) to know
    `wkc`/`h5c`/`ctxc` and validate them as ints in 0..2; regenerated
    `scripts/demo-tour.txt` (the old one fails the checker's key-coverage
    check now that three more keys are documented) — 0 violations, all
    three tiers 0/1/2 observed in the 60s demo.
- **`--out` file output**: wrote while a second process concurrently opened
  and read the same file mid-write on Windows — no lock conflict, no
  `PermissionError`.
- **Live transcript tailing**: ran against this machine's real
  `~/.claude/projects/` tree; confirmed `ctx`, `tps` (dropping to 0 within 5s
  of the tool call finishing), `tl`/`ta`, and `pj` all tracked a real,
  currently-running agent session correctly, `pj` reporting a stable
  `"waveshare"` across several consecutive polls of this very session (not
  drifting per-tick the way it used to). (This exercised the single-session
  tailing/derivation logic, since renamed to `SessionState` when
  multi-session support was added -- see "Session selection" above and its
  own verification section below -- but the tailing/parsing code itself is
  otherwise unchanged by that refactor.)
- **`pj` project-identity stability (the "reported `bridge`, an hour ago
  `waveshare`" bug)**: fixed and verified two ways. Live: reran the bridge
  against this machine's real transcripts, confirmed `pj` holds steady
  session over session rather than tracking whatever directory a tool call
  most recently `cd`'d into. Synthetic (`ProjectNameDerivationTests` in
  `test_session_selection.py`, 5 tests): a session whose `cwd` moves three
  times across an hour (`waveshare` → `.../bridge` → `.../bridge/tests`)
  still reports `pj:"waveshare"` at the end, both via the initial
  tail-replay-based rebuild and via a `cwd` arriving live through `poll()`
  afterward; a 601-entry session where the true first `cwd` sits well
  outside `_rebuild_state()`'s 500-line tail-replay window is still found
  correctly (proves `_find_first_cwd()`'s separate full-file forward scan is
  actually doing something, not redundant with the tail replay); a session
  with no `cwd` in any entry at all falls back to
  `decode_project_dir_name()`. `decode_project_dir_name()` itself is
  checked against a hardcoded table of **all 29 real directory names**
  under `~/.claude/projects/` on this machine (`ls`'d and copied in by
  hand) — every one decodes to the expected label; see "Project identity"
  above for the one deliberately-accepted miss (`Github` itself, the root,
  with no project name to recover) and why this is a fallback rather than
  the primary source given that ambiguity.
- **State-machine transitions**: `active` → `waiting` → `idle`, plus
  `offline` for "no session found", verified with a scripted unit test
  feeding synthetic transcript entries at controlled timestamps directly
  into the tracker (real 5-minute idle/waiting waits aren't practical to sit
  through by hand).
- **OAuth usage endpoint**: called it twice (the two-call budget the task
  asked me to stick to) against this machine's real credentials — got a
  real `200` with the shape described below, and confirmed the mapped
  `h5`/`wk`/`h5r`/`wkr` values landed in the emitted snapshot on the second
  call. Did **not** call it repeatedly against the real endpoint to test
  backoff/429 behavior — that's covered instead by `tests/test_usage_poller.py`
  (see below), which exercises the same code path with zero network calls.
- **Missing/bad credentials path**: pointed `--credentials` at a
  nonexistent file — logged one warning, then served `-1`/`-1`/`""`/`""`
  every tick without crashing, as intended.
- **Backoff/caching, against a scripted stub (no network)**:
  `tests/test_usage_poller.py`, 11 tests, all passing. To make this testable,
  `UsagePoller` now takes an injectable `http_get` (default: the real
  `fetch_usage()`, which wraps `urllib` and raises `UsageEndpointError` on
  any failure — HTTP error, network error, or an unparseable body); this is
  the "small refactor" mentioned in the task, and it's behavior-preserving —
  `--fake` and live-mode output were re-diffed before/after and are
  identical. What the suite asserts, against a 200→429→429→429→200 sequence
  with a network timeout and a malformed-JSON 200 woven in, plus dedicated
  tests for each point in isolation:
  - backoff grows on each consecutive failure and caps at exactly 1800s
    (30 min) — asserted against the literal sequence `60 → 120 → 240 → 480 →
    960 → 1800 → 1800`.
  - the interval floor holds: constructing a poller with `interval=5` still
    yields `poller.interval == 60`, and the starting backoff is that clamped
    value, not the requested one.
  - backoff resets to the base interval immediately after a success.
  - cached `h5`/`wk` keep being served through every failure in the run
    (429, 500, a network timeout, and a malformed body all tried in turn) —
    never overwritten by a failed poll.
  - `-1`/`-1`/`""`/`""` appear only when there has *never* been a good
    response — a run of nothing-but-failures is asserted to report `-1`s on
    every single poll.
  - a malformed 200 body is treated as a failure, not cached as good data —
    tested two ways: `fetch_usage()` itself converts an unparseable body into
    `UsageEndpointError` (against a monkeypatched `urllib.request.urlopen`,
    still no network call), and separately, `UsagePoller._poll`'s generic
    exception fallback is proven to catch even a *raw*, unwrapped
    `json.JSONDecodeError` reaching it (not just the documented
    `UsageEndpointError`), so a bug in the seam degrades the same way a
    network failure does rather than crashing the bridge.
- **`--port` failure modes, all three exercised for real** (this machine
  happens to have the actual board attached on COM5 — VID:PID 303A:1001 —
  which made two of these testable without a stand-in):
  - **Bad port name**: `--port COM99` (doesn't exist) → one clean line,
    *"that port doesn't exist -- check the name (Device Manager, or `pio
    device list`) and that the board is plugged in"*, retries with backoff,
    no traceback.
  - **Port that exists but is busy**: held COM5 open from a second Python
    process, then ran the bridge against it → one clean line, *"that port is
    busy -- close whatever else has it open (Arduino Serial Monitor, another
    bridge instance, PlatformIO) and retry"*.
  - **pyserial not installed**: ran the bridge in a subprocess with a
    `builtins.__import__` shim that makes `import serial` raise
    `ImportError`, to hide it for real rather than just reasoning about the
    code path → *"--port requires pyserial, which isn't installed. Fix: pip
    install pyserial"*, clean `sys.exit(2)`, no traceback.
  - Added `classify_serial_error()` so both the not-found and busy cases get
    a distinct, actionable hint — previously both just echoed pyserial's raw
    (fairly cryptic) exception text. This only changes stderr diagnostic
    text, not anything on the wire — the firmware never sees it.
- **Session selection (the hardware flip-bug fix + priority/rotate/pinned/
  recent)**: `tests/test_session_selection.py`, 13 tests, all passing,
  entirely against synthetic transcript fixtures in a temp directory (per
  the task's explicit instruction — never real `~/.claude/projects` files
  for this part). What's asserted:
  - **the bug fix**: a synthetic scenario reproducing exactly what was seen
    on hardware — a subagent transcript with a far newer mtime than its
    parent session, different model, wildly different token counts — proves
    it's excluded from the candidate pool entirely (`list_sessions()` shows
    only the real session), and that `recent` mode (which is what used to
    just chase the newest mtime) still resolves to the main session, model
    and all.
  - `is_subagent_transcript()` on its own: true for any path with a
    `subagents` component at any depth, false for a project literally named
    `subagents-tool` (a substring match would have been wrong).
  - `priority`: a session in `waiting` wins over one in `active` that was
    touched more recently, and over one in `idle`; `active` beats `idle`
    when nothing is waiting; ties within the same state go to whichever was
    touched most recently.
  - `rotate`: holds on the current session until `rotate_interval` elapses,
    then advances; cycles through all sessions and wraps back to the first
    after a full lap; switches away immediately (not on the next scheduled
    tick) if the currently-shown session is removed from the pool mid-run.
  - `pinned`: case-insensitive match on project name; no match returns
    `None` (→ bridge-wide `offline`, not a silent fallback to some other
    session) whether because nothing matches or because no `--pin` was
    given at all.
  - `recent`: the most-recently-touched session wins (this mode's own
    behavior, independent of the bug-fix scenario above).
  - every mode reports `offline` when there are zero live sessions at all.
  - End-to-end CLI smoke tests (not part of the unittest suite, run by hand
    against a synthetic `--projects-root`): `--session-mode recent`,
    `--session-mode pinned --pin <project>`, and `--session-mode pinned`
    with no `--pin` (clean `argparse` error, exit 2) — all via `--out`/
    `--stdout`, never `--port`.
- **Not verified**: actually writing bridge data to a real board's firmware
  application over `--port` (no build of this project's firmware was
  available to point it at, and COM5 was left strictly alone throughout —
  another agent had a live bridge running against the real board on that
  port during this work), and the reconnect-with-backoff path on a *mid-run*
  drop specifically (as opposed to a drop at startup, which the busy/missing
  cases above do cover) — that one stays code-reviewed only, per guidance,
  since simulating a live cable-pull isn't practical here.
- **Protocol v2 — question state, `recent` mode removed, agent roster, event
  stream**: `tests/test_events_and_roster.py` (new, 42 tests) plus additions
  to `test_session_selection.py` (question outranking waiting/active, and
  clearing after a later ordinary turn) and `test_session_precedence.py`
  (a persisted `tray_session_config.json` still naming the removed `recent`
  mode falls back to the default) — 141 tests total, all passing
  (`python -m unittest discover -s tests`). `recent` mode's own tests were
  deleted; every other test that merely *used* `mode="recent"` as a
  convenient "just pick this one session" lever was switched to `priority`
  (a single candidate always wins regardless of mode, so this changes
  nothing about what each test actually asserts) — read individually rather
  than blanket-replaced, to confirm none of them were actually testing
  `recent`-specific behavior.
  - **Question state**: verified both the state machine
    (`SessionState.awaiting_question`, cleared by either a human reply or a
    later ordinary turn -- not just "eventually times out") and the
    selection-ranking change (`_project_representative`'s `rank` dict,
    `question:0` ahead of `waiting:1`).
  - **Subagent discovery**: verified against this machine's own live
    session, which had two real subagents running -- `SubagentRoster`
    correctly discovered both from the real
    `<session-uuid>/subagents/agent-<hash>.jsonl` + `.meta.json` layout and
    reused plain `SessionState` (not a parallel deriver) to tail them.
    Synthetic coverage: stable first-seen order across ticks (a
    later-discovered subagent is appended, not resorted ahead of an earlier
    one), roster reset on a session switch, `--agent-max-age` eviction.
    (This predates the move to a per-session roster row; subagents no
    longer produce roster chars of their own, only events -- see "Session
    roster" above.)
  - **Event stream**: verified against the same live session -- real `tool`
    events for `Bash`/`Read` calls (correctly truncated/sanitized, e.g. a
    command with embedded quotes stayed valid JSON), a real `err` event
    correlating a failed `Bash` call back to its tool name via
    `tool_use_id`, and events correctly labeled `a:""` for the main session
    vs `a:"firmware"` for a real subagent. `--fake --script
    scripts/demo-tour.txt --duration 60` was regenerated and, in one 60s
    run, produced all twelve event kinds, all five states, and an `agn`
    spike to 15 (`> AGENT_ROSTER_CAP`) -- `tools/check_protocol.py`
    (extended to validate `t:"e"` lines and the `ag`/`agn`/`st:"question"`
    additions to `t:"u"` lines) reports 0 violations against it, a fresh
    `--fake` run, and the real captured feed above. History-replay
    suppression verified both synthetically (`SessionState._new_events` is
    empty immediately after `open_and_rebuild()`, no matter how much history
    the transcript already has) and live (adopting this machine's own
    long-running session emitted no backlog of events, only new ones from
    that point on).
  - **`check_protocol.py`**: extended (event schema/value checks, `ag`/`agn`
    checks, `st` now includes `question`, default `--require-states` is now
    all five) and re-run against everything above -- 0 violations
    throughout.
  - **Not verified**: the firmware's actual rendering of `question`/the
    roster/the event feed (that's the firmware agent's side of this work,
    per PROTOCOL.md's split of ownership -- this bridge only had to produce
    a conformant wire stream, confirmed by the checker above and by the
    real captured lines quoted in this work's report).
- **The "your turn never clears after you answer" bug.** Reported as: the
  board keeps showing the question/waiting face after the user has already
  answered. Root-caused against a real transcript before changing anything
  (two occurrences of an answered `AskUserQuestion` in
  `~/.claude/projects/.../*.jsonl`): the answer entry is `type:"user"` with
  **no `origin` key at all** and a `toolUseResult` field instead -- not the
  `origin.kind=="human"` shape a typed prompt produces. `_consume_entry`'s
  only other clear-path (the next assistant `stop_reason`) then had to wait
  out however long the agent took to respond, which is exactly the stuck
  window reported. Fixed by `SessionState._detect_question_answered` (see
  "Question state" above). 5 new tests in
  `test_session_selection.py::QuestionAnsweredViaToolResultTests`: answering
  `AskUserQuestion`/`ExitPlanMode` both clear `question` and hold `active`
  (not reverting to `waiting`/`idle`) past the `ACTIVE_RECENCY_SECONDS` grace
  window; an end-to-end `MultiSessionTracker` selection check that an
  answered session stops winning on `question` alone; the uncorrelated-id
  fallback; and the precision check that a tool_result for a *different*,
  known, non-human-input tool does NOT falsely clear `awaiting_question`.
  Full suite: 177 tests, all passing (`python -m unittest discover -s tests
  -v`). Checked the symmetric `waiting`/`pending_turn` path for the same
  class of bug and found none: `waiting` is cleared by an ordinary
  human-origin prompt, which is the normal chat-continuation shape (no
  special tool-answer path like `question`'s), and it already has its own
  independent staleness guard (`WAITING_HOLD_SECONDS` auto-expiry to
  `idle`) -- left unchanged.

## Real transcript schema (what this bridge actually parses)

Learned by reading real files under `~/.claude/projects/<project>/**/*.jsonl`
on this machine (both top-level session files and `subagents/*.jsonl` — both
have the same shape). Relevant fields, per JSONL line:

- `type`: `"user"` | `"assistant"` | (various session-bookkeeping types this
  bridge ignores: `mode`, `summary`, `file-history-snapshot`, `ai-title`,
  `bridge-session`, ...)
- `cwd`: absolute path, present on both `user` and `assistant` entries — the
  *first* one seen in a session (via `os.path.basename()`) becomes `pj`, and
  is then locked for the life of that `SessionState`; see "Project identity"
  above for why it's the first, not the latest.
- `timestamp`: ISO-8601 UTC (`...Z` or `+00:00` suffix seen).
- `origin.kind == "human"`: present only on genuine human-typed prompts;
  absent on `tool_result` "user" entries. This is how the bridge tells "the
  user just replied" apart from "a tool finished running" — both are
  `type: "user"` entries, but only the former should flip the state machine
  out of `waiting`.
- Assistant entries: `message.model` (e.g. `"claude-sonnet-5"`; a
  `"<synthetic>"` sentinel value is seen occasionally and is skipped — it's
  not a real model badge), `message.id` (shared across the multiple JSONL
  lines that make up one streamed response — one per content block: a
  `thinking` block, then a `tool_use` or `text` block, etc.), `message.usage`
  (`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`,
  `output_tokens` — summed for `ctx`), `message.stop_reason` (`null` on
  non-final content-block lines of a message, then set on the final one —
  `"tool_use"` means the turn continues automatically, anything else means
  it's genuinely done), `message.content[]` items with `type: "tool_use"`
  carrying a `name`/`id`/`input` (used for `tl` and, since protocol v2, the
  per-tool event text -- `id` is what a later `tool_result`'s
  `tool_use_id` correlates back to for the `err` event) and `type: "text"`
  (used for the `reply` event's text). A `type: "user"` entry's
  non-human-origin `message.content[]` carries `tool_result` blocks, each
  with `is_error` (bool) and `tool_use_id` -- the `err` event's source.
  Subagent transcripts (`subagents/agent-<name>-<hash>.jsonl`) are the exact
  same shape, plus a sibling `agent-<name>-<hash>.meta.json` carrying
  `{"name", "agentType", "model", ...}` -- `name` is what the agent
  roster/event stream's `a` field shows.

## Usage endpoint response (shape only)

`GET https://api.anthropic.com/api/oauth/usage` with
`Authorization: Bearer <claudeAiOauth.accessToken from ~/.claude/.credentials.json>`
and `User-Agent: claude-code/<version>` returned a real `200` with (only the
fields this bridge uses are listed; the full response has several more
keys/limit types not needed here):

```json
{
  "five_hour": {"utilization": 14.0, "resets_at": "2026-08-22T09:50:00.330243+00:00"},
  "seven_day": {"utilization": 10.0, "resets_at": "2026-08-27T16:00:00.330265+00:00"}
}
```

`utilization` is a float percent (0-100), rounded to an int for `h5`/`wk`.
`resets_at` is ISO-8601 UTC, converted to local time and formatted as
`"3:45pm"` (same calendar day, local) or `"Thu 8:00pm"` (a later day) for
`h5r`/`wkr`. No token value or credential is reproduced anywhere in this repo
or in any report about this work.

### ClauDesk's own login

The bridge keeps its own Claude login in `~/.claude-claudesk/.credentials.json`,
separate from Claude Code's `~/.claude/.credentials.json`. Each renewal replaces
the refresh token, and the old one stops working, so two programs renewing one
login would sign each other out.

- **Until ClauDesk's login exists**, the bridge uses the access token in Claude
  Code's file for as long as it is valid. It never renews that login or writes
  that file. When the token expires (within about 8 hours, unless the CLI renews
  it), sign-in is needed, and that sign-in creates ClauDesk's own login.
- **Session transcripts** are still read from `~/.claude/projects`.
- **`--credentials FILE`** makes FILE the only login: it is renewed and written
  in place, and signing in replaces it. The file has to be called
  `.credentials.json` for sign-in to work, because the CLI picks the name.
  `--credentials ~/.claude/.credentials.json` goes back to sharing Claude Code's
  login, with the problem described above.

### Token refresh

An access token lasts about 8 hours. The bridge renews ClauDesk's login 5
minutes before `expiresAt`, and once more after a 401, with `POST
https://platform.claude.com/v1/oauth/token` and `{grant_type: "refresh_token",
refresh_token, client_id, scope}`.

The request has to say what is sending it (`User-Agent: ClauDesk-bridge/1.0`).
Cloudflare refuses Python's default `Python-urllib/3.x` with a 403 and `error
code: 1010` before the request reaches the login server. Checked on 2026-12-22
with a made-up refresh token: the default name got that 403, and ClauDesk's own
name got the login server's `400 invalid_grant`.

The new tokens are saved before they are used (every other key in the file is
preserved, and the write goes through a temp file and a replace). If the save
fails, the bridge carries on with the copy in memory and retries the save at
every poll. If someone signs in while a renewal is under way, the new login is
kept.

Sign-in is needed only when:

- there is no usable login,
- the login server answers a renewal with `invalid_grant`, or
- the usage endpoint still returns 401 with a token that was just renewed.

Everything else (a 403 block, 429, 5xx, network errors) is temporary. The bridge
retries with backoff, and after 30 minutes the tray says what the problem is.

### Sign-in

When sign-in is needed, `UsagePoller.auth_needed` goes true and the snapshot
carries `"au":1`. There are two ways to sign in without opening a terminal:

- **Tray:** a "Claude sign-in needed" notification appears, and a
  **Sign in to Claude...** item shows at the top of the menu. It's also the
  left-click action while sign-in is needed. (pystray's balloon can't carry
  a button, which is why the notification points at the icon.)
- **Display:** it shows a **SIGN IN** face, and a tap sends `{"t":"login"}`
  back over serial (PROTOCOL.md "Sign-in").

Either way, `LoginLauncher` runs `claude auth login --claudeai` in a new console
window, with `CLAUDE_CONFIG_DIR` set for that process only so the login lands in
ClauDesk's directory. The CLI opens the browser, and the console is there in case
it falls back to a pasted code. `claude` has to be on the bridge process's PATH.

The attempt's progress goes to the tray menu, notifications and the display
(`lg` in PROTOCOL.md): opening the browser, waiting for you, signed in, or failed
with the reason. It fails if `claude` can't be started, its window closes before
there is a new login, or 10 minutes pass. A failed attempt can be retried at once;
only one still in progress blocks another. To start over, close its window.

To sign in by hand, for example without the tray or the board:

```powershell
$env:CLAUDE_CONFIG_DIR = "$HOME\.claude-claudesk"; claude auth login --claudeai; Remove-Item Env:CLAUDE_CONFIG_DIR
```

A login also has a fixed end date (`refreshTokenExpiresAt`), after which
renewing stops working. From 3 days before it, the tray shows one notification a
day and offers **Sign in to Claude...** early. If the date isn't in the file,
there is no warning. The bridge never runs `claude auth status` to find out,
because with an expired token that command can use up the refresh token
(anthropics/claude-code issue 95822).
