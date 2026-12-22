#!/usr/bin/env python3
"""claude_usage_bridge.py -- host-side bridge for the Claude Code hardware
usage display.

Gathers Claude Code usage state on this PC (the live session transcript
under ~/.claude/projects/, plus the OAuth plan-limits endpoint) and emits it
as newline-delimited JSON snapshots matching the wire format documented in
usage-display/PROTOCOL.md -- one line per tick (~250ms default), a
full snapshot every time, never a delta.

Standard library only, except `pyserial`, which is imported lazily and only
needed for --port. See bridge/README.md for usage examples.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Protocol constants (see ../usage-display/PROTOCOL.md)
# ---------------------------------------------------------------------------

MAX_LINE_BYTES = 512
FIELD_MAX = {"md": 15, "pj": 20, "tl": 15, "h5r": 12, "wkr": 12, "ag": 12, "pet": 12, "lg": 4}

# Desk-pet ids the firmware ships art for (see usage-display/documentation/
# desk-pet.md). The `pet` snapshot key carries one of these; the firmware
# treats an unknown id as the default, so this list is the only place the
# bridge needs to learn about a new pet.
PET_IDS = ("cat", "crab", "robot", "blob")
PET_DEFAULT = "cat"

USAGE_INTERVAL_DEFAULT = 300.0  # 5 minutes
USAGE_INTERVAL_MIN = 60.0       # never poll faster than this, even if asked
USAGE_BACKOFF_MAX = 1800.0      # cap backoff at 30 minutes

# OAuth token refresh: the same endpoint, client id and JSON body Claude Code
# uses (CLI 2.1.302). Access tokens last about 8 hours, so a login nobody
# refreshes stops working the same day.
OAUTH_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
# Sent with every refresh. Cloudflare sits in front of the token endpoint and
# refuses urllib's default "Python-urllib/3.x" with a 403 "error code: 1010"
# before the request reaches the OAuth server; any honest app name gets through.
BRIDGE_USER_AGENT = "ClauDesk-bridge/1.0"
TOKEN_REFRESH_MARGIN_SECONDS = 300.0  # refresh this long before expiresAt

# ClauDesk's own Claude login. Refresh tokens are single use, so two programs
# renewing one login sign each other out: the bridge renews only the login in
# this directory, and reads Claude Code's own one (SHARED_CREDENTIALS_PATH)
# without ever refreshing or writing it. See UsagePoller and resolve_login().
CREDENTIALS_FILENAME = ".credentials.json"
CLAUDE_CODE_CONFIG_DIR = Path.home() / ".claude"
CLAUDESK_CONFIG_DIR = Path.home() / ".claude-claudesk"
SHARED_CREDENTIALS_PATH = CLAUDE_CODE_CONFIG_DIR / CREDENTIALS_FILENAME

# UsagePoller.problem: needing a sign-in is reported at once -- it never fixes
# itself. Anything else (network, 403 block, 429, 5xx) only after it has
# persisted this long.
USAGE_PROBLEM_GRACE_SECONDS = 1800.0

ACTIVE_RECENCY_SECONDS = 5.0
IDLE_AFTER_SECONDS = 300.0      # 5 minutes

# How long "your turn" stays "your turn". A chat you've stopped replying to
# is not something the display should keep shouting about, and -- more
# importantly -- it must stop outranking chats that are actually doing
# something (see _project_representative's rank table). After this much
# quiet, a waiting session degrades to idle. Measured from the end of the
# ACTIVE_RECENCY_SECONDS grace window, so this is exactly how many seconds
# the YOUR TURN face is on screen. `question` deliberately does NOT expire:
# it names something specific to answer, and it keeps naming it until you do.
WAITING_HOLD_SECONDS = 10.0

TOOL_NAMES_FAKE = [
    "Bash", "Edit", "Read", "Write", "Grep", "Glob", "WebSearch", "WebFetch", "Task",
]
MODEL_BADGES_FAKE = ["Sonnet 5", "Opus 5", "Haiku 4.5"]

# Tool calls that can ONLY ever be resolved by a human answering, never by
# the agent loop on its own -- unlike every other tool_use (Bash, Edit, ...),
# which normally gets a tool_result within moments with no human involved.
# See the stop_reason handling in SessionState._consume_entry(): a
# stop_reason=="tool_use" turn ending on one of these must read as
# "question" (PROTOCOL.md), not "mid-turn, quiet a while".
HUMAN_INPUT_TOOLS = frozenset({"AskUserQuestion", "ExitPlanMode"})

# Session roster (ag/agn/agi) -- see PROTOCOL.md's "Session roster" section.
# One char per live PROJECT, not per subagent: the row of circles answers
# "how many chats have I got going, and what is each one doing", and `agi`
# says which of them is the one currently on screen. Subagents fold into
# their parent session's state instead of getting circles of their own (see
# SessionState.refresh_subagent_busy).
AGENT_MAX_AGE_DEFAULT = 300.0  # a subagent untouched this long stops counting as running
AGENT_ROSTER_CAP = 12          # `ag` is capped at this many chars on the wire

# Roster ordering: a running chat must never be pushed into the `+N`
# overflow by chats that have gone quiet, so the row is grouped by urgency
# and only then by first-seen order (see MultiSessionTracker.session_roster).
ROSTER_RANK = {"question": 0, "active": 1, "waiting": 2, "idle": 3}

# Event stream (t":"e") -- see PROTOCOL.md's "Event object" section.
EVENT_QUEUE_MAXLEN = 32
EVENTS_PER_TICK = 4
EVENT_TEXT_MAXLEN = 40
EVENT_KIND_MAXLEN = 7
EVENT_AGENT_MAXLEN = 10
CONTEXT_COMPACT_DROP_PCT = 25.0  # a ctx% drop bigger than this reads as a compaction


def eprint(*a, **k):
    print(*a, file=sys.stderr, **k)
    sys.stderr.flush()


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def truncate(s, maxlen: int) -> str:
    if s is None:
        return ""
    s = str(s)
    return s if len(s) <= maxlen else s[:maxlen]


def clamp_pct(x) -> int:
    try:
        return max(0, min(100, int(round(float(x)))))
    except (TypeError, ValueError):
        return 0


def clamp_tier(x) -> int:
    try:
        return max(0, min(2, int(x)))
    except (TypeError, ValueError):
        return 0


def clamp_roster_index(x, ag: str) -> int:
    """`agi` must always address a char the firmware actually received, so
    it is validated against the TRUNCATED `ag` rather than the full roster:
    with more live projects than the 12-char wire cap, the on-screen session
    can genuinely be one the board was never told about, and -1 ("nothing to
    highlight") is the honest answer there."""
    try:
        i = int(x)
    except (TypeError, ValueError):
        return -1
    return i if 0 <= i < len(ag or "") else -1


def fmt_clock_time(dt: datetime) -> str:
    """'3:45pm' -- cross-platform, avoids strftime's non-portable
    no-leading-zero flags (%-I is POSIX-only, %#I is Windows-only)."""
    hour = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    return f"{hour}:{dt.minute:02d}{ampm}"


def fmt_reset(dt_local: datetime, now_local: datetime) -> str:
    """'3:45pm' if the reset lands today (local), else 'Thu 8:00pm'."""
    if dt_local.date() == now_local.date():
        return fmt_clock_time(dt_local)
    return f"{dt_local.strftime('%a')} {fmt_clock_time(dt_local)}"


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        s2 = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# Ring colour tiers (wkc/h5c/ctxc) -- see requirements.md's "Ring colour =
# pace, not magnitude" and PROTOCOL.md's tier table. 0=ok/green,
# 1=warn/amber, 2=crit/red. Computed on the bridge, never on the board --
# the firmware has no timezone/date handling, same rule as h5r/wkr.
# ---------------------------------------------------------------------------

FIVE_HOUR_WINDOW_SECONDS = 5 * 3600.0
SEVEN_DAY_WINDOW_SECONDS = 7 * 24 * 3600.0

PACE_FLOOR_PCT = 5.0     # below this, "ahead of pace" is meaningless -- always ok
PACE_CEILING_PCT = 99.0  # at/above this, the window's effectively gone -- always crit
PACE_WARN_RATIO = 1.25   # actual/expected above this is crit, not just warn


def pace_tier(actual_pct, resets_at: Optional[datetime], window_seconds: float, now_utc: datetime) -> int:
    """Ring-colour tier (0/1/2) from the pace formula: are you ahead of or
    behind the burn rate that would exhaust the window exactly at its
    reset? 90% used with an hour left is 0 (paced it right); 20% used ten
    minutes in is 2 (will run dry well before reset).

        elapsed_frac = 1 - (time_until_reset / window_seconds)
        expected_pct = elapsed_frac * 100
        ratio        = actual_pct / expected_pct

    Guards, in order:
      - actual_pct unknown (None, or the -1 sentinel) or no resets_at to
        pace against -> 0. Colouring a ring red because the OAuth endpoint
        was unreachable would look like a usage crisis when it's actually a
        network problem -- exactly the kind of misleading reading this
        field exists to avoid.
      - actual_pct < PACE_FLOOR_PCT -> always 0: "300% of pace" at 2% used
        says nothing.
      - actual_pct >= PACE_CEILING_PCT -> always 2: the window is
        effectively gone: pace no longer helps.
      - time_until_reset is clamped to [0, window_seconds] before use, so
        clock skew, or a cached reset time from a window that already
        rolled over (time_until_reset negative or > window_seconds), never
        produces a garbage ratio -- clamped to 0 reads as "window just
        ended" (elapsed_frac=1, expected=100%); clamped to window_seconds
        reads as "window just started" (elapsed_frac=0, expected=0%, see
        below).
      - expected_pct == 0 (elapsed_frac == 0, i.e. time_until_reset landed
        exactly on window_seconds after clamping) would divide by zero;
        guarded explicitly. Since actual_pct already cleared the floor
        guard above to reach this point, having used >= 5% of a window
        that (per the clamped clock) has barely started is itself
        meaningfully ahead of pace -> 2, not a crash.
    """
    if actual_pct is None or actual_pct < 0 or resets_at is None:
        return 0
    if actual_pct < PACE_FLOOR_PCT:
        return 0
    if actual_pct >= PACE_CEILING_PCT:
        return 2

    time_until_reset = (resets_at - now_utc).total_seconds()
    time_until_reset = max(0.0, min(window_seconds, time_until_reset))
    elapsed_frac = 1.0 - (time_until_reset / window_seconds)
    expected_pct = elapsed_frac * 100.0
    if expected_pct <= 0.0:
        return 2

    ratio = actual_pct / expected_pct
    if ratio <= 1.0:
        return 0
    if ratio <= PACE_WARN_RATIO:
        return 1
    return 2


def context_tier(ctx_pct) -> int:
    """ctxc: fixed-threshold, not pace-based -- the context window has no
    reset clock (it clears on compaction), so pace is undefined. <50 ok,
    50-74 warn, >=75 crit."""
    try:
        v = float(ctx_pct)
    except (TypeError, ValueError):
        return 0
    if v < 50:
        return 0
    if v < 75:
        return 1
    return 2


# Per-model context windows, transcribed from Claude Code's own model
# capability table (the `context: {window, native_1m, ...}` records inside
# the CLI binary; `claude.exe` on this machine, v2.1.239, re-checked against
# v2.1.302 for the 5.x point releases). That table is the
# authority the CLI itself uses to compute ctx% -- its rule, reproduced
# here, is: an explicit '[1m]' suffix -> 1M; else the model's own
# `context.window`, which for the `native_1m` models is already 1M with no
# suffix involved.
#
# Getting this from the model id matters because a transcript NEVER records
# the window size anywhere (checked every entry type, every key, of a real
# session), and resolve_context_limit()'s observation-based correction can
# only fire once a session passes 200k -- so a 1M session sitting below that
# reported ~5x its true ctx% for its whole life. That was the "Sonnet 5
# session reads 46% when /context says 9%" bug.
MODEL_CONTEXT_WINDOWS = {
    "claude-3-5-haiku": 200_000,
    "claude-3-5-sonnet": 200_000,
    "claude-3-7-sonnet": 200_000,
    "claude-haiku-4-5": 200_000,
    "claude-sonnet-4-0": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-sonnet-4-6": 200_000,
    "claude-sonnet-5": 1_000_000,
    "claude-opus-4-0": 200_000,
    "claude-opus-4-1": 200_000,
    "claude-opus-4-5": 200_000,
    "claude-opus-4-6": 200_000,
    "claude-opus-4-7": 1_000_000,
    "claude-opus-4-8": 1_000_000,
    "claude-opus-5": 1_000_000,
    "claude-opus-5-5": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-haiku-5-5": 1_000_000,
    "claude-fable-5": 1_000_000,
    "claude-fable-5-1": 1_000_000,
    "claude-mythos-5": 1_000_000,
}

# Provider id prefixes that still denote the same first-party model, e.g.
# 'us.anthropic.claude-sonnet-5' (Bedrock). A '<vendor>/<model>' id
# (OpenRouter-style) is deliberately NOT unwrapped -- see below.
_MODEL_ID_PREFIXES = ("us.anthropic.", "eu.anthropic.", "apac.anthropic.", "anthropic.")


def canonical_model_id(model_id: str) -> str:
    """Strip a '[1m]' suffix, a provider prefix, and a trailing date stamp,
    leaving the bare id used as a MODEL_CONTEXT_WINDOWS key (e.g.
    'us.anthropic.claude-haiku-4-5-20251001' -> 'claude-haiku-4-5')."""
    base = model_id.strip().lower().replace("[1m]", "")
    for prefix in _MODEL_ID_PREFIXES:
        if base.startswith(prefix):
            base = base[len(prefix):]
            break
    return re.sub(r"-\d{8}$", "", base)


def context_limit_for_model(model_id: Optional[str]) -> int:
    """Starting limit from the model id alone. An explicit '[1m]' suffix
    wins; otherwise the model's own window from MODEL_CONTEXT_WINDOWS.

    A '<vendor>/<model>' id (an OpenRouter-style route, e.g.
    'anthropic/claude-fable-5') is NOT looked up: a third-party route to a
    natively-1M model doesn't necessarily carry the 1M window, so it stays
    on the 200k default and lets resolve_context_limit() correct upward from
    what the session actually uses. Same for any unknown id.

    Family fallback: a point release this table doesn't list yet (e.g. a
    future 'claude-opus-5-6') inherits its family's window by dropping one
    trailing minor-version segment ('claude-opus-5'). Missing point releases
    were the "5.5/5.1 sessions read 5x too high" bug -- every one of them
    fell through to 200k. Only one segment is dropped: 'claude-opus-4-9' must
    not inherit from a bare 'claude-opus-4' (4.x windows differ by release),
    and there is no such key anyway, so it stays on 200k."""
    if not model_id:
        return 200_000
    if "[1m]" in model_id.lower():
        return 1_000_000
    if "/" in model_id:
        return 200_000
    canonical = canonical_model_id(model_id)
    if canonical in MODEL_CONTEXT_WINDOWS:
        return MODEL_CONTEXT_WINDOWS[canonical]
    family = re.sub(r"-\d+$", "", canonical)
    return MODEL_CONTEXT_WINDOWS.get(family, 200_000)


# Real, sanctioned context-window sizes -- ascending. resolve_context_limit()
# only ever lands on one of these; it never invents a limit from an
# observed total, however large. 1,000,000 is the largest known tier as of
# this writing; a usage total exceeding even that is a detection bug (or a
# tier this bridge doesn't know about yet), not a real state -- see the
# warning in SessionState._consume_entry().
CONTEXT_LIMIT_TIERS = (200_000, 1_000_000)


def resolve_context_limit(current_limit: int, observed_total: int) -> tuple:
    """(new_limit, exceeded_known_tiers). Self-correcting, per PROTOCOL.md's
    "smallest known limit that actually fits" rule -- if observed_total
    already fits under current_limit, returns it unchanged (never lowers:
    ctx legitimately drops after a compaction without the session's real
    limit shrinking back down). Otherwise picks the smallest
    CONTEXT_LIMIT_TIERS entry that fits. If observed_total exceeds even the
    largest known tier, clamps there instead of inventing a bigger number
    -- exceeded_known_tiers=True flags that case so the caller can warn.
    This is also the guard against one anomalous entry latching some
    arbitrary huge limit: whatever happens, the result is always one of the
    few sanctioned tiers, never a number derived directly from a single
    (possibly corrupted) reading."""
    if observed_total <= current_limit:
        return current_limit, False
    for tier in CONTEXT_LIMIT_TIERS:
        if tier >= observed_total:
            return max(current_limit, tier), False
    return max(current_limit, CONTEXT_LIMIT_TIERS[-1]), True


def model_badge(model_id: Optional[str]) -> str:
    if not model_id:
        return ""
    base = model_id.lower().replace("[1m]", "")
    # Family + version straight from the id, so point releases read right:
    # 'claude-opus-5-5' -> 'Opus 5.5' (a hardcoded 'claude-opus-5' substring
    # match once badged every 5.x release as plain 'Opus 5'). Old-style
    # 'claude-3-5-sonnet' ids put the version first.
    canonical = canonical_model_id(base) if "/" not in base else base
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d))?", canonical)
    if m:
        family, major, minor = m.groups()
        return f"{family.capitalize()} {major}" + (f".{minor}" if minor else "")
    m = re.fullmatch(r"claude-(\d+)(?:-(\d))?-([a-z]+)", canonical)
    if m:
        major, minor, family = m.groups()
        return f"{family.capitalize()} {major}" + (f".{minor}" if minor else "")
    # Fallback: clean up whatever raw id we got (other Anthropic models,
    # or a non-Anthropic model routed through a compatible provider).
    cleaned = base.split("/")[-1]  # drop an "org/" prefix if present
    if cleaned.startswith("claude-"):
        cleaned = cleaned[len("claude-"):]
    cleaned = re.sub(r"-\d{8}$", "", cleaned)  # trailing date stamp, e.g. -20251001
    cleaned = " ".join(w.capitalize() for w in cleaned.replace("-", " ").split())
    return truncate(cleaned or model_id, FIELD_MAX["md"])


_PROJECT_DIR_DRIVE_PREFIX = re.compile(r"^[A-Za-z]-+")
_PROJECT_DIR_KNOWN_PREFIX = re.compile(r"^(?:github-+experiment-+|github-+|users-+)", re.IGNORECASE)


def decode_project_dir_name(dir_name: str) -> str:
    """Best-effort human label from a ~/.claude/projects/<dir> name -- a
    LAST-RESORT fallback for the rare case a session transcript never once
    recorded a `cwd` (see SessionState._find_first_cwd, which is the real,
    exact source `pj` uses whenever a cwd is available at all).

    Claude Code encodes a session's cwd into this directory name by turning
    every ':', '\\', '/', and '_' into a literal '-', leaving every other
    character -- including a real hyphen already in a folder name, e.g.
    'addictive-game-test' -- untouched. That makes the encoding fundamentally
    ambiguous to invert in general: a '-' in the encoded name could be a
    real path separator or a literal hyphen the project's own name uses, and
    both look identical. Full, general decoding is NOT attempted here.

    What IS reliable enough to bother with: stripping a leading drive letter,
    then a small set of known, never-hyphenated intermediate folder names
    this codebase's owner nests projects under ('Github', optionally then
    '_experiment') -- whatever remains after that is the project's own name,
    verbatim, hyphens and all. Verified against every real directory name
    under ~/.claude/projects/ on this machine (29/29 correct, the one miss
    being 'Github' itself with no project under it) -- see
    bridge/tests/test_session_selection.py::ProjectNameDerivationTests.
    Doesn't generalize to a different owner's directory layout, which is
    exactly why this is a fallback and not the primary source."""
    name = _PROJECT_DIR_DRIVE_PREFIX.sub("", dir_name, count=1)
    name = _PROJECT_DIR_KNOWN_PREFIX.sub("", name, count=1)
    return name or dir_name


def get_cli_version(override: Optional[str] = None) -> str:
    if override:
        return override
    try:
        out = subprocess.run(
            ["claude", "--version"], capture_output=True, text=True, timeout=5
        )
        if out.returncode == 0 and out.stdout.strip():
            m = re.match(r"([\d.]+)", out.stdout.strip())
            if m:
                return m.group(1)
    except Exception:
        pass
    return "2.0.0"


# ---------------------------------------------------------------------------
# Session roster (ag/agn/agi) -- char-per-session mapping. See PROTOCOL.md's
# "Session roster" table. Every char is one live chat's state, so the five
# display states map straight through; `offline` isn't a per-session state
# (a session with nothing in it simply isn't a candidate), so it falls back
# to the idle char rather than inventing a sixth.
# ---------------------------------------------------------------------------

_ROSTER_CHAR = {"active": "b", "question": "q", "waiting": "w", "idle": "i"}


def roster_char(st: str) -> str:
    return _ROSTER_CHAR.get(st, "i")


def subagents_dir(session_path: Path) -> Path:
    """`<project>/<session-uuid>/subagents/` -- where Claude Code puts a
    session's subagent transcripts. Shared by the two things that care:
    SessionState.refresh_subagent_busy (is anything still running?) and
    SubagentRoster (whose events are these?)."""
    return session_path.parent / session_path.stem / "subagents"


# ---------------------------------------------------------------------------
# Event text formatting -- see PROTOCOL.md's "Event object" / "Event kinds"
# sections. Each of these builds the *candidate* text for one event kind;
# sanitize_event_text() (applied once, uniformly, by EventQueue.push()) is
# what actually enforces the ASCII/length/no-control-char wire rule, so none
# of these need to worry about that themselves -- just picking good content.
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")
_MARKUP_RE = re.compile(r"[#*_>`-]+")


def sanitize_event_text(s, maxlen: int = EVENT_TEXT_MAXLEN) -> str:
    """ASCII only, whitespace collapsed, backticks stripped, truncated to
    `maxlen` chars ending '..' -- PROTOCOL.md's 'x' field rule, applied once
    at the point an event enters the queue."""
    if not s:
        return ""
    s = str(s).replace("`", "")
    s = _WS_RE.sub(" ", s).strip()
    s = s.encode("ascii", errors="ignore").decode("ascii")
    if len(s) > maxlen:
        s = s[: maxlen - 2].rstrip() + ".."
    return s


def _basename_arg(input_dict: dict, key: str = "file_path") -> str:
    p = input_dict.get(key) or ""
    return os.path.basename(str(p).rstrip("/\\")) or str(p)


def tool_event_text(name: str, input_dict: dict) -> str:
    """The 'tool' kind's per-tool text rules; falls back to the bare tool
    name for anything not explicitly covered (a newer/unlisted tool should
    still show up as text, per PROTOCOL.md's forward-compat note)."""
    input_dict = input_dict or {}
    if name == "Bash":
        # Deliberately NOT pre-truncated: sanitize_event_text() clips the
        # assembled string to EVENT_TEXT_MAXLEN and marks the cut with '..'.
        # Slicing the command to a fixed 30 here did neither -- it produced a
        # silently-cropped command ("Bash: cd /c/Github/_experiment/waves")
        # that read as a complete one on the display, and it wasted the 4
        # chars between 36 and the 40-char budget. Every other builder below
        # already relies on the sanitizer for exactly this reason.
        return f"Bash: {str(input_dict.get('command') or '')}"
    if name == "Read":
        return f"Read: {_basename_arg(input_dict)}"
    if name == "Edit":
        return f"Edit: {_basename_arg(input_dict)}"
    if name == "Write":
        return f"Write: {_basename_arg(input_dict)}"
    if name == "Grep":
        return f"Grep: {input_dict.get('pattern') or ''}"
    if name == "Glob":
        return f"Glob: {input_dict.get('pattern') or ''}"
    return name or "tool"


def agent_event_text(input_dict: dict) -> str:
    """An Agent/Task tool_use's own `name`/`description` inputs -- see a
    real transcript's tool_use block, e.g. {"name": "firmware",
    "description": "Add pips", ...}."""
    input_dict = input_dict or {}
    name = input_dict.get("name") or "agent"
    desc = input_dict.get("description") or ""
    return f"spawn {name}: {desc}"


def ask_event_text(name: str, input_dict: dict) -> str:
    input_dict = input_dict or {}
    if name == "AskUserQuestion":
        questions = input_dict.get("questions") or []
        first = questions[0] if questions and isinstance(questions[0], dict) else {}
        return f"asks: {first.get('question') or ''}"
    # ExitPlanMode carries a markdown plan, not a question -- use its first
    # non-blank line (with markup stripped) as the closest equivalent.
    plan = input_dict.get("plan") or ""
    first_line = next((l.strip() for l in plan.splitlines() if l.strip()), "")
    first_line = _MARKUP_RE.sub("", first_line).strip()
    return f"asks: {first_line or 'plan ready for review'}"


def skill_event_text(input_dict: dict) -> str:
    return f"skill: {(input_dict or {}).get('skill') or ''}"


def todo_event_text(input_dict: dict) -> str:
    todos = (input_dict or {}).get("todos") or []
    item = next((t for t in todos if isinstance(t, dict) and t.get("status") == "in_progress"), None)
    if item is None and todos and isinstance(todos[0], dict):
        item = todos[0]
    return f"todo: {(item or {}).get('content') or ''}"


def web_event_text(name: str, input_dict: dict) -> str:
    input_dict = input_dict or {}
    if name == "WebSearch":
        return f"web: {input_dict.get('query') or ''}"
    url = str(input_dict.get("url") or "")
    host = re.sub(r"^https?://", "", url).split("/")[0]
    return f"web: {host or url}"


def classify_tool_use(name: str, input_dict: dict) -> tuple:
    """(kind, text) for one tool_use block -- PROTOCOL.md's Agent/ask/skill/
    todo/web special cases, falling back to the generic 'tool' kind."""
    if name in ("Agent", "Task"):
        return "agent", agent_event_text(input_dict)
    if name in HUMAN_INPUT_TOOLS:
        return "ask", ask_event_text(name, input_dict)
    if name == "Skill":
        return "skill", skill_event_text(input_dict)
    if name == "TodoWrite":
        return "todo", todo_event_text(input_dict)
    if name in ("WebSearch", "WebFetch"):
        return "web", web_event_text(name, input_dict)
    return "tool", tool_event_text(name, input_dict)


def _first_text_block(content) -> str:
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            return b.get("text") or ""
    return ""


_SENTENCE_RE = re.compile(r"^(.{1,120}?[.!?])(\s|$)")


def reply_event_text(full_text: str) -> str:
    """First sentence of an assistant's reply text, or the whole (soon to be
    truncated-by-sanitize) thing if no sentence boundary is found within a
    reasonable span -- PROTOCOL.md: 'First sentence or 40 chars.'"""
    t = _WS_RE.sub(" ", full_text or "").strip()
    m = _SENTENCE_RE.match(t)
    return m.group(1) if m else t


def human_message_text(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return " ".join(p for p in parts if p)
    return ""


class EventQueue:
    """Per-bridge-run event queue: at most EVENTS_PER_TICK drained per tick,
    capped at EVENT_QUEUE_MAXLEN total -- on overflow the *oldest* unsent
    events are dropped (PROTOCOL.md's emission rules). `id` is monotonic
    from 1 for the life of one bridge run and is never reused, even for a
    dropped event, so a gap in `id` on the wire is itself meaningful to the
    firmware (it can tell it missed some)."""

    def __init__(self, maxlen: int = EVENT_QUEUE_MAXLEN):
        self.maxlen = maxlen
        self._items: list = []
        self._next_id = 1

    def push(self, kind: str, agent_label: str, text: str) -> None:
        text = sanitize_event_text(text)
        if not text:
            return
        ev = {
            "t": "e",
            "id": self._next_id,
            "k": truncate(kind, EVENT_KIND_MAXLEN),
            "a": truncate(agent_label, EVENT_AGENT_MAXLEN),
            "x": text,
        }
        self._next_id += 1
        self._items.append(ev)
        if len(self._items) > self.maxlen:
            del self._items[: len(self._items) - self.maxlen]  # drop oldest

    def drain(self, limit: int = EVENTS_PER_TICK) -> list:
        out = self._items[:limit]
        del self._items[:limit]
        return out

    def __len__(self) -> int:
        return len(self._items)


def event_to_line(ev: dict) -> str:
    return json.dumps(ev, ensure_ascii=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Snapshot -- the wire object
# ---------------------------------------------------------------------------

@dataclass
class Snapshot:
    st: str = "offline"
    md: str = ""
    pj: str = ""
    tl: str = ""
    ta: int = 0
    tps: int = 0
    ctx: int = 0
    h5: int = -1
    wk: int = -1
    h5r: str = ""
    wkr: str = ""
    idle: int = 0
    seq: int = 0
    wkc: int = 0
    h5c: int = 0
    ctxc: int = 0
    ag: str = ""
    agn: int = 0
    agi: int = -1
    pet: str = PET_DEFAULT
    au: int = 0  # 1 = Claude sign-in needed (UsagePoller.auth_needed)
    lg: str = ""  # sign-in progress: "", open, wait, ok, fail (LoginLauncher.state)

    def to_line(self) -> str:
        ag = truncate(self.ag, FIELD_MAX["ag"])
        obj = {
            "t": "u",
            "st": self.st,
            "md": truncate(self.md, FIELD_MAX["md"]),
            "pj": truncate(self.pj, FIELD_MAX["pj"]),
            "tl": truncate(self.tl, FIELD_MAX["tl"]),
            "ta": int(self.ta),
            "tps": int(self.tps),
            "ctx": clamp_pct(self.ctx),
            "h5": self.h5 if self.h5 < 0 else clamp_pct(self.h5),
            "wk": self.wk if self.wk < 0 else clamp_pct(self.wk),
            "h5r": truncate(self.h5r, FIELD_MAX["h5r"]),
            "wkr": truncate(self.wkr, FIELD_MAX["wkr"]),
            "idle": int(self.idle),
            "seq": int(self.seq),
            "wkc": clamp_tier(self.wkc),
            "h5c": clamp_tier(self.h5c),
            "ctxc": clamp_tier(self.ctxc),
            "ag": ag,
            "agn": max(0, int(self.agn)),
            "agi": clamp_roster_index(self.agi, ag),
            "pet": truncate(self.pet or PET_DEFAULT, FIELD_MAX["pet"]),
            "au": 1 if self.au else 0,
            "lg": truncate(self.lg, FIELD_MAX["lg"]),
        }
        line = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
        if len(line.encode("ascii")) > MAX_LINE_BYTES - 1:
            # Last-resort defensive shrink; should not trigger given the
            # per-field caps above, but never emit an over-length line.
            for k in ("pj", "md", "tl", "h5r", "wkr"):
                obj[k] = truncate(obj[k], 8)
            line = json.dumps(obj, ensure_ascii=True, separators=(",", ":"))
        return line


# ---------------------------------------------------------------------------
# A. Live sessions -- tail every live top-level transcript, pick one to show
# ---------------------------------------------------------------------------

class SessionState:
    """Tails one top-level session transcript file and derives the fields
    PROTOCOL.md asks for, for that session alone. One instance per live
    session -- see MultiSessionTracker below for discovery across (and
    selection among) several sessions running at once.

    State-machine note (PROTOCOL.md leaves some overlap between states
    underspecified, so this is a documented interpretation):
      - idle (5+ min of silence) is checked first and wins outright.
      - active covers both "something was appended in the last ~5s" AND,
        beyond that window, "an assistant turn is still in progress"
        (mid tool-call, no terminal stop_reason seen yet) -- a long-running
        tool shouldn't read as "waiting on you".
      - question is "the last turn ended on AskUserQuestion/ExitPlanMode",
        once the 5s recency grace period has passed -- outranks waiting
        (see awaiting_question / MultiSessionTracker's rank ordering).
      - waiting is "the last assistant turn ended (stop_reason != tool_use)
        and no human message has followed it since", once the 5s recency
        grace period has passed -- and it EXPIRES after
        WAITING_HOLD_SECONDS, degrading to idle, so a chat you've walked
        away from stops outranking chats that are still working.
      - busy subagents override both waiting and idle back to active: a
        turn that ended while background subagents keep running has not
        really ended, and must not read as "your turn". See
        refresh_subagent_busy().

    (This class never sees "offline" -- a session with no entries yet just
    isn't a selection candidate; "no live session found at all" is
    MultiSessionTracker's concern, not any one SessionState's.)
    """

    def __init__(
        self, path: Path, context_limit_override: Optional[int] = None,
        is_subagent: bool = False, agent_label: str = "",
    ):
        self.path = path
        self.fh = None
        self.offset = 0
        self.buf = b""

        # is_subagent/agent_label: set once at construction, never change --
        # is_subagent gates the (main-session-only) cwd scan below, the
        # event asymmetry (a subagent's ended turn emits "done", not
        # "reply"), the waiting-expiry rule in derive(), and the
        # subagent-busy probe (a subagent never probes for its own).
        # agent_label is the subagent's short name from its sibling
        # .meta.json (SubagentRoster sets it); "" for the main session,
        # which is what the "a" event field expects too.
        self.is_subagent = is_subagent
        self.agent_label = agent_label

        # Set each tick by refresh_subagent_busy(); read by derive().
        self.busy_subagents = False

        self.project = ""
        self.model_id = ""
        self.last_entry_ts: Optional[datetime] = None
        self.last_tool_name = ""
        self.last_tool_ts: Optional[datetime] = None
        self.pending_turn = False
        self.awaiting_question = False  # turn ended on AskUserQuestion/ExitPlanMode
        self.last_assistant_ts: Optional[datetime] = None
        self.cur_msg_id = None
        self.cur_msg_first_ts: Optional[datetime] = None
        self.cur_msg_last_ts: Optional[datetime] = None
        self.cur_msg_output_tokens = 0
        self.ctx_pct = 0.0

        # Event detection (see _consume_entry/_emit_event). _suppress_events
        # is True during open_and_rebuild()'s history replay and False for
        # the rest of the object's life -- PROTOCOL.md's "no history replay"
        # rule. _tool_name_by_id correlates a later tool_result's is_error
        # back to the tool that produced it, for the 'err' event's text;
        # trimmed so a very long-lived session can't grow it unboundedly.
        self._suppress_events = True
        self._new_events: list = []
        self._tool_name_by_id: dict = {}

        # Context-window limit: --context-limit (if given) wins outright,
        # forever, for this session. Otherwise it starts at 200k, is replaced
        # by the model's real window whenever an assistant entry names a new
        # model (context_limit_for_model -- including a /model switch, which
        # can lower it), and while the model stays put only ever climbs
        # (see resolve_context_limit) if real usage totals prove a bigger
        # window than the table claims -- see "Context window size
        # detection" in README.md.
        self.context_limit_override = context_limit_override
        self.context_limit_tokens = context_limit_override or CONTEXT_LIMIT_TIERS[0]
        self._warned_context_upgrade = False
        self._warned_context_tier_exceeded = False

    @property
    def project_dir_name(self) -> str:
        """The sanitized project-directory name from the path itself (e.g.
        'C--Github--experiment-waveshare') -- unlike `project` (which needs
        a transcript's own `cwd` field to have been seen), this is available
        the instant the file is discovered. Used as a --pin fallback for the
        rare case a session has no cwd yet."""
        try:
            return self.path.parent.name
        except Exception:
            return ""

    # -- lifecycle -----------------------------------------------------

    def open_and_rebuild(self) -> bool:
        """(Re)opens the file, replays its tail to rebuild derived state,
        then seeks to EOF for live tailing from here on. Returns False if
        the file couldn't be opened (caller should drop this session).

        Events detected during the replay are suppressed (see
        _suppress_events) -- adopting a session must not dump its whole
        history at the event feed. A subagent skips the cwd scan entirely:
        its `pj` is never used (see SubagentRoster), and the scan reads the
        whole file forward, which is wasted work for a transcript nobody's
        `pj` needs."""
        self._suppress_events = True
        if not self.is_subagent:
            try:
                self.project = self._find_first_cwd(self.path)
            except Exception:
                eprint(f"[bridge] warning: could not scan {self.path} for its first cwd:\n{traceback.format_exc()}")
        try:
            self._rebuild_state(self.path)
        except Exception:
            eprint(f"[bridge] warning: could not rebuild state from {self.path}:\n{traceback.format_exc()}")
        self._suppress_events = False
        try:
            if self.fh:
                self.fh.close()
            fh = open(self.path, "rb")
            fh.seek(0, os.SEEK_END)
            self.fh = fh
            self.offset = fh.tell()
            self.buf = b""
            return True
        except OSError as e:
            eprint(f"[bridge] warning: cannot open {self.path}: {e}")
            self.fh = None
            return False

    def close(self) -> None:
        if self.fh:
            try:
                self.fh.close()
            except Exception:
                pass
            self.fh = None

    def _find_first_cwd(self, path: Path) -> str:
        """The basename of the FIRST `cwd` recorded anywhere in the
        transcript, read forward from the true start of the file -- not the
        tail-replay window _rebuild_state() uses (bounded to the last
        max_lines for efficiency on long sessions, so it could easily miss
        the session's actual first entry). This is `pj`'s stable per-session
        identity: exact, since it's the same field Claude Code itself
        already recorded, not a decode of anything. Returns "" if the file
        has no cwd anywhere (essentially never happens for a real
        transcript) -- derive() falls back to decode_project_dir_name() in
        that case."""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line or line[0] != "{":
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    cwd = entry.get("cwd")
                    if cwd:
                        return os.path.basename(str(cwd).rstrip("/\\"))
        except OSError:
            pass
        return ""

    def _rebuild_state(self, path: Path, max_lines: int = 500) -> None:
        """Re-derive current state from the tail of a (newly adopted)
        transcript so adopting a session doesn't show stale defaults until
        the next real event."""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return
        lines = [l for l in data.split(b"\n") if l.strip()]
        for raw in lines[-max_lines:]:
            self._consume_line(raw)

    # -- tailing ---------------------------------------------------------

    def poll(self) -> list:
        """Tails whatever's new since the last call, and returns the events
        newly detected this call (see _emit_event) -- always [] during
        adoption's own history replay, and always [] once the file's
        exhausted its new bytes."""
        self._new_events = []
        if self.fh is None:
            return self._new_events
        try:
            self.fh.seek(0, os.SEEK_END)
            end = self.fh.tell()
            if end < self.offset:
                # File was truncated/rotated out from under us; restart.
                self.offset = 0
            self.fh.seek(self.offset)
            chunk = self.fh.read()
            self.offset = self.fh.tell()
        except OSError:
            return self._new_events
        if not chunk:
            return self._new_events
        self.buf += chunk
        parts = self.buf.split(b"\n")
        self.buf = parts[-1]  # trailing partial line, held for next tick
        for raw in parts[:-1]:
            if raw:
                self._consume_line(raw)
        return self._new_events

    def _consume_line(self, raw: bytes) -> None:
        try:
            text = raw.decode("utf-8", errors="replace").strip()
        except Exception:
            return
        if not text or text[0] != "{":
            return  # non-JSON noise is explicitly allowed by the format
        try:
            entry = json.loads(text)
        except Exception:
            return  # one bad line must never kill the tail
        try:
            self._consume_entry(entry)
        except Exception:
            eprint(f"[bridge] warning: failed to process a transcript entry:\n{traceback.format_exc()}")

    def _emit_event(self, kind: str, text: str) -> None:
        if self._suppress_events or not text:
            return
        self._new_events.append((kind, text))

    def _detect_tool_error(self, msg: dict) -> None:
        content = msg.get("content")
        if not isinstance(content, list):
            return
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("is_error"):
                tool_name = self._tool_name_by_id.get(b.get("tool_use_id"), "")
                self._emit_event("err", f"{tool_name} failed" if tool_name else "tool failed")

    def _detect_question_answered(self, msg: dict) -> None:
        """Clears awaiting_question once its tool_result comes back -- only
        called while self.awaiting_question is already True (see the call
        site in _consume_entry).

        Answering an AskUserQuestion/ExitPlanMode does NOT produce a
        human-origin "user" entry the way typing an ordinary prompt does:
        Claude Code records the answer as a plain tool_result for that
        tool_use id, in a "user" entry with no "origin" key at all (verified
        against a real transcript -- type=="user", origin absent, a
        "toolUseResult" key present instead). That means the
        `origin.get("kind") == "human"` check in _consume_entry, which is
        the only other place awaiting_question is cleared, never fires for
        an answered question. Left unhandled, awaiting_question stays True
        forever; derive() keeps reporting "question" for as long as it
        takes the agent to emit its next assistant message with a terminal
        stop_reason -- which, with a slow first tool call or long thinking,
        is exactly the "stuck on YOUR TURN after you already answered" bug
        this guards against.

        Correlating the tool_result's tool_use_id back through
        _tool_name_by_id is the precise check. But that cache is trimmed
        (see _consume_entry's tool_use handling) and, more commonly, a
        freshly-adopted session's _rebuild_state() only replays the tail
        (max_lines), so the id for a tool_use further back than that window
        may simply never have been cached. In that case, falling back to
        "any tool_result at all, while we were awaiting a question" is
        still a safe read: awaiting_question being True means the LAST
        thing this session's assistant did was call AskUserQuestion/
        ExitPlanMode and stop -- the agent loop cannot have any other
        tool_use outstanding at the same time, so whatever tool_result
        shows up next has to be this one's answer.

        Clearing awaiting_question alone would leave the session reading
        "waiting" (turn ended, no pending_turn) instead of "question" --
        just a different flavour of stuck. Setting pending_turn = True
        too reopens the turn: the agent is now working on the answer, so
        the session should read "active" until its next real stop_reason,
        exactly as if this were an ordinary mid-turn tool call."""
        content = msg.get("content")
        if not isinstance(content, list):
            return
        matched = False
        uncorrelated = False
        for b in content:
            if not (isinstance(b, dict) and b.get("type") == "tool_result"):
                continue
            tool_name = self._tool_name_by_id.get(b.get("tool_use_id"))
            if tool_name in HUMAN_INPUT_TOOLS:
                matched = True
                break
            if tool_name is None:
                uncorrelated = True  # id fell outside the cache -- fallback candidate
        if matched or uncorrelated:
            self.awaiting_question = False
            self.pending_turn = True

    def _consume_entry(self, entry: dict) -> None:
        cwd = entry.get("cwd")
        if cwd and not self.project:
            # Set once, from whichever entry we see first, and never again --
            # `pj` is a stable per-session identity, not a live reading of
            # wherever a later tool call happened to `cd`. See
            # open_and_rebuild()'s _find_first_cwd() call for why this alone
            # isn't sufficient for sessions longer than the tail-replay
            # window.
            self.project = os.path.basename(str(cwd).rstrip("/\\"))

        ts = parse_iso(entry.get("timestamp"))
        if ts is not None:
            self.last_entry_ts = ts

        etype = entry.get("type")
        if etype == "user":
            msg = entry.get("message") or {}
            origin = entry.get("origin") or {}
            if origin.get("kind") == "human":
                # A genuine human prompt reopens the turn; tool_result
                # entries (no "origin") don't -- except see
                # _detect_question_answered below, which is the OTHER way a
                # "user" entry means the human just acted.
                self.pending_turn = True
                self.awaiting_question = False
                self._emit_event("prompt", human_message_text(msg))
            else:
                self._detect_tool_error(msg)
                if self.awaiting_question:
                    self._detect_question_answered(msg)
        elif etype == "assistant":
            msg = entry.get("message") or {}
            model = msg.get("model")
            # Claude Code writes API errors / usage-limit notices as
            # '<synthetic>' assistant entries with all-zero usage. They say
            # nothing about the model or the context, so they must not touch
            # either -- counting their usage dropped ctx to 0% (and, from
            # above 25%, fired a false "compact" event).
            is_synthetic = model == "<synthetic>"
            if model and not is_synthetic:
                if self.model_id and self.model_id != model:
                    self._emit_event("model", f"model -> {model_badge(model)}")
                if model != self.model_id and self.context_limit_override is None:
                    # A new model (the first one seen, or a /model switch)
                    # replaces the limit outright with that model's own
                    # window. It must be able to LOWER it: a 1M -> 200k
                    # switch that kept max() read 150k tokens as 15% instead
                    # of 75%. An observation-driven upgrade earlier in the
                    # session belonged to the old model, so it's dropped too
                    # -- resolve_context_limit() re-raises from this entry's
                    # usage below if the new model really is bigger.
                    self.context_limit_tokens = context_limit_for_model(model)
                    self._warned_context_upgrade = False
                    self._warned_context_tier_exceeded = False
                self.model_id = model
            if ts is not None:
                self.last_assistant_ts = ts

            msg_id = msg.get("id")
            if msg_id and msg_id != self.cur_msg_id:
                self.cur_msg_id = msg_id
                self.cur_msg_first_ts = ts
                self.cur_msg_output_tokens = 0
            if ts is not None:
                self.cur_msg_last_ts = ts

            usage = msg.get("usage") or {}
            out_tok = usage.get("output_tokens")
            if isinstance(out_tok, int):
                self.cur_msg_output_tokens = out_tok
            total = (
                (usage.get("input_tokens") or 0)
                + (usage.get("cache_creation_input_tokens") or 0)
                + (usage.get("cache_read_input_tokens") or 0)
                + (usage.get("output_tokens") or 0)
            ) if usage else 0
            # A zero total is never a real reading (every real request
            # carries at least its system prompt) -- skip it rather than
            # report an empty context.
            if total > 0 and not is_synthetic:
                if self.context_limit_override is not None:
                    limit = self.context_limit_override
                else:
                    old_limit = self.context_limit_tokens
                    limit, exceeded_known_tiers = resolve_context_limit(old_limit, total)
                    self.context_limit_tokens = limit
                    ident = self.project or self.project_dir_name or str(self.path)
                    if limit > old_limit and not self._warned_context_upgrade:
                        eprint(
                            f"[bridge] {ident}: observed context usage ({total:,} tokens) exceeded "
                            f"the assumed {old_limit:,}-token limit for model {self.model_id!r}; "
                            f"raising the assumed limit to {limit:,} for this session"
                        )
                        self._warned_context_upgrade = True
                    if exceeded_known_tiers and not self._warned_context_tier_exceeded:
                        eprint(
                            f"[bridge] {ident}: context usage ({total:,} tokens) exceeds the "
                            f"largest known context tier ({CONTEXT_LIMIT_TIERS[-1]:,}) for model "
                            f"{self.model_id!r} -- clamping ctx to 100%. This is a detection bug "
                            f"(an unknown tier, or corrupted usage data), not a real state; "
                            f"consider --context-limit if it recurs."
                        )
                        self._warned_context_tier_exceeded = True
                # Never above 100 -- this clamp is a safety net, not the
                # detection mechanism: resolve_context_limit()/the warnings
                # above are what actually keep this honest, so a clamp
                # here is never silently masking a wrong limit.
                new_ctx_pct = max(0.0, min(100.0, total / limit * 100.0))
                if self.ctx_pct - new_ctx_pct > CONTEXT_COMPACT_DROP_PCT:
                    self._emit_event("compact", "context compacted")
                self.ctx_pct = new_ctx_pct

            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name"):
                    name = block["name"]
                    self.last_tool_name = name
                    self.last_tool_ts = ts
                    block_id = block.get("id")
                    if block_id:
                        self._tool_name_by_id[block_id] = name
                        if len(self._tool_name_by_id) > 200:
                            self._tool_name_by_id.pop(next(iter(self._tool_name_by_id)))
                    kind, text = classify_tool_use(name, block.get("input") or {})
                    self._emit_event(kind, text)

            stop_reason = msg.get("stop_reason")
            if stop_reason is not None:
                if stop_reason == "tool_use" and self.last_tool_name in HUMAN_INPUT_TOOLS:
                    # AskUserQuestion/ExitPlanMode are the one case where
                    # stop_reason=="tool_use" does NOT mean "mid-turn, agent
                    # loop will resolve this itself shortly" -- these two
                    # tools never get a tool_result until a human answers,
                    # so the session is exactly as stuck-on-the-user as it
                    # would be after a plain end_turn question, just more
                    # specific about it. Without this, such a session reads
                    # "active" (implying Claude is busy) right up until the
                    # 5-minute idle threshold, never "question" -- the
                    # display's whole reason for having a question face.
                    self.pending_turn = False
                    self.awaiting_question = True
                else:
                    self.pending_turn = stop_reason == "tool_use"
                    self.awaiting_question = False
                    if stop_reason != "tool_use":
                        # The turn genuinely ended (no further tool call
                        # queued). A subagent has no user to report back to,
                        # so this always means "done"; the main session gets
                        # a "reply" event instead, if it said anything.
                        if self.is_subagent:
                            self._emit_event("done", f"{self.agent_label or 'agent'} finished")
                        else:
                            text = reply_event_text(_first_text_block(msg.get("content") or []))
                            if text:
                                self._emit_event("reply", text)
        # other entry types (mode, summary, file-history-snapshot, ai-title,
        # bridge-session, ...) carry no fields this bridge needs.

    # -- derivation --------------------------------------------------------

    @property
    def display_project(self) -> str:
        """`pj`: self.project if a cwd was ever seen (exact, stable -- see
        _find_first_cwd), else a best-effort decode of the directory name
        itself (see decode_project_dir_name) as a last resort."""
        return self.project or decode_project_dir_name(self.project_dir_name)

    def refresh_subagent_busy(self, now_ts: float, max_age: float = AGENT_MAX_AGE_DEFAULT) -> bool:
        """Sets (and returns) self.busy_subagents: does this session have
        subagents still working on its behalf?

        Deliberately an mtime probe over `subagents/*.jsonl` rather than
        tailing each subagent's state machine. Two reasons: the roster row
        now needs this for EVERY live session, not just the selected one,
        and one glob+stat per session per tick is affordable where opening
        a file handle per subagent per session is not.

        The test is "a subagent has written more recently than this session
        itself has". That is exact rather than approximate, because the two
        are coupled: while a subagent runs, the parent transcript is silent,
        and the moment it finishes the parent gets its tool_result appended,
        pushing last_entry_ts back in front. The max_age floor bounds the
        one failure mode (a subagent killed without the parent ever
        noticing) to the same window that already governs the roster."""
        self.busy_subagents = False
        if self.is_subagent or self.last_entry_ts is None:
            return False
        floor = max(self.last_entry_ts.timestamp(), now_ts - max_age)
        try:
            it = subagents_dir(self.path).glob("agent-*.jsonl")
        except OSError:
            return False
        for p in it:
            try:
                if p.stat().st_mtime > floor:
                    self.busy_subagents = True
                    break
            except OSError:
                continue
        return self.busy_subagents

    def derive(self, now_utc: datetime) -> dict:
        if self.last_entry_ts is None:
            # Defensive only: MultiSessionTracker filters sessions with no
            # parsed entries out of its candidate pool before this is ever
            # called, so this path shouldn't be reachable in practice.
            return dict(st="idle", md="", pj=self.display_project, tl="", ta=0, tps=0, ctx=0, idle=0)

        elapsed = max(0.0, (now_utc - self.last_entry_ts).total_seconds())

        if elapsed >= IDLE_AFTER_SECONDS:
            st = "idle"
        elif elapsed < ACTIVE_RECENCY_SECONDS:
            st = "active"
        elif self.awaiting_question:
            st = "question"
        elif not self.pending_turn:
            st = "waiting"
        else:
            st = "active"  # mid-turn (e.g. a slow tool call), quiet a while

        # "Your turn" has a shelf life. Subagents are exempt: for them
        # `waiting` means "finished", which is a permanent fact about a
        # subagent, not a request for your attention that can go stale.
        if (
            st == "waiting"
            and not self.is_subagent
            and elapsed >= ACTIVE_RECENCY_SECONDS + WAITING_HOLD_SECONDS
        ):
            st = "idle"

        # A turn that ended while this session's subagents keep working has
        # not really ended -- the agent is blocked on them, not on you.
        if self.busy_subagents and st in ("waiting", "idle"):
            st = "active"

        ta = 0
        if self.last_tool_ts is not None:
            ta = max(0, int((now_utc - self.last_tool_ts).total_seconds()))

        tps = 0
        if (
            st == "active"
            and self.cur_msg_first_ts is not None
            and self.cur_msg_last_ts is not None
            and self.last_assistant_ts is not None
            and (now_utc - self.last_assistant_ts).total_seconds() < ACTIVE_RECENCY_SECONDS
        ):
            dur = max((self.cur_msg_last_ts - self.cur_msg_first_ts).total_seconds(), 0.25)
            tps = int(self.cur_msg_output_tokens / dur)

        return dict(
            st=st,
            md=model_badge(self.model_id),
            pj=self.display_project,
            tl=self.last_tool_name,
            ta=ta,
            tps=tps,
            ctx=int(round(self.ctx_pct)),
            idle=int(elapsed),
        )


class SubagentRoster:
    """Tails the live subagent transcripts for whichever session is
    currently selected, purely to surface their EVENTS -- 'spawn', tool
    calls, 'firmware finished'. Subagents have no circle of their own on
    the roster row (that row is one circle per live chat, see
    MultiSessionTracker.session_roster); what a session's subagents do
    instead is keep that session reading `active`, via the cheap mtime
    probe in SessionState.refresh_subagent_busy.

    Kept in stable first-seen order so event ordering doesn't churn with
    mtime order, and reset (dropping every tracked subagent) whenever the
    selected session changes -- a subagent belongs to exactly one parent
    session and is never carried across a switch.

    Real layout: `<project>/<session-uuid>/subagents/agent-<hash>.jsonl`,
    each with a sibling `.meta.json` carrying `{"agentType", "description",
    "model", ...}` and, only when the spawn named the agent, `"name"` --
    see _load_label. Subagent transcripts are tailed via plain SessionState
    (is_subagent=True), not a parallel deriver: same state machine, same
    event detection, just labeled and mapped differently ('done' vs 'reply'
    in SessionState._consume_entry)."""

    def __init__(self, max_age: float = AGENT_MAX_AGE_DEFAULT):
        self.max_age = max_age
        self.session_path: Optional[Path] = None
        self.states: dict = {}   # subagent path -> SessionState
        self.order: list = []    # subagent paths, stable first-seen order

    def _reset(self, session_path: Optional[Path]) -> None:
        for s in self.states.values():
            s.close()
        self.states.clear()
        self.order = []
        self.session_path = session_path

    def _discover(self, session_path: Path) -> dict:
        found = {}
        try:
            it = subagents_dir(session_path).glob("agent-*.jsonl")
        except OSError:
            return found
        for p in it:
            try:
                found[p] = p.stat().st_mtime
            except OSError:
                continue
        return found

    @staticmethod
    def _load_label(jsonl_path: Path) -> str:
        """The subagent's short name for the event feed's `a` field.

        `name` is only present when the spawn actually named the agent;
        real .meta.json files from an unnamed spawn look like
        {"agentType":"general-purpose","description":"...","model":"sonnet"}
        with no `name` at all. Falling straight through to the file stem
        there produced labels like `agent-a2cedf038d15b79d2` -- 24 chars of
        hash, clipped to `agent-a2ce` by EVENT_AGENT_MAXLEN, identical
        across every agent in the run and identifying none of them. Prefer
        the agentType, which is short and says what the thing is."""
        meta_path = jsonl_path.with_name(jsonl_path.stem + ".meta.json")
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            for key in ("name", "agentType"):
                value = meta.get(key)
                if value:
                    return str(value)
        except (OSError, json.JSONDecodeError, AttributeError, TypeError):
            pass
        return jsonl_path.stem

    def refresh(self, session_path: Optional[Path]) -> list:
        """Re-scans the selected session's subagents/ dir, tails every
        tracked subagent, and returns the (agent_label, kind, text) events
        newly seen this tick -- never a history replay, see
        SessionState._suppress_events. `session_path` is None when no
        session is currently selected (offline): the roster empties out."""
        if session_path != self.session_path:
            self._reset(session_path)
        if session_path is None:
            return []

        found = self._discover(session_path)
        cutoff = time.time() - self.max_age
        for p in list(self.states.keys()):
            if p not in found or found[p] < cutoff:
                self.states.pop(p).close()
                if p in self.order:
                    self.order.remove(p)

        for p, mtime in found.items():
            if mtime < cutoff or p in self.states:
                continue
            state = SessionState(p, is_subagent=True, agent_label=self._load_label(p))
            if state.open_and_rebuild():
                self.states[p] = state
                self.order.append(p)

        events = []
        for p in self.order:
            for kind, text in self.states[p].poll():
                events.append((self.states[p].agent_label, kind, text))
        return events

    def close(self) -> None:
        for s in self.states.values():
            s.close()
        self.states.clear()
        self.order = []


SESSION_MAX_AGE_DEFAULT = 3600.0  # 1h: bounds how far back "a currently live
                                   # session" reaches. Was 6h; real data on
                                   # the dev machine showed that generous a
                                   # window pulling in 9 same-project
                                   # sessions untouched for 3h+ (finished
                                   # work, not concurrent use), which
                                   # `rotate` mode would then cycle through
                                   # looking exactly like the flip bug this
                                   # tracker exists to prevent. A session
                                   # silent for an hour is treated as gone,
                                   # not idle-but-still-live.

VALID_SESSION_MODES = ("priority", "rotate", "pinned")
SESSION_MODE_DEFAULT = "priority"
ROTATE_INTERVAL_DEFAULT = 3.0

# --session-mode/--rotate-interval/--pin default to None in argparse (NOT
# these constants) specifically so tray.py can tell "the user typed this
# flag" apart from "argparse filled in the default" -- that distinction is
# what lets it implement explicit-flag > persisted-tray-config > default
# precedence. resolve_session_settings() below is where None actually gets
# resolved to these constants, for both the plain-CLI path and (after
# tray.py has already done its own precedence resolution and written the
# result into args) the tray path.


def resolve_session_settings(args) -> tuple:
    """(mode, rotate_interval), with SESSION_MODE_DEFAULT/ROTATE_INTERVAL_DEFAULT
    substituted for whichever of --session-mode/--rotate-interval wasn't
    actually passed (None). Factored out of run_loop() specifically so this
    resolution step -- small, and exactly the kind of thing that looks
    obviously correct and isn't -- is unit-testable on its own; see
    bridge/tests/test_session_precedence.py."""
    mode = getattr(args, "session_mode", None) or SESSION_MODE_DEFAULT
    rotate_interval = getattr(args, "rotate_interval", None) or ROTATE_INTERVAL_DEFAULT
    return mode, rotate_interval


def is_subagent_transcript(path: Path) -> bool:
    """True for anything under a 'subagents/' directory, at any depth --
    real layout is <project>/<session-uuid>/subagents/<agent>.jsonl, but
    this checks path components rather than a fixed depth so it doesn't
    silently stop working if that nesting ever changes.

    This is the fix for the flip bug seen on hardware: a subagent's
    transcript can be the most-recently-modified *.jsonl in the whole tree
    while a team of subagents is running, and it carries its own model/ctx
    -- selecting it as "the session" made the display silently show a
    different session than the one the user was actually looking at
    (right numbers, wrong session). Subagent transcripts are never
    candidates for display, full stop."""
    return "subagents" in path.parts


class MultiSessionTracker:
    """Discovers and tails every live top-level session transcript (never a
    subagent's -- see is_subagent_transcript), and selects which one the
    display shows according to `mode`. Re-derived every tick via derive().

    The 5h/weekly rings are account-wide and come from UsagePoller
    regardless of which session is selected here -- this class only ever
    affects ctx/md/pj/tl/ta/tps/idle/st (the per-session fields)."""

    def __init__(
        self,
        projects_root: Path,
        mode: str = "priority",
        rotate_interval: float = 3.0,
        pin_project: Optional[str] = None,
        rescan_interval: float = 5.0,
        max_age: float = SESSION_MAX_AGE_DEFAULT,
        context_limit_override: Optional[int] = None,
    ):
        self.projects_root = projects_root
        self.mode = mode if mode in VALID_SESSION_MODES else "priority"
        self.rotate_interval = max(rotate_interval, 0.5)
        self.pin_project = pin_project
        self.rescan_interval = rescan_interval
        self.max_age = max_age
        self.context_limit_override = context_limit_override

        self.sessions: dict = {}  # Path -> SessionState
        self.last_scan_mono = -1.0
        self._rotate_current: Optional[str] = None  # a project name, not a session path
        self._rotate_last_switch_mono = 0.0
        # Project names in first-seen order. The roster row groups by
        # urgency but must not otherwise reshuffle, or the circles would
        # swap places under the highlight every time a state changed.
        self._project_order: list = []

    def set_mode(self, mode: str) -> None:
        if mode in VALID_SESSION_MODES:
            self.mode = mode

    def set_pin(self, project: Optional[str]) -> None:
        self.pin_project = project

    # -- discovery -----------------------------------------------------

    def _discover(self) -> dict:
        """path -> mtime for every top-level (non-subagent) session file
        modified within the age window."""
        found = {}
        try:
            it = self.projects_root.glob("**/*.jsonl")
        except OSError:
            return found
        cutoff = time.time() - self.max_age
        for p in it:
            if is_subagent_transcript(p):
                continue
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m >= cutoff:
                found[p] = m
        return found

    def maybe_rescan(self, now_mono: float) -> None:
        if self.sessions and (now_mono - self.last_scan_mono) < self.rescan_interval:
            return
        self.last_scan_mono = now_mono
        found = self._discover()

        for path in list(self.sessions.keys()):
            if path not in found:
                self.sessions.pop(path).close()

        for path in found:
            if path not in self.sessions:
                state = SessionState(path, context_limit_override=self.context_limit_override)
                if state.open_and_rebuild():
                    self.sessions[path] = state

    def poll_all(self, now_ts: Optional[float] = None) -> dict:
        """path -> [(kind, text), ...] newly detected this tick, for every
        live top-level session (whether or not it turns out to be the one
        selected -- see poll_and_select(), which is what actually decides
        whose events count, per PROTOCOL.md's 'selected session only' rule).

        Also refreshes each session's busy-subagent flag, because the
        roster row needs every session's state, not just the selected
        one's -- a chat whose subagents are still churning has to show up
        as a busy circle even while you're looking at a different chat."""
        if now_ts is None:
            now_ts = time.time()
        events = {}
        for path, s in self.sessions.items():
            events[path] = s.poll()
            s.refresh_subagent_busy(now_ts)
        return events

    def close(self) -> None:
        for s in self.sessions.values():
            s.close()
        self.sessions.clear()

    # -- introspection (tray menu / a --list-sessions CLI) ------------------

    def list_sessions(self, now_utc: datetime) -> list:
        """[{'project': str, 'path': str, 'st': str}, ...] one row per
        PROJECT (not per session), sorted by project name. A project with
        several live sessions -- normal for something like a long-running
        local-model chat you keep reopening -- collapses to a single entry
        showing its most relevant session's state (see
        _project_representative). Without this, --pin (which matches a
        project name, not a session) would offer several menu entries that
        are all literally the same action, and the count would say nothing
        about how many *projects* are actually live."""
        groups = self._group_by_project(self._candidates())
        out = []
        for project, sessions in groups.items():
            rep = self._project_representative(sessions, now_utc)
            out.append({"project": project, "path": str(rep.path), "st": rep.derive(now_utc)["st"]})
        out.sort(key=lambda d: d["project"].lower())
        return out

    # -- roster row ----------------------------------------------------

    def session_roster(self, now_utc: datetime, chosen: Optional[SessionState]) -> tuple:
        """(ag, agn, agi) -- the roster row: one char per live PROJECT, the
        total count, and the index of the project currently on screen.

        One circle per project rather than per session for the same reason
        list_sessions() collapses that way: several transcripts for one
        project is what reopening a chat looks like on disk, not several
        chats to keep an eye on. Each project speaks through
        _project_representative, the same stand-in selection uses, so a
        circle can never disagree with the face the display would show if
        that project were selected.

        Ordering is urgency-grouped (ROSTER_RANK) over stable first-seen
        order. Grouping matters because `ag` is capped and the firmware
        draws fewer circles still: without it, chats that have gone quiet
        hold the early slots by seniority and push the ones actually
        working into the `+N` overflow, which is exactly backwards. Sorting
        is stable, so within a group the order is first-seen and the
        circles stay put."""
        groups = self._group_by_project(self._candidates())
        for project in sorted(groups):  # deterministic first-seen for a batch
            if project not in self._project_order:
                self._project_order.append(project)
        self._project_order = [p for p in self._project_order if p in groups]

        states = {
            p: self._project_representative(groups[p], now_utc).derive(now_utc)["st"]
            for p in self._project_order
        }
        order = sorted(self._project_order, key=lambda p: ROSTER_RANK.get(states[p], 3))

        chars = [roster_char(states[p]) for p in order]
        agi = -1
        if chosen is not None and chosen.display_project in order:
            agi = order.index(chosen.display_project)
        return "".join(chars[:AGENT_ROSTER_CAP]), len(chars), agi

    # -- selection -----------------------------------------------------

    def _candidates(self) -> list:
        return [s for s in self.sessions.values() if s.last_entry_ts is not None]

    @staticmethod
    def _group_by_project(candidates: list) -> dict:
        """project name -> [SessionState, ...]. The unit every selection
        mode actually operates on is a project, not a raw session -- see
        _project_representative for how one session speaks for the group."""
        groups: dict = {}
        for s in candidates:
            groups.setdefault(s.display_project, []).append(s)
        return groups

    @staticmethod
    def _project_representative(sessions_for_project: list, now_utc: datetime) -> SessionState:
        """The single most-relevant session within one project: same
        question > waiting > active > idle ranking as _select_priority,
        tie-broken by most recent activity. Used everywhere a project (not a
        session) needs exactly one stand-in -- the pin menu, rotate, pinned
        mode. `question` outranks `waiting` per PROTOCOL.md: both mean
        "Claude is blocked on you", but a question names something specific
        to answer, so it must never be hidden behind another session that's
        merely at the end of its turn."""
        rank = {"question": 0, "waiting": 1, "active": 2, "idle": 3}

        def key(s):
            st = s.derive(now_utc)["st"]
            return (rank.get(st, 3), -s.last_entry_ts.timestamp())

        return min(sessions_for_project, key=key)

    def _select_priority(self, candidates: list, now_utc: datetime) -> SessionState:
        """`waiting` is the one state this display is designed to be
        noticed from across the room, so a session that's waiting on the
        user must never be hidden behind another session's turn -- it
        always wins regardless of recency. Below that, `active` beats
        `idle`. Ties within the same bucket go to whichever session was
        touched most recently.

        (Operates directly on candidates, not grouped by project: the
        overall best session across every project is, by construction,
        also that project's own representative -- collapsing to one
        session per project first would not change which one wins here.
        Kept ungrouped for that reason; contrast with rotate/pinned below,
        where grouping changes the actual behaviour, not just the
        bookkeeping.)"""
        return self._project_representative(candidates, now_utc)

    def _select_rotate(self, candidates: list, now_mono: float, now_utc: datetime) -> SessionState:
        """Cycles through PROJECTS, not sessions -- a project with several
        open sessions (nine same-named "finished" chats is a real pattern
        for something like a local-model project) would otherwise occupy
        nine of the rotation's slots under one indistinguishable label,
        which is exactly the flipping-that-looks-like-a-bug the pin-menu
        report was actually about."""
        groups = self._group_by_project(candidates)
        projects = sorted(groups.keys(), key=str.lower)
        if self._rotate_current not in groups:
            self._rotate_current = projects[0]
            self._rotate_last_switch_mono = now_mono
        elif now_mono - self._rotate_last_switch_mono >= self.rotate_interval:
            idx = projects.index(self._rotate_current)
            self._rotate_current = projects[(idx + 1) % len(projects)]
            self._rotate_last_switch_mono = now_mono
        return self._project_representative(groups[self._rotate_current], now_utc)

    def _select_pinned(self, candidates: list, now_utc: datetime) -> Optional[SessionState]:
        if not self.pin_project:
            return None
        target = self.pin_project.strip().lower()
        matches = [s for s in candidates if (s.project or "").lower() == target]
        if not matches:  # fallback: the decoded directory name (covers a session with no cwd yet)
            matches = [s for s in candidates if decode_project_dir_name(s.project_dir_name).lower() == target]
        if not matches:  # last resort: the raw, undecoded directory name
            matches = [s for s in candidates if (s.project_dir_name or "").lower() == target]
        if not matches:
            return None
        # Several sessions can match the same pinned project; show whichever
        # one is actually most relevant right now, same as everywhere else.
        return self._project_representative(matches, now_utc)

    def select(self, now_mono: float, now_utc: datetime) -> Optional[SessionState]:
        candidates = self._candidates()
        if not candidates:
            return None
        if self.mode == "pinned":
            return self._select_pinned(candidates, now_utc)
        if self.mode == "rotate":
            return self._select_rotate(candidates, now_mono, now_utc)
        return self._select_priority(candidates, now_utc)  # default: priority

    def poll_and_select(self, now_mono: float, now_utc: datetime) -> tuple:
        """(chosen_or_None, events_by_path) -- the shared per-tick step
        behind both derive() (state only, used by tests and any caller that
        just wants the per-session fields) and run_loop's richer pipeline
        (which also needs the chosen SessionState itself, for its subagents
        dir, and the raw per-session event lists, so it can keep only the
        ones belonging to whichever session actually gets selected -- see
        PROTOCOL.md's 'Events come from the selected session ... only')."""
        self.maybe_rescan(now_mono)
        events_by_path = self.poll_all(now_utc.timestamp())
        chosen = self.select(now_mono, now_utc)
        return chosen, events_by_path

    def derive(self, now_mono: float, now_utc: datetime) -> dict:
        chosen, _ = self.poll_and_select(now_mono, now_utc)
        if chosen is None:
            # No session found at all (mode=pinned with no match counts as
            # this too -- the intended session genuinely isn't there).
            return dict(st="offline", md="", pj="", tl="", ta=0, tps=0, ctx=0, idle=0)
        return chosen.derive(now_utc)


# ---------------------------------------------------------------------------
# B. Plan limits -- poll the OAuth usage endpoint
# ---------------------------------------------------------------------------

class UsageEndpointError(Exception):
    """Raised by the http_get / http_refresh seams on any failure: non-2xx
    response, network error/timeout, or a response body that isn't parseable
    JSON. `status` carries the HTTP status code when known (None for
    network-level failures) and `oauth_error` the token endpoint's own error
    code (e.g. "invalid_grant"), so callers can branch on them without
    re-parsing a string."""

    def __init__(self, message: str, status: Optional[int] = None, oauth_error: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.oauth_error = oauth_error


class SignInNeeded(UsageEndpointError):
    """The login itself is finished: only a fresh sign-in helps. Everything
    else UsagePoller sees is treated as temporary and retried with backoff."""


def _token_error_detail(raw: bytes) -> tuple:
    """(oauth_error, description) from a token endpoint error body. Only a
    short machine code is ever lifted out of the body -- the rest of it is
    never logged, in case a server echoes a token back."""
    text = raw[:4096].decode("utf-8", "replace")
    try:
        err = json.loads(text).get("error")
    except (ValueError, AttributeError):
        m = re.search(r"error code: (\d{3,5})", text)
        return None, (f"blocked by Cloudflare, error {m.group(1)}" if m else None)
    if isinstance(err, dict):  # {"error": {"type": ..., "message": ...}}
        err = err.get("type")
    if isinstance(err, str) and re.fullmatch(r"[A-Za-z_]{1,40}", err):
        return err, err
    return None, None


def fetch_usage(token: str, cli_version: str, timeout: float = 15.0) -> dict:
    """Default http_get seam: makes the real request to the OAuth usage
    endpoint and returns the parsed JSON body. Raises UsageEndpointError on
    any failure. UsagePoller takes this as an injectable parameter
    specifically so tests can substitute a stub and exercise backoff/caching
    behavior without touching the network -- see bridge/tests/."""
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage",
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": f"claude-code/{cli_version}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        raise UsageEndpointError(f"HTTP {e.code}", status=e.code) from e
    except Exception as e:
        raise UsageEndpointError(f"{type(e).__name__}: {e}") from e
    try:
        return json.loads(body.decode("utf-8"))
    except Exception as e:
        raise UsageEndpointError(f"malformed response body: {e}") from e


def refresh_oauth_token(refresh_token: str, scopes: list, timeout: float = 30.0) -> dict:
    """Default http_refresh seam: exchanges a refresh token at Claude's OAuth
    token endpoint and returns the parsed JSON body ({access_token,
    refresh_token?, expires_in, scope?, ...}). Raises UsageEndpointError on
    any failure, with the OAuth error code when the server gave one."""
    body = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": OAUTH_CLIENT_ID}
    if scopes:
        body["scope"] = " ".join(scopes)
    req = urllib.request.Request(
        OAUTH_TOKEN_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": BRIDGE_USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            oauth_error, detail = _token_error_detail(e.read())
        except Exception:
            oauth_error, detail = None, None
        raise UsageEndpointError(
            f"token refresh HTTP {e.code}" + (f" ({detail})" if detail else ""),
            status=e.code, oauth_error=oauth_error,
        ) from e
    except Exception as e:
        raise UsageEndpointError(f"token refresh {type(e).__name__}: {e}") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise UsageEndpointError(f"token refresh: malformed response body: {e}") from e
    if not isinstance(data, dict) or not data.get("access_token"):
        raise UsageEndpointError("token refresh: response has no access_token")
    return data


def read_credentials(path: Path) -> Optional[dict]:
    """The whole credentials file as a dict, or None if it's missing,
    unreadable, or not a JSON object."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def read_login(path: Optional[Path]) -> Optional[dict]:
    """The file's claudeAiOauth block if it holds a login (an access or a
    refresh token), else None. A logout leaves the block behind with both
    tokens empty, which counts as no login."""
    if path is None:
        return None
    oauth = (read_credentials(path) or {}).get("claudeAiOauth")
    if isinstance(oauth, dict) and (oauth.get("accessToken") or oauth.get("refreshToken")):
        return oauth
    return None


def _epoch_s(oauth: dict, key: str) -> float:
    """A claudeAiOauth millisecond timestamp in seconds, 0.0 if absent."""
    v = oauth.get(key)
    return v / 1000.0 if isinstance(v, (int, float)) and v > 0 else 0.0


@dataclass
class LoginPaths:
    own: Path                # the login the bridge renews and signs in to
    shared: Optional[Path]   # Claude Code's login, read-only, used until `own` exists


def resolve_login(args) -> LoginPaths:
    """Which login files to use. By default: ClauDesk's own, with Claude
    Code's as a read-only stand-in. An explicit --credentials FILE is the one
    and only login: read, renewed and signed in to in place."""
    explicit = getattr(args, "credentials", None)
    if explicit:
        return LoginPaths(own=Path(explicit), shared=None)
    return LoginPaths(own=CLAUDESK_CONFIG_DIR / CREDENTIALS_FILENAME, shared=SHARED_CREDENTIALS_PATH)


class UsagePoller:
    def __init__(
        self,
        interval: float,
        credentials_path: Path,
        cli_version: str,
        http_get=fetch_usage,
        http_refresh=refresh_oauth_token,
        clock=time.time,
        shared_credentials_path: Optional[Path] = None,
    ):
        """credentials_path is the login this poller owns: it renews it and
        writes it back. shared_credentials_path is another program's login
        (Claude Code's): its access token is used, while it is still valid,
        only as long as credentials_path holds no login -- and that file is
        never refreshed or written."""
        self.interval = max(interval, USAGE_INTERVAL_MIN)
        self.backoff = self.interval
        self.next_poll_mono = 0.0  # poll on the first tick
        self.credentials_path = credentials_path
        self.shared_credentials_path = shared_credentials_path
        self.cli_version = cli_version
        self.http_get = http_get
        self.http_refresh = http_refresh
        self.clock = clock
        self.have_good = False
        # The last token set this poller refreshed itself, kept in memory in
        # case writing it back to the credentials file failed: the refresh
        # used up the refresh token on disk (_spent_refresh_token), so until
        # the save works this is the only live copy of the login.
        self._own_oauth: Optional[dict] = None
        self._spent_refresh_token: Optional[str] = None
        self._unsaved = False
        # When the owned login ends for good (its refresh token's fixed end
        # date), epoch seconds, or None if unknown or not using an owned
        # login. tray.py warns ahead of it.
        self.login_ends_at: Optional[float] = None
        # Why h5/wk aren't trustworthy right now, in one line a person can act
        # on (tray.py shows it as a notification), or None while usage data is
        # flowing. See USAGE_PROBLEM_GRACE_SECONDS for when it's set.
        self.problem: Optional[str] = None
        # True while the fix is a fresh sign-in rather than waiting: there is no
        # usable login, the refresh token was refused as invalid_grant, or the
        # usage endpoint still says 401 with a just-renewed token. Blocks,
        # rate limits, server and network errors never set it. Drives the
        # snapshot's `au` key, the device's SIGN IN face, and the tray's "Sign
        # in to Claude" item. Cleared on the next success or when the
        # credentials change.
        self.auth_needed = False
        self._polled_mtime: Optional[tuple] = None  # _creds_mtime() as of the last _poll()
        self._failing_since: Optional[float] = None

        self.h5 = -1
        self.wk = -1
        self.h5r = ""
        self.wkr = ""
        self.five_reset_utc: Optional[datetime] = None
        self.seven_reset_utc: Optional[datetime] = None

    def tiers(self, now_utc: datetime) -> tuple:
        """(h5c, wkc): pace-tier ring colours. Unlike h5/h5r/etc (only
        updated when a poll succeeds), these are recomputed fresh on every
        call against the current time -- the ratio depends continuously on
        elapsed time, not just on the last-known percentage, so it has to
        keep moving between polls too."""
        h5c = pace_tier(self.h5, self.five_reset_utc, FIVE_HOUR_WINDOW_SECONDS, now_utc)
        wkc = pace_tier(self.wk, self.seven_reset_utc, SEVEN_DAY_WINDOW_SECONDS, now_utc)
        return h5c, wkc

    def _load_own(self) -> Optional[dict]:
        """The owned login: the file's (re-read every poll, since a sign-in
        rewrites it), unless a renewed one is still waiting to be saved there
        (_save_own() has just dropped that if the file changed hands)."""
        return self._own_oauth or read_login(self.credentials_path)

    def _load_shared(self) -> Optional[dict]:
        """Claude Code's login, if its access token still works by its own
        expiry date."""
        oauth = read_login(self.shared_credentials_path)
        if oauth is None or not oauth.get("accessToken"):
            return None
        exp = _epoch_s(oauth, "expiresAt")
        return oauth if exp == 0 or exp > self.clock() else None

    def _needs_refresh(self, oauth: dict, margin: float = TOKEN_REFRESH_MARGIN_SECONDS) -> bool:
        if not oauth.get("accessToken"):
            return True
        exp = _epoch_s(oauth, "expiresAt")
        # No expiresAt at all (an older/hand-written file): use the token as-is
        # and let a 401 trigger the refresh instead.
        return exp > 0 and exp - self.clock() < margin

    def _refresh(self, oauth: dict) -> dict:
        """Exchange oauth's refresh token for a new token set, persist it to
        the credentials file, and return the new claudeAiOauth block. Raises
        SignInNeeded if there's no refresh token or the server says it's no
        longer good, UsageEndpointError for anything temporary."""
        refresh_token = oauth.get("refreshToken")
        if not refresh_token:
            raise SignInNeeded("the login has expired and has no refresh token")

        # Last-moment re-read: if another bridge refreshed or someone signed
        # in meanwhile, that token is already good, and ours is spent.
        on_disk = read_login(self.credentials_path)
        if (
            on_disk is not None
            and on_disk.get("refreshToken") not in (refresh_token, self._spent_refresh_token)
            and not self._needs_refresh(on_disk)
        ):
            return on_disk

        try:
            resp = self.http_refresh(refresh_token, oauth.get("scopes") or [])
        except UsageEndpointError as e:
            if e.oauth_error == "invalid_grant":
                raise SignInNeeded("the login has ended", status=e.status, oauth_error=e.oauth_error) from e
            raise
        now = self.clock()
        new = dict(oauth)
        new["accessToken"] = resp["access_token"]
        new["refreshToken"] = resp.get("refresh_token") or refresh_token
        if isinstance(resp.get("expires_in"), (int, float)):
            new["expiresAt"] = int((now + resp["expires_in"]) * 1000)
        if isinstance(resp.get("refresh_token_expires_in"), (int, float)):
            new["refreshTokenExpiresAt"] = int((now + resp["refresh_token_expires_in"]) * 1000)
        if isinstance(resp.get("scope"), str) and resp["scope"].strip():
            new["scopes"] = resp["scope"].split()
        # Keep and save the new tokens before doing anything else with them:
        # the old refresh token is dead from here on. After a failed save the
        # file still holds an older spent token than `refresh_token`.
        if not self._unsaved:
            self._spent_refresh_token = refresh_token
        self._own_oauth = new
        self._unsaved = True
        self._save_own()
        eprint("[bridge] renewed the Claude login's access token")
        return new

    def _save_own(self) -> None:
        """Merge the renewed claudeAiOauth block into the credentials file
        (every other key preserved), atomically via a temp file + replace.
        A failure is logged, not raised: the in-memory copy keeps working and
        the save is retried every poll. If the file changed hands meanwhile
        (a fresh sign-in, or a logout), that wins and is left alone."""
        on_disk = read_login(self.credentials_path)
        signed_out = on_disk is None and read_credentials(self.credentials_path) is not None
        if signed_out or (on_disk is not None and on_disk.get("refreshToken") != self._spent_refresh_token):
            self._own_oauth, self._unsaved = None, False
            return
        data = read_credentials(self.credentials_path) or {}
        data["claudeAiOauth"] = self._own_oauth
        tmp = self.credentials_path.with_name(self.credentials_path.name + ".bridge-tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, separators=(",", ":")))
            os.replace(tmp, self.credentials_path)
            self._own_oauth, self._unsaved = None, False
            self._polled_mtime = self._creds_mtime()  # our own write isn't news to maybe_poll()
        except OSError as e:
            eprint(
                f"[bridge] renewed the Claude login but could not save it to "
                f"{self.credentials_path} ({type(e).__name__}). It keeps working until the "
                f"bridge restarts; the save will be retried."
            )
            try:
                tmp.unlink()
            except OSError:
                pass

    def _creds_mtime(self) -> tuple:
        def mtime(path):
            try:
                return os.stat(path).st_mtime
            except OSError:
                return None
        return tuple(mtime(p) for p in (self.credentials_path, self.shared_credentials_path) if p is not None)

    def poll_soon(self) -> None:
        """Poll on the next tick (a sign-in just finished)."""
        self.next_poll_mono = 0.0
        self.backoff = self.interval

    def maybe_poll(self, now_mono: float) -> None:
        if now_mono < self.next_poll_mono:
            # Waiting out a sign-in failure's backoff: if a credentials file
            # changed (someone just signed in, or Claude Code renewed its own
            # login), poll now rather than keep showing "sign in" for up to
            # USAGE_BACKOFF_MAX after it was fixed.
            if not (self.auth_needed and self._creds_mtime() != self._polled_mtime):
                return
            eprint("[bridge] credentials file changed; re-checking sign-in now")
        self._poll(now_mono)

    def _fetch(self) -> dict:
        """One usage request with the best login available, renewing the owned
        one if it needs it. Raises SignInNeeded or UsageEndpointError."""
        oauth = self._load_own()
        self.login_ends_at = (_epoch_s(oauth, "refreshTokenExpiresAt") or None) if oauth else None
        if oauth is None:
            shared = self._load_shared()
            if shared is None:
                raise SignInNeeded("ClauDesk has no Claude login of its own yet"
                                   if self.shared_credentials_path is not None
                                   else f"no Claude login in {self.credentials_path}")
            try:
                return self.http_get(shared["accessToken"], self.cli_version)
            except UsageEndpointError as e:
                if e.status == 401:  # not ours to renew
                    raise SignInNeeded("Claude Code's login was refused", status=401) from e
                raise

        refreshed = False
        if self._needs_refresh(oauth):
            try:
                oauth = self._refresh(oauth)
                refreshed = True
            except SignInNeeded:
                raise
            except UsageEndpointError as e:
                # Renewal starts a few minutes early; until the token really
                # expires, a temporary refusal costs nothing.
                if self._needs_refresh(oauth, margin=0.0):
                    raise
                eprint(f"[bridge] {e}; using the current token until it expires")
        try:
            data = self.http_get(oauth["accessToken"], self.cli_version)
        except UsageEndpointError as e:
            if e.status != 401:
                raise
            # expiresAt said the token was fine, but the server disagrees
            # (revoked, or clock skew): one refresh-and-retry.
            if not refreshed:
                oauth = self._refresh(oauth)
                try:
                    data = self.http_get(oauth["accessToken"], self.cli_version)
                except UsageEndpointError as e2:
                    if e2.status != 401:
                        raise
                    raise SignInNeeded("a renewed login was refused", status=401) from e2
            else:
                raise SignInNeeded("a renewed login was refused", status=401) from e
        self.login_ends_at = _epoch_s(oauth, "refreshTokenExpiresAt") or None
        return data

    def _poll(self, now_mono: float) -> None:
        mtime = self._creds_mtime()
        if mtime != self._polled_mtime:
            # A different login than the one that was refused: judge it afresh,
            # so a network error on its first try doesn't still say "sign in".
            self.auth_needed = False
            self._polled_mtime = mtime
        if self._unsaved:
            self._save_own()

        try:
            self._apply(self._fetch())
            self.have_good = True
            self.backoff = self.interval
            self.next_poll_mono = now_mono + self.interval
            self.problem = None
            self.auth_needed = False
            self._failing_since = None
        except SignInNeeded as e:
            if not self.auth_needed:
                eprint(f"[bridge] Claude sign-in needed: {e}. Use the tray's \"Sign in to Claude...\", "
                       f"tap the display, or see bridge/README.md \"Sign-in\"")
            self._on_failure(now_mono, str(e), auth=True)
        except UsageEndpointError as e:
            eprint(f"[bridge] usage request failed: {e}; retrying in {self.backoff:.0f}s")
            self._on_failure(now_mono, str(e))
        except Exception as e:
            # Defensive: a bug in response handling (e.g. _apply on an
            # unexpected-but-valid-JSON shape) should degrade the same way
            # a network failure does, never crash the bridge.
            eprint(f"[bridge] usage response handling failed ({type(e).__name__}: {e}); retrying in {self.backoff:.0f}s")
            self._on_failure(now_mono, f"bad response ({type(e).__name__})")

    def _on_failure(self, now_mono: float, reason: str = "request failed", auth: bool = False) -> None:
        if self._failing_since is None:
            self._failing_since = now_mono
        if auth:
            self.auth_needed = True
            self.problem = f"Claude sign-in needed ({reason})"
        elif self.auth_needed:
            pass  # still waiting for a sign-in; a network blip doesn't change that
        elif now_mono - self._failing_since >= USAGE_PROBLEM_GRACE_SECONDS:
            mins = int((now_mono - self._failing_since) // 60)
            self.problem = f"No usage data for {mins} min ({reason})"
        else:
            self.problem = None
        self.next_poll_mono = now_mono + self.backoff
        self.backoff = min(self.backoff * 2, USAGE_BACKOFF_MAX)
        if not self.have_good:
            self.h5, self.wk, self.h5r, self.wkr = -1, -1, "", ""
            self.five_reset_utc, self.seven_reset_utc = None, None

    def _apply(self, data: dict) -> None:
        now_local = datetime.now().astimezone()
        five = data.get("five_hour") or {}
        seven = data.get("seven_day") or {}

        self.h5 = clamp_pct(five.get("utilization", 0))
        self.wk = clamp_pct(seven.get("utilization", 0))

        five_reset = parse_iso(five.get("resets_at"))
        seven_reset = parse_iso(seven.get("resets_at"))
        self.h5r = fmt_reset(five_reset.astimezone(), now_local) if five_reset else ""
        self.wkr = fmt_reset(seven_reset.astimezone(), now_local) if seven_reset else ""
        # Kept in UTC (parse_iso's native form) for tiers()'s pace maths --
        # datetime subtraction is correct across aware timezones regardless,
        # but there's no reason to convert away from UTC just to convert
        # back for every tick's ratio computation.
        self.five_reset_utc = five_reset
        self.seven_reset_utc = seven_reset


# ---------------------------------------------------------------------------
# C. --fake mode
# ---------------------------------------------------------------------------

class FakeGenerator:
    """Continuously-varying synthetic stream: rings drift, the state machine
    cycles active -> waiting -> question -> idle -> offline -> active (60s
    per loop), tok/s fluctuates while active, ctx sawtooths up then drops (a
    compaction) on its own 22s period independent of the state cycle, a
    session roster oscillates 1..5 circles with the highlight walking along
    them and an occasional overflow spike past the 12-char `ag` cap, and a
    rotating cast of fake events exercises every event kind on its own
    cadence -- see PROTOCOL.md and scripts/demo-tour.txt (this generator's
    own recorded output)."""

    STATE_SEGMENTS = [
        ("active", 14.0), ("waiting", 10.0), ("question", 8.0), ("idle", 14.0), ("offline", 14.0),
    ]
    CYCLE = sum(d for _, d in STATE_SEGMENTS)
    CTX_PERIOD = 22.0
    PACE_DEMO_PERIOD = 40.0  # a full green->amber->red pace sweep every 40s, on each ring independently
    ROSTER_PERIOD = 50.0     # 0->4->0 subagents, a quiet stretch, then an overflow spike, repeat
    EVENT_PERIOD = 2.5       # seconds between fake events -- cycles through every kind in turn

    # One example per event kind, in table order (PROTOCOL.md's "Event
    # kinds" section) -- 'done'/'ask' get a plausible agent label so `a`
    # isn't always "".
    FAKE_EVENTS = [
        ("prompt", "", "you: rerun the flash step"),
        ("tool", "", "Bash: pio run -t upload"),
        ("agent", "", "spawn firmware: Add pips"),
        ("done", "firmware", "firmware finished"),
        ("ask", "", "asks: which panel shape?"),
        ("skill", "", "skill: new-firmware"),
        ("todo", "", "todo: wire up the event feed"),
        ("web", "", "web: docs.waveshare.com"),
        ("reply", "", "Flashed and running."),
        ("err", "", "Bash failed: exit 1"),
        ("model", "", "model -> Opus 5"),
        ("compact", "", "context compacted"),
    ]

    def __init__(self, seed: int = 42):
        self.rng = random.Random(seed)
        self.seq = 0
        self._next_event_idx = 0
        self._last_event_slot = -1

    def _state_at(self, t: float):
        tt = t % self.CYCLE
        acc = 0.0
        for name, dur in self.STATE_SEGMENTS:
            if tt < acc + dur:
                return name, tt - acc
            acc += dur
        name, dur = self.STATE_SEGMENTS[-1]
        return name, dur

    def _roster_at(self, t: float, main_state: str) -> tuple:
        """(ag, agn, agi) -- independent of the state cycle above, on its
        own ROSTER_PERIOD: a triangular 0->4->0 ramp of OTHER live chats, a
        quiet stretch alone, then a deliberate overflow spike (agn well
        past the 12-char `ag` cap) to exercise the firmware's '+N' marker,
        then back. The highlight walks along the row on its own slower
        cadence so a capture exercises every `agi` position, not just 0.

        Empties out entirely while offline, same as the real bridge (no
        session selected -> nothing to draw a roster from)."""
        if main_state == "offline":
            return "", 0, -1
        phase = t % self.ROSTER_PERIOD
        if phase < 20.0:
            half = 10.0
            tri = phase if phase < half else (20.0 - phase)
            others = int(round(tri / half * 4))
        elif phase < 30.0:
            others = 0
        elif phase < 36.0:
            others = 14  # overflow: agn (15) > AGENT_ROSTER_CAP (12)
        else:
            others = 0
        # The selected chat's own state leads; the rest are a plausible mix
        # of busy / quiet / asking, ordered busy-first the way
        # MultiSessionTracker.session_roster orders the real thing.
        other_pattern = ("b", "b", "q", "i")
        chars = [roster_char(main_state)]
        chars += [other_pattern[i % len(other_pattern)] for i in range(others)]
        ag = "".join(chars[:AGENT_ROSTER_CAP])
        agi = int(t // 4.0) % len(ag) if ag else -1
        return ag, len(chars), agi

    def poll_events(self, t: float) -> list:
        """[(kind, agent_label, text), ...] -- at most one per EVENT_PERIOD,
        cycling through FAKE_EVENTS in order so a long enough run (or
        scripts/demo-tour.txt) exercises every kind."""
        slot = int(t // self.EVENT_PERIOD)
        if slot == self._last_event_slot:
            return []
        self._last_event_slot = slot
        kind, label, text = self.FAKE_EVENTS[self._next_event_idx % len(self.FAKE_EVENTS)]
        self._next_event_idx += 1
        return [(kind, label, text)]

    def snapshot(self, t: float, now_local: datetime) -> dict:
        self.seq += 1
        loop = int(t // self.CYCLE)
        state, t_in_state = self._state_at(t)

        ctx_phase = t % self.CTX_PERIOD
        ctx = 12 + (ctx_phase / self.CTX_PERIOD) * 83 + self.rng.uniform(-1.5, 1.5)
        ctx = max(0.0, min(100.0, ctx))

        h5 = 30 + 20 * math.sin(t / 47.0) + self.rng.uniform(-2, 2)
        wk = 45 + 15 * math.sin(t / 91.0 + 1.3) + self.rng.uniform(-2, 2)
        h5, wk = max(0.0, min(100.0, h5)), max(0.0, min(100.0, wk))

        md = MODEL_BADGES_FAKE[loop % len(MODEL_BADGES_FAKE)]
        pj = "waveshare"

        if state == "active":
            slot = int(t_in_state // 3.0)
            tl = TOOL_NAMES_FAKE[(slot + loop) % len(TOOL_NAMES_FAKE)]
            ta = int(t_in_state % 3.0)
            tps = max(0, int(45 + 30 * math.sin(t * 1.7) + self.rng.uniform(-8, 8)))
            idle = int(t_in_state) % 5
        elif state == "waiting":
            tl = TOOL_NAMES_FAKE[loop % len(TOOL_NAMES_FAKE)]
            ta = int(t_in_state) + 3
            tps = 0
            idle = int(t_in_state) + 3
        elif state == "question":
            tl = "AskUserQuestion"
            ta = int(t_in_state) + 3
            tps = 0
            idle = int(t_in_state) + 3
        elif state == "idle":
            tl = TOOL_NAMES_FAKE[loop % len(TOOL_NAMES_FAKE)]
            ta = int(t_in_state) + 300
            tps = 0
            idle = int(t_in_state) + 300
        else:  # offline
            tl, ta, tps = "", 0, 0
            idle = int(t_in_state) + 600

        h5r = fmt_clock_time(now_local + timedelta(hours=5))
        days_ahead = ((6 - now_local.weekday()) % 7) + 1  # a plausible weekly reset, next week
        wkr_dt = now_local + timedelta(days=days_ahead)
        wkr = f"{wkr_dt.strftime('%a')} {fmt_clock_time(wkr_dt)}"

        # Ring-colour tiers: computed through the real pace_tier()/
        # context_tier() (same guards, same ratio bands the live path uses),
        # fed a synthetic "reset time" that sweeps a full window every
        # PACE_DEMO_PERIOD seconds -- decorrelated between the two rings (an
        # offset phase for wk) so the demo visibly cycles through all three
        # tiers on each ring independently, rather than tying colour to the
        # h5/wk sine waves above (which have no real elapsed-window meaning
        # to pace against).
        h5_frac = (t % self.PACE_DEMO_PERIOD) / self.PACE_DEMO_PERIOD
        wk_frac = ((t + 13.0) % self.PACE_DEMO_PERIOD) / self.PACE_DEMO_PERIOD
        h5_reset = now_local + timedelta(seconds=(1.0 - h5_frac) * FIVE_HOUR_WINDOW_SECONDS)
        wk_reset = now_local + timedelta(seconds=(1.0 - wk_frac) * SEVEN_DAY_WINDOW_SECONDS)
        h5c = pace_tier(int(round(h5)), h5_reset, FIVE_HOUR_WINDOW_SECONDS, now_local)
        wkc = pace_tier(int(round(wk)), wk_reset, SEVEN_DAY_WINDOW_SECONDS, now_local)
        ctxc = context_tier(ctx)

        ag, agn, agi = self._roster_at(t, state)

        return dict(
            st=state, md=md, pj=pj, tl=tl, ta=ta, tps=tps,
            ctx=int(round(ctx)), h5=int(round(h5)), wk=int(round(wk)),
            h5r=h5r, wkr=wkr, idle=idle, seq=self.seq,
            wkc=wkc, h5c=h5c, ctxc=ctxc, ag=ag, agn=agn, agi=agi,
        )


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

class FileOutput:
    """Appends lines to a plain file. Opened with newline='\\n' so Windows'
    text-mode CRLF translation never touches the wire format, and in append
    mode so a concurrent tailing reader (the sim's --serial-tail) is not
    locked out."""

    def __init__(self, path: str):
        self.path = path
        self.f = open(path, "a", encoding="ascii", newline="\n")

    def write(self, line: str) -> None:
        try:
            self.f.write(line + "\n")
            self.f.flush()
        except OSError as e:
            eprint(f"[bridge] file output error: {e}")

    def describe(self) -> str:
        return f"file:{self.path}"

    def close(self) -> None:
        try:
            self.f.close()
        except Exception:
            pass


class StdoutOutput:
    def write(self, line: str) -> None:
        print(line, flush=True)

    def describe(self) -> str:
        return "stdout"

    def close(self) -> None:
        pass


class ScriptOutput:
    """Writes the sim's --serial-in format: '<ms> <json>' per line, ms being
    elapsed time since the bridge started."""

    def __init__(self, path: str):
        self.f = open(path, "w", encoding="ascii", newline="\n")

    def write(self, ms: int, line: str) -> None:
        self.f.write(f"{ms} {line}\n")
        self.f.flush()

    def close(self) -> None:
        try:
            self.f.close()
        except Exception:
            pass


def classify_serial_error(e: Exception) -> str:
    """A one-line, actionable hint for a serial open/write failure. pyserial
    doesn't expose distinct exception types for "no such port" vs. "port
    busy" on Windows -- both raise SerialException wrapping an OSError whose
    original repr is embedded in the message text -- so this matches on
    that text rather than the exception's class."""
    text = str(e)
    if "FileNotFoundError" in text or "cannot find the file" in text:
        return "that port doesn't exist -- check the name (Device Manager, or `pio device list`) and that the board is plugged in"
    if "PermissionError" in text or "Access is denied" in text or "Errno 13" in text:
        return "that port is busy -- close whatever else has it open (Arduino Serial Monitor, another bridge instance, PlatformIO) and retry"
    return "check the port name and that nothing else has it open"


# Cap on the reconnect backoff (seconds). This board's native USB-Serial/JTAG
# auto-reset circuit means a genuine drop is usually the board itself
# rebooting (brief re-enumeration), which is done well within a few seconds
# -- capping low keeps "python says can't connect" from lingering minutes
# after the board is already back, the way an escalating-to-30s backoff did.
SERIAL_BACKOFF_MAX = 5.0
SERIAL_BACKOFF_INITIAL = 0.5

# This board's USB identity (see CLAUDE.md "Hardware quick reference").
# Windows does not guarantee the same COM number survives a re-enumeration --
# observed firsthand in one session: COM5 -> COM4 (after a reflash) -> COM5
# again (no reflash involved). A --port pinned to one of those would then
# retry a port that is never coming back, forever. BOARD_HWID lets SerialOutput
# find the same physical board again under a new number instead.
BOARD_HWID = "VID:PID=303A:1001"


class SerialOutput:
    """Writes to a real serial port at 115200 8N1, reconnecting with backoff
    if the port drops. pyserial is imported lazily so it's only required
    when --port is actually used."""

    def __init__(self, port: str, baud: int = 115200):
        self.port_name = port
        self.baud = baud
        self.ser = None
        self.backoff = SERIAL_BACKOFF_INITIAL
        self.next_attempt = 0.0
        self._serial = self._import_serial()
        self._connect()

    def _import_serial(self):
        try:
            import serial  # noqa: PLC0415
            return serial
        except ImportError:
            eprint("[bridge] --port requires pyserial, which isn't installed. Fix: pip install pyserial")
            sys.exit(2)

    def _open_without_reset(self):
        """Opens the port with DTR high and RTS low, the same way
        tools/flash_ota.py does.

        DTR has to be high: the firmware's Serial is TinyUSB CDC, which
        discards everything the board writes while the host holds DTR low, so
        with it low a tap's `{"t":"login"}` never arrives. RTS stays low:
        USBCDC reboots into the bootloader only on a particular sequence of
        DTR/RTS changes that includes RTS going high (arduino-esp32
        USBCDC.cpp), so opening like this doesn't reset the board. pyserial's
        default open() raises both, which is why they're set by hand."""
        ser = self._serial.Serial()
        ser.port = self.port_name
        ser.baudrate = self.baud
        ser.timeout = 0
        ser.dsrdtr = False
        ser.rtscts = False
        ser.dtr = True
        ser.rts = False
        ser.open()
        self._rx = b""
        self._heard_board = False
        return ser

    def _find_board_port(self, exclude: str) -> "str | None":
        """Scans for a serial port matching this board's VID:PID, other than
        `exclude` (the port that just failed to open). Used so a --port that
        was valid at launch keeps working after the board re-enumerates under
        a different COM number (see BOARD_HWID comment)."""
        try:
            from serial.tools import list_ports  # noqa: PLC0415
        except ImportError:
            return None
        for p in list_ports.comports():
            if p.device != exclude and BOARD_HWID.lower() in (p.hwid or "").lower():
                return p.device
        return None

    def _connect(self) -> None:
        now = time.monotonic()
        if now < self.next_attempt:
            return
        try:
            self.ser = self._open_without_reset()
            self.backoff = SERIAL_BACKOFF_INITIAL
            eprint(f"[bridge] serial connected on {self.port_name}")
            return
        except Exception as e:
            first_err = e

        found = self._find_board_port(exclude=self.port_name)
        if found:
            eprint(f"[bridge] {self.port_name} not found, but board detected on {found} -- switching")
            old_port = self.port_name
            self.port_name = found
            try:
                self.ser = self._open_without_reset()
                self.backoff = SERIAL_BACKOFF_INITIAL
                eprint(f"[bridge] serial connected on {self.port_name}")
                return
            except Exception as e:
                first_err = e
                self.port_name = old_port  # keep retrying the originally configured name

        eprint(f"[bridge] can't open {self.port_name}: {classify_serial_error(first_err)} (retrying in {self.backoff:.0f}s)")
        self.ser = None
        self.next_attempt = now + self.backoff
        self.backoff = min(self.backoff * 2, SERIAL_BACKOFF_MAX)

    def write(self, line: str) -> None:
        if self.ser is None:
            self._connect()
            if self.ser is None:
                return
        try:
            self.ser.write((line + "\n").encode("ascii"))
        except Exception as e:
            eprint(f"[bridge] serial write failed: {e}; will reconnect")
            try:
                self.ser.close()
            except Exception:
                pass
            self.ser = None
            self.next_attempt = time.monotonic() + self.backoff
            self.backoff = min(self.backoff * 2, SERIAL_BACKOFF_MAX)

    def read_lines(self) -> list:
        """Complete lines the board has sent since the last call (non-blocking;
        the port is opened with timeout=0). Most of it is the firmware's own
        debug output -- callers pick out the JSON requests (see
        parse_board_request) and ignore the rest."""
        if self.ser is None:
            return []
        try:
            n = self.ser.in_waiting
            chunk = self.ser.read(n) if n else b""
        except Exception:
            return []  # write() notices a dead port and handles the reconnect
        if not chunk:
            return []
        self._rx = getattr(self, "_rx", b"") + chunk
        *lines, self._rx = self._rx.split(b"\n")
        if len(self._rx) > 4096:  # no newline in sight: drop, don't grow forever
            self._rx = b""
        if lines and not getattr(self, "_heard_board", False):
            # Once per connection: proof in the log that the board -> PC
            # direction works, which taps depend on.
            self._heard_board = True
            eprint(f"[bridge] receiving from the board on {getattr(self, 'port_name', '?')}")
        return [l.decode("ascii", "replace").strip() for l in lines]

    def describe(self) -> str:
        return f"serial:{self.port_name}@{self.baud}"

    def close(self) -> None:
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# CLI / main loop
# ---------------------------------------------------------------------------

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="claude_usage_bridge.py",
        description=(
            "Gathers Claude Code usage state on this PC and emits newline-delimited "
            "JSON snapshots per usage-display/PROTOCOL.md, driving either the "
            "real board (--port) or the desktop simulator (--out)."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--out", metavar="FILE", help="append JSON lines to FILE (drives the sim's --serial-tail)")
    p.add_argument("--port", metavar="COMx", help="write JSON lines to a serial port at 115200 8N1 (the real board)")
    p.add_argument("--stdout", action="store_true", help="echo JSON lines to stdout, for debugging")
    p.add_argument(
        "--script", metavar="FILE",
        help="also write the sim's --serial-in timestamped format ('<ms> <json>' per line) to FILE",
    )
    p.add_argument("--fake", action="store_true", help="generate a plausible synthetic stream; reads/calls nothing real")
    p.add_argument("--seed", type=int, default=42, help="RNG seed for --fake (deterministic for a given seed + tick timing)")
    p.add_argument("--tick-ms", type=int, default=250, help="snapshot interval in milliseconds")
    p.add_argument("--duration", type=float, default=None, help="stop automatically after this many seconds (default: run forever)")
    p.add_argument(
        "--usage-interval", type=float, default=USAGE_INTERVAL_DEFAULT,
        help=f"seconds between OAuth usage-endpoint polls (floor {USAGE_INTERVAL_MIN:.0f}s is enforced regardless)",
    )
    p.add_argument(
        "--projects-root", default=str(Path.home() / ".claude" / "projects"),
        help="root directory to scan for session transcripts",
    )
    p.add_argument(
        # default=None: "not passed" means ClauDesk's own login plus the
        # read-only stand-in, which a single path can't express. See
        # resolve_login().
        "--credentials", metavar="FILE", default=None,
        help="use this .credentials.json as the only login: it is renewed and written in place, and "
             f"signing in replaces it. Unset here means ClauDesk's own login in {CLAUDESK_CONFIG_DIR}, "
             "with Claude Code's current access token read (never renewed) until that exists",
    )
    p.add_argument("--cli-version", default=None, help="override the 'claude-code/<version>' User-Agent value (default: `claude --version`)")
    p.add_argument("--no-usage", action="store_true", help="skip OAuth usage-endpoint polling entirely; h5/wk always report -1 (live mode only)")
    p.add_argument(
        # default=None (not SESSION_MODE_DEFAULT): tray.py distinguishes
        # "not passed" from "the default value" to implement explicit-flag >
        # persisted-config > default precedence. See run_loop() for where
        # None actually resolves to SESSION_MODE_DEFAULT.
        "--session-mode", choices=list(VALID_SESSION_MODES), default=None,
        help="which live session to display when several are running at once (live mode only): "
             "priority = whichever most needs attention (question > waiting > active > idle); "
             "rotate = cycle on a timer; pinned = always one specific session (--pin). "
             f"Unset here means '{SESSION_MODE_DEFAULT}', unless tray.py has a persisted choice",
    )
    p.add_argument(
        "--rotate-interval", type=float, default=None,
        help=f"seconds between switches in --session-mode rotate. Unset here means {ROTATE_INTERVAL_DEFAULT}",
    )
    p.add_argument("--pin", metavar="PROJECT", default=None, help="project name to show in --session-mode pinned")
    p.add_argument(
        # default=None for the same reason as --session-mode: tray.py needs
        # "not passed" to resolve explicit flag > persisted config > default.
        "--pet", choices=list(PET_IDS), default=None,
        help=f"desk pet shown on the board. Unset here means '{PET_DEFAULT}', unless tray.py has a persisted choice",
    )
    p.add_argument(
        "--session-max-age", type=float, default=SESSION_MAX_AGE_DEFAULT,
        help="ignore session transcripts untouched for longer than this many seconds "
             "(bounds how far back 'a currently live session' reaches)",
    )
    p.add_argument(
        "--context-limit", type=int, default=None, metavar="TOKENS",
        help="force the context-window size (tokens) used to compute ctx%%, overriding "
             "auto-detection entirely, for every session (live mode only)",
    )
    p.add_argument(
        "--agent-max-age", type=float, default=AGENT_MAX_AGE_DEFAULT,
        help="drop a subagent from the roster (ag/agn) once its transcript has been "
             "untouched for this many seconds (live mode only)",
    )

    args = p.parse_args(argv)
    if not (args.out or args.port or args.stdout or args.script):
        p.error("need at least one output: --out, --port, --stdout, or --script")
    if args.session_mode == "pinned" and not args.pin:
        p.error("--session-mode pinned requires --pin <project>")
    return args


def build_outputs(args: argparse.Namespace) -> list:
    outputs = []
    if args.out:
        outputs.append(FileOutput(args.out))
    if args.port:
        outputs.append(SerialOutput(args.port))
    if args.stdout:
        outputs.append(StdoutOutput())
    return outputs


# ---------------------------------------------------------------------------
# Sign-in: board/tray -> bridge "please sign me in" requests
# ---------------------------------------------------------------------------

# LoginLauncher.state, which is also the snapshot's `lg` value.
LOGIN_NONE = ""
LOGIN_OPENING = "open"
LOGIN_WAITING = "wait"
LOGIN_OK = "ok"
LOGIN_FAILED = "fail"

# How long `open` is reported for even if the outcome is known sooner, so the
# board sees every attempt start (that is how it knows a tap was heard).
LOGIN_OPENING_SECONDS = 1.5
LOGIN_OK_SECONDS = 5.0       # how long `ok` is reported before going back to ""
LOGIN_TIMEOUT_SECONDS = 600.0  # give up on a sign-in nobody finishes


def parse_board_request(line: str) -> Optional[str]:
    """The request type of a board -> bridge line (`{"t":"login"}` -> "login"),
    or None for anything else -- the same serial stream carries the firmware's
    plain-text debug output, which must never be mistaken for a request."""
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    t = obj.get("t") if isinstance(obj, dict) else None
    return t if t in ("login",) else None


class LoginLauncher:
    """Runs `claude auth login` for the login ClauDesk owns, and tracks how it
    is going. The CLI gets its own console window: it opens the browser, and
    the console is there if it falls back to asking for a pasted code. It is
    pointed at the login's directory with CLAUDE_CONFIG_DIR, set for that child
    process only, and writes the credentials file there itself.

    request() may be called from any thread. Everything else happens in
    update(), on the bridge loop's thread -- the thread that also renews the
    login, so a renewal can never be mistaken for a finished sign-in.
    `popen`, `which` and `clock` are test seams."""

    def __init__(self, credentials_path: Optional[Path] = None, popen=None, which=None, clock=time.monotonic):
        self.credentials_path = Path(credentials_path or CLAUDESK_CONFIG_DIR / CREDENTIALS_FILENAME)
        self._popen = popen or subprocess.Popen
        self._which = which or shutil.which
        self._clock = clock
        self._lock = threading.Lock()
        self._state = LOGIN_NONE
        self._since = 0.0        # clock() when _state was entered
        self._started = 0.0      # clock() when this attempt was requested
        self._outcome: Optional[tuple] = None  # (state, detail), held back until `open` was shown
        self._proc = None
        self._before: Optional[tuple] = None
        self.detail = ""         # why the last attempt failed, for people

    @property
    def state(self) -> str:
        return self._state

    @property
    def in_progress(self) -> bool:
        return self._state in (LOGIN_OPENING, LOGIN_WAITING)

    def request(self, source: str = "request") -> bool:
        """Ask for a sign-in. Returns False if one is already in progress --
        the only thing that blocks another, so a failed one can be retried at
        once."""
        with self._lock:
            if self.in_progress:
                eprint(f"[bridge] sign-in requested ({source}) but one is already in progress; ignoring")
                return False
            self._outcome = self._proc = None
            self.detail = ""
            self._started = self._clock()
            self._set(LOGIN_OPENING)
        eprint(f"[bridge] sign-in requested ({source})")
        return True

    def reset(self) -> None:
        """Forget a failed attempt: the login got fixed some other way."""
        with self._lock:
            if self._state == LOGIN_FAILED:
                self._set(LOGIN_NONE)

    def update(self) -> str:
        """Advance the current attempt; call once per loop tick. Returns state."""
        with self._lock:
            now = self._clock()
            if self._state == LOGIN_OK and now - self._since >= LOGIN_OK_SECONDS:
                self._set(LOGIN_NONE)
            if not self.in_progress:
                return self._state

            if self._outcome is None:
                self._outcome = self._start() if self._proc is None else self._check(now)
            if now - self._started < LOGIN_OPENING_SECONDS:
                return self._state
            if self._outcome is not None:
                state, self.detail = self._outcome
                self._outcome = self._proc = None
                self._set(state)
                eprint("[bridge] signed in to Claude" if state == LOGIN_OK
                       else f"[bridge] sign-in failed: {self.detail}")
            elif self._state == LOGIN_OPENING:
                self._set(LOGIN_WAITING)
            return self._state

    def _set(self, state: str) -> None:
        self._state = state
        self._since = self._clock()

    def _tokens(self) -> Optional[tuple]:
        oauth = read_login(self.credentials_path)
        return (oauth.get("accessToken"), oauth.get("refreshToken")) if oauth else None

    def _start(self) -> Optional[tuple]:
        """Start the CLI. None if it's running, else the failed outcome."""
        config_dir = self.credentials_path.parent
        if self.credentials_path.name != CREDENTIALS_FILENAME:
            return LOGIN_FAILED, f"Claude can only sign in to a file named {CREDENTIALS_FILENAME}"
        exe = self._which("claude")
        if exe is None:
            return LOGIN_FAILED, "the claude command isn't on PATH"
        env = dict(os.environ)
        if config_dir == CLAUDE_CODE_CONFIG_DIR:
            # Claude Code's default directory: naming it explicitly would move
            # where the CLI looks for its other settings.
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
        self._before = self._tokens()
        try:
            config_dir.mkdir(parents=True, exist_ok=True)
            self._proc = self._popen([exe, "auth", "login", "--claudeai"], env=env, **kwargs)
        except OSError as e:
            return LOGIN_FAILED, f"couldn't start claude ({type(e).__name__})"
        eprint(f"[bridge] started `claude auth login` for {config_dir}")
        return None

    def _check(self, now: float) -> Optional[tuple]:
        """The outcome of a running sign-in, or None while it's undecided."""
        exited = self._proc.poll() is not None  # before reading the file: the CLI saves, then exits
        tokens = self._tokens()
        if tokens is not None and tokens != self._before:
            return LOGIN_OK, ""
        if exited:
            return LOGIN_FAILED, "the sign-in window closed before finishing"
        if now - self._started >= LOGIN_TIMEOUT_SECONDS:
            try:
                self._proc.terminate()
            except OSError:
                pass
            return LOGIN_FAILED, f"not finished within {LOGIN_TIMEOUT_SECONDS / 60:.0f} minutes"
        return None


def run_loop(
    args, outputs, script_writer=None, on_snapshot=None, stop_event=None, should_emit=None,
    get_session_mode=None, get_pin_project=None, on_sessions=None, get_pet=None,
    on_usage_problem=None, login_launcher=None, on_login_ends=None,
) -> int:
    """The core emit loop. main() (the CLI entry point) is a thin wrapper
    around this; tray.py's worker thread calls it directly so it can hook
    in without duplicating any of the fake/live snapshot-building logic.

    All extra parameters are optional and no-ops by default, so the CLI
    path (main()) behaves exactly as before:
      - on_snapshot(snap): called once per tick, right after outputs are
        (maybe) written, with the Snapshot just produced.
      - stop_event: a threading.Event; if given, checked once per tick and
        also used in place of time.sleep() so a stop request wakes the loop
        immediately instead of waiting out the rest of the tick.
      - should_emit: a zero-arg callable; if given and it returns False for
        a tick, that tick's line is *not* written to outputs/script_writer
        (on_snapshot still fires) -- this is tray.py's "pause emitting".
      - get_session_mode / get_pin_project: zero-arg callables; if given,
        polled once per tick (live mode only) and applied to the session
        tracker, so the tray's mode/pin submenus take effect without a
        worker restart. args.session_mode/args.pin still seed the starting
        values.
      - get_pet: zero-arg callable; if given, polled once per tick (fake and
        live) for the `pet` snapshot key; otherwise args.pet (or PET_DEFAULT).
      - on_sessions(list): called once per tick (live mode only) with
        MultiSessionTracker.list_sessions()'s current result, so a caller
        like tray.py can keep a "Pin session" submenu in sync.
      - on_usage_problem(str|None): called once per tick (live mode, usage
        polling on) with UsagePoller.problem, so tray.py can notify when the
        5h/weekly rings stop being real.
      - on_login_ends(float|None): called once per tick (same conditions) with
        UsagePoller.login_ends_at, so tray.py can warn before the login ends.
      - login_launcher: the LoginLauncher that `{"t":"login"}` requests read
        back from the board go to (tray.py passes its own, so its menu item
        and the board share one sign-in at a time); a private one is made if
        not given.

    Events (`t":"e"`): one EventQueue is shared by every tick of this run
    (fake or live), so its `id` is monotonic and its overflow/drain-cap
    behavior (PROTOCOL.md's emission rules) is exercised identically by
    both -- only *detection* differs between fake and live.
    """
    tick = max(args.tick_ms, 50) / 1000.0
    start_mono = time.monotonic()
    event_queue = EventQueue()
    login = resolve_login(args)
    if login_launcher is None:
        login_launcher = LoginLauncher(login.own)

    if args.fake:
        gen = FakeGenerator(seed=args.seed)
        tracker = None
        poller = None
        sub_roster = None
    else:
        gen = None
        # When run_loop is driven by tray.py, args.session_mode/args.pin have
        # already been set to the tray's own precedence-resolved values
        # (explicit CLI flag > persisted tray config > default) before this
        # runs -- resolve_session_settings()'s None-fallback only actually
        # applies for the plain-CLI path and the very first tray tick before
        # that happens.
        session_mode, rotate_interval = resolve_session_settings(args)
        tracker = MultiSessionTracker(
            Path(args.projects_root),
            mode=session_mode,
            rotate_interval=rotate_interval,
            pin_project=getattr(args, "pin", None),
            max_age=getattr(args, "session_max_age", SESSION_MAX_AGE_DEFAULT),
            context_limit_override=getattr(args, "context_limit", None),
        )
        poller = None if args.no_usage else UsagePoller(
            interval=args.usage_interval,
            credentials_path=login.own,
            shared_credentials_path=login.shared,
            cli_version=get_cli_version(args.cli_version),
        )
        sub_roster = SubagentRoster(max_age=getattr(args, "agent_max_age", AGENT_MAX_AGE_DEFAULT))

    mode = "fake" if args.fake else "live"
    out_desc = [o.describe() for o in outputs]
    eprint(f"[bridge] starting ({mode} mode); outputs={out_desc}" + (f", script={args.script}" if args.script else ""))

    seq = 0
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                eprint("[bridge] stop requested, shutting down")
                break

            loop_start = time.monotonic()
            elapsed = loop_start - start_mono

            was_signing_in = login_launcher.in_progress
            login_state = login_launcher.update()

            pet = (get_pet() if get_pet is not None else None) or getattr(args, "pet", None)
            if pet not in PET_IDS:
                pet = PET_DEFAULT

            if args.fake:
                now_local = datetime.now().astimezone()
                snap = Snapshot(**gen.snapshot(elapsed, now_local), pet=pet, lg=login_state)
                for kind, label, text in gen.poll_events(elapsed):
                    event_queue.push(kind, label, text)
            else:
                if get_session_mode is not None:
                    m = get_session_mode()
                    if m:
                        tracker.set_mode(m)
                if get_pin_project is not None:
                    tracker.set_pin(get_pin_project())
                if poller is not None:
                    if was_signing_in and login_state == LOGIN_OK:
                        poller.poll_soon()
                    # Not during a sign-in: renewing the old login while the
                    # CLI is replacing it could overwrite the new one.
                    if not login_launcher.in_progress:
                        needed_sign_in = poller.auth_needed
                        poller.maybe_poll(loop_start)
                        if needed_sign_in and not poller.auth_needed:
                            login_launcher.reset()
                now_utc = datetime.now(timezone.utc)
                chosen, events_by_path = tracker.poll_and_select(loop_start, now_utc)
                if chosen is None:
                    derived = dict(st="offline", md="", pj="", tl="", ta=0, tps=0, ctx=0, idle=0)
                else:
                    derived = chosen.derive(now_utc)
                    # Only the SELECTED session's events count -- every live
                    # session is polled every tick (for st/list_sessions),
                    # but PROTOCOL.md is explicit that events come from the
                    # selected session (and its subagents) only.
                    for kind, text in events_by_path.get(chosen.path, []):
                        event_queue.push(kind, "", text)
                seq += 1
                h5, wk = (poller.h5, poller.wk) if poller else (-1, -1)
                h5r, wkr = (poller.h5r, poller.wkr) if poller else ("", "")
                h5c, wkc = poller.tiers(now_utc) if poller else (0, 0)
                ctxc = context_tier(derived["ctx"])

                sub_events = sub_roster.refresh(chosen.path if chosen is not None else None)
                for label, kind, text in sub_events:
                    event_queue.push(kind, label, text)
                ag, agn, agi = tracker.session_roster(now_utc, chosen)

                snap = Snapshot(
                    st=derived["st"], md=derived["md"], pj=derived["pj"],
                    tl=derived["tl"], ta=derived["ta"], tps=derived["tps"],
                    ctx=derived["ctx"], h5=h5, wk=wk,
                    h5r=h5r, wkr=wkr, idle=derived["idle"], seq=seq,
                    wkc=wkc, h5c=h5c, ctxc=ctxc, ag=ag, agn=agn, agi=agi,
                    pet=pet, au=1 if (poller is not None and poller.auth_needed) else 0,
                    lg=login_state,
                )
                if on_sessions is not None:
                    on_sessions(tracker.list_sessions(now_utc))
                if on_usage_problem is not None and poller is not None:
                    on_usage_problem(poller.problem)
                if on_login_ends is not None and poller is not None:
                    on_login_ends(poller.login_ends_at)

            events_to_emit = event_queue.drain(EVENTS_PER_TICK)
            line = snap.to_line()
            if should_emit is None or should_emit():
                for o in outputs:
                    o.write(line)
                    for ev in events_to_emit:
                        o.write(event_to_line(ev))
                if script_writer:
                    ms = int(elapsed * 1000)
                    script_writer.write(ms, line)
                    for ev in events_to_emit:
                        script_writer.write(ms, event_to_line(ev))
            if on_snapshot is not None:
                on_snapshot(snap)

            for o in outputs:
                for rx in (o.read_lines() if hasattr(o, "read_lines") else ()):
                    if parse_board_request(rx) == "login":
                        login_launcher.request("device tap")

            if args.duration is not None and elapsed >= args.duration:
                break

            spent = time.monotonic() - loop_start
            sleep_for = max(0.0, tick - spent)
            if stop_event is not None:
                stop_event.wait(sleep_for)  # wakes early if stop is requested mid-tick
            else:
                time.sleep(sleep_for)
    except KeyboardInterrupt:
        eprint("[bridge] interrupted, shutting down")
    finally:
        for o in outputs:
            o.close()
        if script_writer:
            script_writer.close()
        if tracker is not None:
            tracker.close()
        if sub_roster is not None:
            sub_roster.close()

    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    outputs = build_outputs(args)
    script_writer = ScriptOutput(args.script) if args.script else None
    return run_loop(args, outputs, script_writer)


if __name__ == "__main__":
    sys.exit(main())
