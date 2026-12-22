#!/usr/bin/env python3
"""check_protocol.py -- conformance checker for the bridge -> board wire
protocol documented in usage-display/PROTOCOL.md.

Validates either:
  * a JSONL feed file: one snapshot object per '\\n'-terminated line (the
    format --out/--stdout produce, and what the sim's --serial-tail reads), or
  * a --serial-in script file: '<ms> <payload>' per line (what the bridge's
    --script produces, and what the sim's --serial-in replays).

against everything PROTOCOL.md actually commits to:
  1. Framing -- ASCII only, <=512 bytes per line (including the trailing
     newline), each line a single complete JSON object starting with '{'.
  2. Schema -- no keys beyond the documented set (snapshot and event lines
     have separate key sets); every documented snapshot key is emitted at
     least once somewhere in the file (the bridge under test always sends a
     full snapshot, so this is a meaningful check even though PROTOCOL.md
     itself tolerates a missing-key subset per line).
  3. Snapshot (t=="u") value domains -- st in
     {question,waiting,active,idle,offline}; ctx is an int in 0..100 (no -1
     allowed); h5/wk are an int in 0..100 OR exactly -1; wkc/h5c/ctxc are an
     int in 0..2 (ring-colour tier: 0=ok 1=warn 2=crit); md/pj/tl/h5r/wkr/pet
     respect their documented max character lengths; ag is a string of only
     b/q/w/i/d chars, <=12 of them; agn is an int >= len(ag); ta/tps/idle/seq
     are ints, and ta/tps/idle are never negative; seq never decreases.
  4. Event (t=="e") value domains -- id is a positive int, strictly
     increasing and never reused across the file; k is a non-empty string,
     <=7 chars; a is a string, <=10 chars; x is ASCII, <=40 chars, and free
     of backticks/control characters (the sanitized-text rule).
  5. For script files: the ms column parses as a non-negative integer and is
     non-decreasing line over line; each payload is independently run through
     checks 1-4; state coverage across the file is reported, and (unless
     --require-states none) all five states are required to appear.

This is meant to be run again and again as a regression tool, not just once
by hand -- it takes any feed file and exits non-zero on the first sign of
drift from PROTOCOL.md.

Usage:
  python check_protocol.py FEED_FILE
  python check_protocol.py FEED_FILE --format script
  python check_protocol.py FEED_FILE --require-states none
  python check_protocol.py FEED_FILE -q          # summary only, no per-line detail

Exit status: 0 if no violations, 1 otherwise (including a file that can't be
read or parsed at all).
"""
from __future__ import annotations

import argparse
import json
import sys

DOCUMENTED_KEYS = {
    "t", "st", "md", "pj", "tl", "ta", "tps", "ctx", "h5", "wk", "h5r", "wkr", "idle", "seq",
    "wkc", "h5c", "ctxc", "ag", "agn", "agi", "pet", "au", "lg",
}
# Documented but not required to appear for the coverage check below: a feed
# from a bridge that was never told which pet to show omits `pet` entirely,
# and the firmware then keeps its persisted/default pet.
# `au` (sign-in needed) and `lg` (sign-in progress) are newer than most
# recorded feeds, so they're optional too.
OPTIONAL_SNAPSHOT_KEYS = {"pet", "au", "lg"}
VALID_LOGIN_STAGES = {"", "open", "wait", "ok", "fail"}
STRING_MAX = {"md": 15, "pj": 20, "tl": 15, "h5r": 12, "wkr": 12, "pet": 12}
VALID_STATES = {"question", "waiting", "active", "idle", "offline"}
TIER_KEYS = ("wkc", "h5c", "ctxc")
MAX_LINE_BYTES = 512
AGENT_ROSTER_CAP = 12
# One char per live session. `d` ("done") was a subagent-only char and went
# away with the subagent pips -- a session is never "done", it's idle.
ROSTER_CHARS = set("bqwi")

EVENT_DOCUMENTED_KEYS = {"t", "id", "k", "a", "x"}
EVENT_KIND_MAXLEN = 7
EVENT_AGENT_MAXLEN = 10
EVENT_TEXT_MAXLEN = 40
# Known event kinds, per PROTOCOL.md's "Event kinds" table -- an unknown kind
# is NOT a violation (the firmware must tolerate a newer bridge adding one),
# just tracked separately in the summary so it's visible.
KNOWN_EVENT_KINDS = {
    "prompt", "tool", "agent", "done", "ask", "skill", "todo", "web", "reply", "err", "model", "compact",
}


class Violation:
    __slots__ = ("line_no", "key", "observed", "expected")

    def __init__(self, line_no, key, observed, expected):
        self.line_no = line_no
        self.key = key
        self.observed = observed
        self.expected = expected

    def __str__(self):
        return f"line {self.line_no}: [{self.key}] observed={self.observed!r}  expected: {self.expected}"


class Stats:
    def __init__(self):
        self.lines_checked = 0
        self.max_line_bytes = 0
        self.max_line_text = ""
        self.keys_seen = set()
        self.states_seen = set()
        self.ctx_range = None
        self.h5_range = None
        self.wk_range = None
        self.tiers_seen = {k: set() for k in TIER_KEYS}
        self.agn_max = None
        self.events_checked = 0
        self.event_kinds_seen = set()
        self.event_agents_seen = set()

    def note_line(self, raw_text: str, nbytes: int):
        self.lines_checked += 1
        if nbytes > self.max_line_bytes:
            self.max_line_bytes = nbytes
            self.max_line_text = raw_text

    def note_obj(self, obj: dict):
        if "st" in obj and isinstance(obj["st"], str):
            self.states_seen.add(obj["st"])
        for k in TIER_KEYS:
            v = obj.get(k)
            if _is_int(v):
                self.tiers_seen[k].add(v)
        for field, attr in (("ctx", "ctx_range"), ("h5", "h5_range"), ("wk", "wk_range")):
            v = obj.get(field)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:  # exclude the -1 sentinel from the range
                cur = getattr(self, attr)
                lo, hi = (v, v) if cur is None else (min(cur[0], v), max(cur[1], v))
                setattr(self, attr, (lo, hi))
        agn = obj.get("agn")
        if _is_int(agn):
            self.agn_max = agn if self.agn_max is None else max(self.agn_max, agn)

    def note_event(self, obj: dict):
        self.events_checked += 1
        k = obj.get("k")
        if isinstance(k, str):
            self.event_kinds_seen.add(k)
        a = obj.get("a")
        if isinstance(a, str) and a:
            self.event_agents_seen.add(a)


# ---------------------------------------------------------------------------
# Per-line checks
# ---------------------------------------------------------------------------

def check_framing(line_no: int, raw_line: bytes, violations: list, stats: Stats):
    """raw_line is one line's exact bytes, trailing '\\n' NOT included (the
    +1 below accounts for it, per PROTOCOL.md's "<= 512 bytes" framing rule
    which is about the wire bytes, newline included). Returns the parsed
    dict, or None if framing/JSON failed outright (nothing further to check
    for this line in that case)."""
    try:
        text = raw_line.decode("ascii")
    except UnicodeDecodeError:
        violations.append(Violation(line_no, "framing/ascii", raw_line[:60], "ASCII only"))
        return None

    nbytes = len(raw_line) + 1  # +1 for the '\n' the wire format requires
    stats.note_line(text, nbytes)
    if nbytes > MAX_LINE_BYTES:
        violations.append(Violation(line_no, "framing/length", f"{nbytes} bytes", f"<= {MAX_LINE_BYTES} bytes (incl. newline)"))

    if not text.startswith("{"):
        # Not a violation on its own -- PROTOCOL.md explicitly allows
        # non-'{'-leading lines as comments/boot noise the firmware ignores.
        return None

    try:
        obj = json.loads(text)
    except json.JSONDecodeError as e:
        violations.append(Violation(line_no, "framing/json", str(e), "a single valid JSON object"))
        return None
    if not isinstance(obj, dict):
        violations.append(Violation(line_no, "framing/json-type", type(obj).__name__, "a JSON object"))
        return None
    return obj


def check_schema(line_no: int, obj: dict, violations: list, stats: Stats):
    for k in obj.keys():
        stats.keys_seen.add(k)
        if k not in DOCUMENTED_KEYS:
            violations.append(Violation(line_no, k, obj[k], "not a key PROTOCOL.md documents"))


def check_values(line_no: int, obj: dict, violations: list, seq_state: dict):
    if "t" in obj and obj["t"] != "u":
        violations.append(Violation(line_no, "t", obj["t"], '"u"'))

    if "st" in obj and obj["st"] not in VALID_STATES:
        violations.append(Violation(line_no, "st", obj["st"], f"one of {sorted(VALID_STATES)}"))

    for k, maxlen in STRING_MAX.items():
        if k not in obj:
            continue
        v = obj[k]
        if not isinstance(v, str):
            violations.append(Violation(line_no, k, v, "a string"))
        elif len(v) > maxlen:
            violations.append(Violation(line_no, k, f"{v!r} ({len(v)} chars)", f"<= {maxlen} chars"))

    if "ctx" in obj:
        v = obj["ctx"]
        if not _is_int(v) or not (0 <= v <= 100):
            violations.append(Violation(line_no, "ctx", v, "int in 0..100 (no -1 sentinel for ctx)"))

    for k in ("h5", "wk"):
        if k not in obj:
            continue
        v = obj[k]
        if not _is_int(v) or not (v == -1 or 0 <= v <= 100):
            violations.append(Violation(line_no, k, v, "int in 0..100, or exactly -1"))

    for k in TIER_KEYS:
        if k not in obj:
            continue
        v = obj[k]
        if not _is_int(v) or not (0 <= v <= 2):
            violations.append(Violation(line_no, k, v, "int in 0..2 (0=ok 1=warn 2=crit)"))
    if "au" in obj and (not _is_int(obj["au"]) or obj["au"] not in (0, 1)):
        violations.append(Violation(line_no, "au", obj["au"], "int 0 or 1 (1 = Claude sign-in needed)"))
    if "lg" in obj and obj["lg"] not in VALID_LOGIN_STAGES:
        violations.append(Violation(line_no, "lg", obj["lg"], f"one of {sorted(VALID_LOGIN_STAGES)}"))

    for k in ("ta", "tps", "idle"):
        if k not in obj:
            continue
        v = obj[k]
        if not _is_int(v):
            violations.append(Violation(line_no, k, v, "an int"))
        elif v < 0:
            violations.append(Violation(line_no, k, v, ">= 0"))

    if "seq" in obj:
        v = obj["seq"]
        if not _is_int(v):
            violations.append(Violation(line_no, "seq", v, "an int"))
        else:
            if "prev" in seq_state and v < seq_state["prev"]:
                violations.append(Violation(line_no, "seq", v, f">= previous seq {seq_state['prev']} (must be monotonic)"))
            seq_state["prev"] = v

    if "ag" in obj:
        v = obj["ag"]
        if not isinstance(v, str):
            violations.append(Violation(line_no, "ag", v, "a string"))
        else:
            if len(v) > AGENT_ROSTER_CAP:
                violations.append(Violation(line_no, "ag", f"{v!r} ({len(v)} chars)", f"<= {AGENT_ROSTER_CAP} chars"))
            bad = sorted(set(v) - ROSTER_CHARS)
            if bad:
                violations.append(Violation(line_no, "ag", v, f"chars restricted to {sorted(ROSTER_CHARS)} (saw {bad})"))

    if "agn" in obj:
        v = obj["agn"]
        if not _is_int(v) or v < 0:
            violations.append(Violation(line_no, "agn", v, ">= 0 int"))
        elif isinstance(obj.get("ag"), str) and v < len(obj["ag"]):
            violations.append(Violation(line_no, "agn", v, f">= len(ag) ({len(obj['ag'])})"))

    if "agi" in obj:
        v = obj["agi"]
        ag = obj.get("ag")
        if not _is_int(v) or v < -1:
            violations.append(Violation(line_no, "agi", v, "-1 or a >= 0 int"))
        elif v >= 0 and isinstance(ag, str) and v >= len(ag):
            # An index the firmware can't resolve is worse than no
            # highlight: it would silently halo nothing at all.
            violations.append(Violation(line_no, "agi", v, f"-1, or an index into ag (len {len(ag)})"))


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_ascii(s: str) -> bool:
    try:
        s.encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


# ---------------------------------------------------------------------------
# Event (t=="e") checks
# ---------------------------------------------------------------------------

def check_event_schema(line_no: int, obj: dict, violations: list, stats: Stats):
    for k in obj.keys():
        stats.keys_seen.add(k)
        if k not in EVENT_DOCUMENTED_KEYS:
            violations.append(Violation(line_no, k, obj[k], "not a key PROTOCOL.md documents for an event"))


def check_event_values(line_no: int, obj: dict, violations: list, event_state: dict):
    if "t" in obj and obj["t"] != "e":
        violations.append(Violation(line_no, "t", obj["t"], '"e"'))

    if "id" in obj:
        v = obj["id"]
        if not _is_int(v) or v < 1:
            violations.append(Violation(line_no, "id", v, "a positive int"))
        else:
            if "prev" in event_state and v <= event_state["prev"]:
                violations.append(Violation(line_no, "id", v, f"> previous event id {event_state['prev']} (monotonic, never reused)"))
            event_state["prev"] = v

    if "k" in obj:
        v = obj["k"]
        if not isinstance(v, str) or not v:
            violations.append(Violation(line_no, "k", v, "a non-empty string"))
        elif len(v) > EVENT_KIND_MAXLEN:
            violations.append(Violation(line_no, "k", f"{v!r} ({len(v)} chars)", f"<= {EVENT_KIND_MAXLEN} chars"))
        # An unknown kind is not itself a violation -- PROTOCOL.md requires
        # the firmware to tolerate a newer bridge adding one; see KNOWN_EVENT_KINDS.

    if "a" in obj:
        v = obj["a"]
        if not isinstance(v, str):
            violations.append(Violation(line_no, "a", v, "a string"))
        elif len(v) > EVENT_AGENT_MAXLEN:
            violations.append(Violation(line_no, "a", f"{v!r} ({len(v)} chars)", f"<= {EVENT_AGENT_MAXLEN} chars"))

    if "x" in obj:
        v = obj["x"]
        if not isinstance(v, str):
            violations.append(Violation(line_no, "x", v, "a string"))
        else:
            if not _is_ascii(v):
                violations.append(Violation(line_no, "x", v, "ASCII only"))
            if len(v) > EVENT_TEXT_MAXLEN:
                violations.append(Violation(line_no, "x", f"{v!r} ({len(v)} chars)", f"<= {EVENT_TEXT_MAXLEN} chars"))
            if "`" in v or any(ord(c) < 0x20 for c in v):
                violations.append(Violation(line_no, "x", v, "no backticks/control chars (sanitized text)"))


# ---------------------------------------------------------------------------
# File-level drivers
# ---------------------------------------------------------------------------

def check_jsonl_line(line_no: int, raw_line: bytes, violations: list, stats: Stats, seq_state: dict, event_state: dict):
    obj = check_framing(line_no, raw_line, violations, stats)
    if obj is None:
        return
    if obj.get("t") == "e":
        check_event_schema(line_no, obj, violations, stats)
        check_event_values(line_no, obj, violations, event_state)
        stats.note_event(obj)
    else:
        check_schema(line_no, obj, violations, stats)
        check_values(line_no, obj, violations, seq_state)
        stats.note_obj(obj)


def run_jsonl(path: str, violations: list, stats: Stats) -> None:
    seq_state = {}
    event_state = {}
    with open(path, "rb") as f:
        for line_no, raw in enumerate(f.read().split(b"\n"), start=1):
            if raw == b"" and line_no == 1:
                continue  # tolerate a leading blank (shouldn't happen, but harmless)
            if raw == b"":
                continue  # trailing blank line from the final '\n' -- not a real line
            check_jsonl_line(line_no, raw, violations, stats, seq_state, event_state)


def run_script(path: str, violations: list, stats: Stats) -> None:
    seq_state = {}
    event_state = {}
    prev_ms = None
    with open(path, "rb") as f:
        for line_no, raw in enumerate(f.read().split(b"\n"), start=1):
            if raw == b"":
                continue
            try:
                text = raw.decode("ascii")
            except UnicodeDecodeError:
                violations.append(Violation(line_no, "script/ascii", raw[:60], "ASCII only"))
                continue
            stripped = text.lstrip()
            if not stripped or stripped.startswith("#"):
                continue  # blank/comment line, per the sim's --serial-in format
            sp = text.find(" ")
            if sp <= 0:
                violations.append(Violation(line_no, "script/format", text[:60], "'<ms> <payload>'"))
                continue
            ms_text, payload = text[:sp], text[sp + 1:]
            if not ms_text.isdigit():
                violations.append(Violation(line_no, "script/ms", ms_text, "a non-negative integer"))
                continue
            ms = int(ms_text)
            if prev_ms is not None and ms < prev_ms:
                violations.append(Violation(line_no, "script/ms", ms, f">= previous ms {prev_ms} (must be non-decreasing)"))
            prev_ms = ms
            # The payload is exactly what would be one line of the JSONL feed
            # (minus its own trailing newline) -- run it through the same
            # per-line checks.
            check_jsonl_line(line_no, payload.encode("ascii", errors="replace"), violations, stats, seq_state, event_state)


def detect_format(path: str) -> str:
    with open(path, "r", encoding="ascii", errors="replace") as f:
        for raw in f:
            s = raw.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("{"):
                return "jsonl"
            head = s.split(" ", 1)[0]
            if head.isdigit():
                return "script"
            break
    return "jsonl"  # default guess if the file is empty/inconclusive


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file", help="JSONL feed file, or a --serial-in script file")
    p.add_argument("--format", choices=["auto", "jsonl", "script"], default="auto",
                    help="input format (default: auto-detect from the first non-comment line)")
    p.add_argument("--require-states", default="question,waiting,active,idle,offline",
                    help="comma-separated states that must all appear at least once, "
                         "or 'none' to disable this check (default: all five)")
    p.add_argument("-q", "--quiet", action="store_true", help="print only the summary, not each violation")
    args = p.parse_args(argv)

    fmt = args.format
    if fmt == "auto":
        try:
            fmt = detect_format(args.file)
        except OSError as e:
            print(f"error: cannot read {args.file}: {e}", file=sys.stderr)
            return 1

    violations: list[Violation] = []
    stats = Stats()
    try:
        if fmt == "jsonl":
            run_jsonl(args.file, violations, stats)
        else:
            run_script(args.file, violations, stats)
    except OSError as e:
        print(f"error: cannot read {args.file}: {e}", file=sys.stderr)
        return 1

    if args.require_states.strip().lower() != "none":
        required = {s.strip() for s in args.require_states.split(",") if s.strip()}
        missing = required - stats.states_seen
        if missing:
            violations.append(Violation("(file)", "st coverage", sorted(stats.states_seen), f"all of {sorted(required)}"))

    missing_keys = DOCUMENTED_KEYS - OPTIONAL_SNAPSHOT_KEYS - stats.keys_seen
    if missing_keys:
        violations.append(Violation("(file)", "schema coverage", sorted(stats.keys_seen), f"every documented snapshot key emitted at least once; never saw {sorted(missing_keys)}"))

    if stats.events_checked and (EVENT_DOCUMENTED_KEYS - stats.keys_seen):
        missing_event_keys = EVENT_DOCUMENTED_KEYS - stats.keys_seen
        violations.append(Violation("(file)", "event schema coverage", sorted(stats.keys_seen), f"every documented event key emitted at least once; never saw {sorted(missing_event_keys)}"))

    if not args.quiet:
        for v in violations:
            print(v)

    print("---")
    print(f"format:            {fmt}")
    print(f"lines checked:     {stats.lines_checked}")
    print(f"max line length:   {stats.max_line_bytes} bytes (limit {MAX_LINE_BYTES})")
    if stats.max_line_bytes:
        shown = stats.max_line_text if len(stats.max_line_text) <= 200 else stats.max_line_text[:200] + "..."
        print(f"  longest line:    {shown}")
    print(f"keys seen:         {sorted(stats.keys_seen)}")
    print(f"states seen:       {sorted(stats.states_seen)}")
    for label, rng in (("ctx", stats.ctx_range), ("h5", stats.h5_range), ("wk", stats.wk_range)):
        print(f"{label} range:{'':10}{rng if rng else '(none observed)'}")
    for k in TIER_KEYS:
        seen = stats.tiers_seen[k]
        print(f"{k} tiers seen:{'':6}{sorted(seen) if seen else '(none observed)'}")
    print(f"agn max seen:      {stats.agn_max if stats.agn_max is not None else '(none observed)'}")
    print(f"events checked:    {stats.events_checked}")
    if stats.events_checked:
        unknown_kinds = stats.event_kinds_seen - KNOWN_EVENT_KINDS
        print(f"event kinds seen:  {sorted(stats.event_kinds_seen)}" + (f"  (unknown: {sorted(unknown_kinds)})" if unknown_kinds else ""))
        print(f"event agents seen: {sorted(stats.event_agents_seen) if stats.event_agents_seen else '(none -- main session only)'}")
    print(f"violations:        {len(violations)}")

    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
