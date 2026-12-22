# Bridge → board wire protocol

The board cannot read `~/.claude/**` or reach `api.anthropic.com` on its own.
A **bridge** process on the PC does both, and pushes a compact state snapshot
to the board over the USB CDC serial link the board is already plugged in
with. No WiFi, no credentials on the device.

    ┌────────────────────┐   newline-delimited JSON   ┌──────────────┐
    │ bridge (Python)    │ ─────────────────────────► │ firmware     │
    │  · tails session   │      115200 8N1 USB CDC    │  parses +    │
    │    .jsonl          │                            │  renders     │
    │  · tails subagents │                            └──────────────┘
    │  · polls OAuth     │
    │    usage endpoint  │
    └────────────────────┘

## Framing

One JSON **object per line**, `\n`-terminated, ASCII only, **≤ 512 bytes**.
The firmware reads bytes with `Serial.available()` / `Serial.read()` into a
line buffer and parses on `\n`. Lines longer than the buffer are dropped
whole (the parser resyncs at the next `\n`) — never truncate-and-parse.

Anything that is not a `{`-leading line is ignored, so the bridge may emit
`# comment` lines freely and boot-time noise on the port is harmless.

Every line carries a `"t"` **message type**. Two types exist:

| `t`   | name     | cadence                                    |
|-------|----------|--------------------------------------------|
| `"u"` | snapshot | every tick (~250 ms), always a full snapshot |
| `"e"` | event    | only when something happened; 0-4 per tick   |

An unknown `t` must be ignored by the firmware without disturbing any state
(forward compatibility — a newer bridge may add types), and deliberately
does **not** refresh link liveness: only `"u"` and `"e"` do. A bridge sending
nothing but types this firmware can't read supplies no data to display, so
falling through to the offline face after the timeout is the honest outcome,
not a bug. Showing a stale readout because *some* line arrived would be
worse than showing NO SIGNAL.

## Snapshot object (`t":"u"`)

The bridge sends a full snapshot **every tick**, not deltas. The firmware
keeps no snapshot history it can't rebuild from one line. Missing keys mean
"unchanged"; the firmware must tolerate any subset.

```json
{"t":"u","st":"active","md":"Sonnet 5","pj":"waveshare","tl":"Bash",
 "ta":2,"tps":47,"ctx":88,"h5":21,"wk":63,"h5r":"3:45pm",
 "wkr":"Thu 8:00pm","idle":0,"seq":1841,"wkc":0,"h5c":1,"ctxc":2,
 "ag":"bbqi","agn":4,"agi":0,"pet":"cat"}
```

| key    | type      | meaning                                                        |
|--------|-----------|----------------------------------------------------------------|
| `t`    | string    | message type, always `"u"` for a snapshot                       |
| `st`   | string    | state: `question` \| `waiting` \| `active` \| `idle` \| `offline` |
| `md`   | string    | model badge text, ≤ 15 chars, e.g. `Sonnet 5`, `Opus 5`        |
| `pj`   | string    | project name from transcript cwd, ≤ 20 chars                   |
| `tl`   | string    | last tool called, ≤ 15 chars, e.g. `Bash`, `Edit`. `""` if none |
| `ta`   | int       | seconds since that tool call started                            |
| `tps`  | int       | output tokens/sec, current turn. 0 when not streaming           |
| `ctx`  | int 0-100 | context window used %                                          |
| `h5`   | int 0-100 | 5-hour session window utilization %. `-1` = unknown             |
| `wk`   | int 0-100 | 7-day allocation utilization %. `-1` = unknown                  |
| `h5r`  | string    | 5-hour reset, preformatted clock text, ≤ 12 chars               |
| `wkr`  | string    | weekly reset, preformatted clock text, ≤ 12 chars               |
| `idle` | int       | seconds since last transcript activity                          |
| `seq`  | int       | monotonic counter; advances every tick                          |
| `wkc`  | int 0-2   | weekly ring colour tier: 0=ok(green) 1=warn(amber) 2=crit(red)   |
| `h5c`  | int 0-2   | 5-hour ring colour tier, same encoding                           |
| `ctxc` | int 0-2   | context ring colour tier, same encoding                          |
| `ag`   | string    | session roster, one char per live chat, ≤ 12 chars — see below   |
| `agn`  | int       | **total** live-chat count, which may exceed `len(ag)`            |
| `agi`  | int       | index into `ag` of the chat this snapshot describes; `-1` = none |
| `pet`  | string    | desk-pet id, `[a-z0-9]`, ≤ 12 chars, e.g. `cat` — see below       |
| `au`   | int 0-1   | 1 = the PC's Claude sign-in must be redone — see "Sign-in" below  |
| `lg`   | string    | sign-in progress: `""` \| `open` \| `wait` \| `ok` \| `fail` — same section |

### Desk pet (`pet`)

A small pixel-art pet sits where the event feed used to be and mirrors the
session: working (`st=active`, typing speed follows `tps`), `wait`, `ask`,
`doze` (idle < 15 min), `sleep` (idle ≥ 15 min), `away` (offline), with
one-shot ~1.5 s reactions to events (`err`, `done`/`reply`, `compact`,
`prompt`) and a sweat-drop overlay while `h5c` or `ctxc` is tier 2. See
`documentation/desk-pet.md`.

`pet` selects the sprite set. An id the firmware does not know falls back to
`cat`. A snapshot **without** `pet` leaves the current pet unchanged (the
usual missing-key rule), so a bridge that never sends it shows whichever pet
the board last saw — `cat` on a fresh board. The firmware persists the last
id it resolved in `Preferences`, so the right pet shows at boot and while
offline. Writes happen only when the pet actually changes, not per snapshot.

### State semantics

| state      | trigger                                                       |
|------------|---------------------------------------------------------------|
| `question` | the turn ended on an `AskUserQuestion`/`ExitPlanMode` tool call — Claude is blocked on a specific answer |
| `waiting`  | assistant turn ended, no new user prompt since, **within the last 10 s** |
| `active`   | a tool call or streamed token in the last ~5 s, a turn still in progress, **or subagents still running** |
| `idle`     | 5+ min since anything happened — or a `waiting` that has gone stale |
| `offline`  | bridge can't find a live session (firmware also enters this on its own after 10 s of serial silence — see below) |

**`waiting` expires; `question` does not.** `YOUR TURN` is on screen for
exactly 10 s (`WAITING_HOLD_SECONDS`, measured from the end of the 5 s
active-recency window), then the session degrades to `idle`. A chat you have
walked away from is not news, and — the part that actually matters — an
unexpiring `waiting` outranks every working session in the selection table
below, forever. A `question` is exempt: it names something specific to
answer and keeps naming it until you answer it.

**Subagents keep their parent `active`.** A turn that ends while background
subagents are still working has not really ended — the agent is blocked on
them, not on you — so the session reports `active`, never `waiting` or
`idle`. The bridge detects this by comparing subagent transcript mtimes
against the parent's own last entry: while a subagent runs the parent is
silent, and the moment it finishes its result lands in the parent, putting
the parent back in front. A `question` is not overridden this way; being
asked something specific outranks any amount of background work.

**`question` outranks `waiting`.** Both mean "Claude is blocked on you", but a
question names something specific to answer, so it must never be hidden
behind another session that is merely at the end of its turn. This ordering
applies in two places, and both matter:

1. **Selection** — when several sessions are live, `question` > `waiting` >
   `active` > `idle` decides which one the display shows.
2. **Rendering** — the firmware's `question` face is visually louder than its
   `waiting` face (see `src/main.cpp`).

### Session roster (`ag` / `agn` / `agi`)

`ag` is one character per **live chat**, and the firmware draws it as a row
of circles. The question it answers is "how many chats have I got going, and
what is each one doing" — a second busy chat is a second green circle, whether
or not it is the one currently on screen.

| char | meaning        | trigger                                     |
|------|----------------|---------------------------------------------|
| `b`  | busy           | mid-turn, tool running, or subagents running |
| `q`  | asking         | blocked on `AskUserQuestion`/`ExitPlanMode`  |
| `w`  | waiting on you | turn ended in the last 10 s, your move       |
| `i`  | idle           | quiet, or a `waiting` that expired           |

One circle per **project**, not per transcript: reopening a chat leaves
several `.jsonl` files on disk and that is one chat to keep an eye on, not
three. Each project is represented by the same stand-in that selection uses
(`_project_representative`), so a circle can never disagree with the face
the display would show if you pinned that project.

`agi` is the index into `ag` of the chat this snapshot is describing — the
one whose `st`/`pj`/`tl` fill the readout. The firmware haloes that circle,
so the readout is always attributable to a specific chat. It is `-1` when
there is nothing to highlight (offline), and also when the chat on screen
did not survive the 12-char cap — an index the firmware cannot resolve
would silently halo the wrong circle, so the bridge sends `-1` instead.

**Ordering is urgency-grouped, then first-seen**: `question` → `busy` →
`waiting` → `idle`, stable within each group. Grouping is load-bearing
rather than cosmetic, because `ag` is capped and the firmware draws fewer
circles still (6): without it, chats that have gone quiet hold the early
slots by seniority and push the ones actually working into the `+N`
overflow, which is exactly backwards. Stability within a group is what stops
the circles swapping places under the halo every time a state changes.

`ag` is capped at 12 chars on the wire; `agn` is the true total, so
`agn - len(ag)` extra chats exist beyond what the string lists, and the
firmware appends a `+N` marker for anything past what it drew.

**Subagents have no circle of their own.** They fold into their parent's
state instead (see "State semantics" above) and stay visible through the
event feed's `a` field. Their transcripts live at
`<project>/<session-uuid>/subagents/agent-<hash>.jsonl`, each with a sibling
`.meta.json` carrying `agentType`, `description`, `model`, and — only when
the spawn named the agent — `name`. They are never display *sessions* in
their own right (see `is_subagent_transcript`).

### Ring colour tiers are sent, not derived on-device

The firmware **must not** compute ring colour from the percentage. The two
allocation rings colour by *pace* — whether usage is ahead of or behind the
rate that would exhaust the window exactly at its reset — so 90% can be
green and 20% can be red. That needs the reset timestamp, the window length,
and the current time in the user's timezone, none of which the board has.
The bridge computes it (see `documentation/requirements.md`) and sends the tier.

`ctxc` is a fixed-threshold tier (<50 ok, 50-74 warn, >=75 crit) and could in
principle be derived on-device, but it is sent for consistency so all three
rings take colour from exactly one source.

If a tier field is absent, the firmware falls back to its own
percentage-based thresholds so an older bridge still renders something
sensible.

All formatting of times is done **on the bridge** — the firmware has no
timezone or date handling and just blits the strings.

## Event object (`"t":"e"`)

Events are what makes the display something to watch rather than something
to check. They are emitted **only when something actually happened**, never
on a timer, and the firmware appends each to a small ring buffer it scrolls
in the lower half of the readout.

```json
{"t":"e","id":417,"k":"tool","a":"","x":"Bash: pio run -t upload"}
```

| key  | type   | meaning                                                          |
|------|--------|------------------------------------------------------------------|
| `t`  | string | always `"e"`                                                     |
| `id` | int    | monotonic event id, starts at 1 for a bridge run. The firmware ignores an `id` it has already seen and may use a gap to know it missed events |
| `k`  | string | kind, ≤ 7 chars — see the table below                            |
| `a`  | string | agent label: `""` for the main session, else the subagent's short name, ≤ 10 chars |
| `x`  | string | one line of ASCII text, ≤ 40 chars, already sanitized (no control chars, whitespace collapsed, truncated with `..`) |

### Event kinds

| `k`       | fires on                                        | example `x`                     |
|-----------|-------------------------------------------------|---------------------------------|
| `prompt`  | a human user message                            | `you: rerun the flash step`      |
| `tool`    | any ordinary `tool_use` block                   | `Bash: pio run -t upload`        |
| `agent`   | an `Agent`/`Task` tool call (a subagent spawns)  | `spawn firmware: Add pips`       |
| `done`    | a subagent's turn ends                          | `firmware finished`              |
| `ask`     | `AskUserQuestion` / `ExitPlanMode`              | `asks: which panel shape?`       |
| `skill`   | a `Skill` tool call                             | `skill: new-firmware`            |
| `todo`    | a `TodoWrite` call                              | `todo: wire up the event feed`   |
| `web`     | `WebSearch` / `WebFetch`                        | `web: docs.waveshare.com`        |
| `reply`   | a **main-session** turn ending with text         | `"Flashed and running."`         |
| `err`     | a `tool_result` with `is_error`                 | `Bash failed: exit 1`            |
| `model`   | the session's model changed                     | `model -> Opus 5`                |
| `compact` | context dropped sharply (a compaction)          | `context compacted`              |

The firmware colours the feed line by `k`, so an unknown kind must fall back
to a neutral colour rather than being dropped — a newer bridge adding a kind
should still show up as text.

**`reply` vs `done` for a subagent.** A subagent's turn ending satisfies both
descriptions, so the tie is broken explicitly: a **subagent** ending its turn
always emits `done` and never `reply`, regardless of whether it said
anything; only the **main session** emits `reply`. A subagent's closing
remark is addressed to the orchestrating agent, not to the person looking at
the display — what that person needs from the feed is "it finished".

### Emission rules

- **No history replay.** When the bridge adopts a transcript it replays the
  tail to rebuild state (`SessionState._rebuild_state`); events discovered
  during that replay are **suppressed**, so plugging in the board does not
  dump a hundred stale lines at it.
- **At most 4 event lines per tick**, queued and drained in order, so events
  never crowd out the snapshot line on a 115200 link. The queue is capped at
  32; on overflow the *oldest* unsent events are dropped.
- Events come from the **selected** session and its subagents only. Switching
  sessions does not replay the new one's history.

## Firmware update (`"t":"ota"`)

Not sent by the bridge. `bridge/tools/flash_ota.py` uses it to reflash the
board over this same serial link, so no BOOT button is needed. That tool
is the only thing on the port during an update (the port is exclusive).

    host  → {"t":"ota","sz":<image bytes>,"md5":"<32 hex>"}\n
    board → OTA:READY <chunk>\n          (or OTA:ERR <why>\n)
    host  → <chunk> raw image bytes      (fewer for the last chunk)
    board → OTA:ACK <total bytes so far>\n
            ... repeat until sz bytes sent ...
    board → OTA:DONE\n                   then reboots into the new image
            (or OTA:ERR verify: ...      MD5 mismatch, old image kept)

- The header is an ordinary line; once the board answers `OTA:READY`, the
  port carries raw bytes, not lines, until the transfer ends.
- **Stop-and-wait:** the host sends the next chunk only after the previous
  chunk's `ACK`. The board's USB RX queue drops bytes when it's full, rather
  than applying backpressure, so more than one chunk in flight can corrupt the
  transfer. `chunk` (2048) is sized to fit that queue (4096).
- Board replies start with `OTA:`. The host skips every other line (the
  fps debug line, boot logs). The host must hold **DTR high**: the
  firmware's TinyUSB CDC discards board output while DTR is low.
- The board gives up after 5 s with no bytes (`OTA:ERR timeout ...`). It
  aborts the update and goes back to rendering, with the running firmware
  untouched. Every `OTA:ERR` path leaves the old image as the boot image.
- While the update runs, the board shows a progress ring instead of the
  usual faces. The sim answers `OTA:ERR not supported in the sim` and
  carries on.
- Firmware that predates this type ignores it like any unknown `t`, so the
  host sees no `READY` and reports that the first OTA-capable build has to
  go over esptool.

## Sign-in (`au`, `lg`, and the board → bridge `login` request)

`au` is 1 while the bridge's usage polling needs a fresh Claude login (no
usable login, or the login has ended); `h5`/`wk` are `-1` if there has been no
data yet. A network failure, block or rate limit never sets it. Absent = 0, so
older bridges never trigger the face below.

While `au` is 1 and the link is up, the firmware shows a pulsing amber
**SIGN IN** face, and a tap (instead of toggling the event feed) writes one
line back over the same serial port:

```json
{"t":"login"}
```

This is the only board → bridge message. The bridge picks lines starting
with `{` out of the board's serial output (the rest is plain-text debug
logging, ignored) and runs `claude auth login --claudeai` in its own
console window, which opens the browser. Requests while a sign-in is in
progress are ignored; a failed one can be retried at once. When the login is
saved, the bridge polls straight away and `au` drops back to 0.

**The host must open the port with DTR high.** The board's USB CDC discards
everything it writes while DTR is low, so with it low the request never arrives.

`lg` says how a sign-in is going:

| `lg`     | meaning                                             | face                          |
|----------|-----------------------------------------------------|-------------------------------|
| `""`     | none in progress                                    | `SIGN IN` / tap to sign in    |
| `"open"` | request heard, starting the CLI; lasts at least 1.5 s | `SIGN IN` / opening browser |
| `"wait"` | the CLI is running and waiting for the browser      | `SIGN IN` / finish in browser |
| `"ok"`   | signed in; sent for 5 s                             | `SIGNED IN`, even if `au` is 0 |
| `"fail"` | didn't start, didn't finish, or timed out           | `FAILED` / tap to retry       |

Every attempt passes through `open`, even one that fails instantly, because
that is how the firmware knows its tap was heard. From the tap until then it
shows `ASKING YOUR PC...`, and after 5 s without an answer `NO REPLY`. So the
board never claims a browser opened unless the bridge said so.

`lg` is optional. Unlike other keys, a snapshot without it means `""`, not
"unchanged", so an older bridge taking over doesn't leave stale text up. Older
firmware ignores the key.

## Link timeout

The firmware tracks `millis()` of the last well-formed line **of any type**.
**No line for 10 s ⇒ render the offline face**, regardless of the last `st`
received, and show the last-known ring fills ghosted to gray rather than
zeroing them. The "last seen" text is derived from that same timestamp
on-device.

## Simulator

The same byte stream drives the simulator, so `src/main.cpp` compiles
unmodified for both. `sim/` accepts:

- `--serial-in <file>` — timestamped script, `<ms> <line>` per row, replayed
  against the virtual clock. Deterministic; this is the regression-test path.
- `--serial-tail <file>` — poll a file for appended lines in realtime, so the
  real bridge (`--out <file>`) drives the desktop sim end-to-end with no
  board attached.
