#!/usr/bin/env python3
"""Unit tests for MultiSessionTracker: the subagent-exclusion bug fix, the
priority/rotate/pinned session-selection modes, and the "question" state
(and its precedence over "waiting").

Everything here is driven by synthetic transcript files under a temp
directory -- no real ~/.claude/projects files are read, and no live board
is touched. Run with:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic transcript fixtures
# ---------------------------------------------------------------------------

def write_transcript(path: Path, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def human(ts: datetime, cwd: str) -> dict:
    return {"type": "user", "timestamp": ts.isoformat(), "cwd": cwd, "origin": {"kind": "human"}, "message": {"content": "hi"}}


def assistant(ts: datetime, cwd: str, model: str = "claude-sonnet-5", stop_reason: str = "end_turn", msg_id: str = "m1", tool_name: str = None) -> dict:
    content = [{"type": "tool_use", "name": tool_name, "id": "t1", "input": {}}] if tool_name else [{"type": "text", "text": "ok"}]
    return {
        "type": "assistant", "timestamp": ts.isoformat(), "cwd": cwd,
        "message": {
            "model": model, "id": msg_id, "stop_reason": stop_reason,
            "usage": {"input_tokens": 5, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            "content": content,
        },
    }


def tool_result(ts: datetime, cwd: str, tool_use_id: str) -> dict:
    """The shape Claude Code actually records for an answered
    AskUserQuestion/ExitPlanMode: a "user" entry with no "origin" key at
    all (unlike a genuine typed prompt, see human() above) -- verified
    against a real transcript, see SessionState._detect_question_answered's
    docstring."""
    return {
        "type": "user", "timestamp": ts.isoformat(), "cwd": cwd,
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id, "is_error": False, "content": "answer"}]},
    }


BASE = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)


class SessionSelectionTestBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        # addCleanup (not tearDown) so registration order controls ordering:
        # cleanups run LIFO, and make_tracker() registers tracker.close()
        # *after* this, so trackers release their file handles before the
        # tempdir tries to delete them -- Windows can't unlink an open file.
        self.addCleanup(self._tmpdir.cleanup)

    def make_tracker(self, **kwargs) -> bridge.MultiSessionTracker:
        tracker = bridge.MultiSessionTracker(self.root, **kwargs)
        self.addCleanup(tracker.close)  # each SessionState holds an open file handle
        return tracker


# ---------------------------------------------------------------------------
# The bug fix: never select a subagent transcript
# ---------------------------------------------------------------------------

class SubagentExclusionTests(SessionSelectionTestBase):
    def test_is_subagent_transcript_detects_nested_subagents_dir(self):
        self.assertTrue(bridge.is_subagent_transcript(Path("projects/foo/uuid/subagents/agent-x.jsonl")))
        self.assertTrue(bridge.is_subagent_transcript(Path("C:/a/b/subagents/c/agent.jsonl")))
        self.assertFalse(bridge.is_subagent_transcript(Path("projects/foo/uuid.jsonl")))
        self.assertFalse(bridge.is_subagent_transcript(Path("projects/subagents-tool/uuid.jsonl")))  # a project literally named that -- not a subagents/ dir

    def test_subagent_transcript_never_becomes_a_candidate_even_when_newest(self):
        """Direct regression test for the hardware bug: with a team of
        subagents running, a subagent's transcript is frequently the most
        recently modified *.jsonl in the whole tree. It must never be
        selected -- exclusion happens at discovery (is_subagent_transcript,
        checked before any selection mode ever sees the candidate list), so
        this holds no matter which mode is active; 'priority' here is just
        the default."""
        main_path = self.root / "foo" / "sess-a.jsonl"
        sub_path = self.root / "foo" / "sess-a" / "subagents" / "agent-x.jsonl"
        write_transcript(main_path, [human(BASE, "C:/foo"), assistant(BASE + timedelta(seconds=1), "C:/foo", model="claude-opus-5")])
        write_transcript(sub_path, [assistant(BASE + timedelta(seconds=100), "C:/foo", model="claude-sonnet-5", msg_id="sub1")])

        # Make the subagent file's mtime much newer than the main session's.
        now = __import__("time").time()
        import os
        os.utime(sub_path, (now, now))
        os.utime(main_path, (now - 120, now - 120))

        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()

        sessions = tracker.list_sessions(datetime.now(timezone.utc))
        self.assertEqual(len(sessions), 1, "the subagent transcript must never be a candidate")
        self.assertEqual(sessions[0]["project"], "foo")

        chosen = tracker.select(1000.0, datetime.now(timezone.utc))
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.project, "foo")
        self.assertEqual(chosen.model_id, "claude-opus-5", "must reflect the main session, never the subagent's model")


# ---------------------------------------------------------------------------
# priority mode
# ---------------------------------------------------------------------------

class PriorityModeTests(SessionSelectionTestBase):
    def build_three_sessions(self, now_utc: datetime) -> None:
        # waiting: turn ended 10s ago, no human reply since
        write_transcript(
            self.root / "proj-waiting" / "s.jsonl",
            [human(now_utc - timedelta(seconds=100), "C:/proj-waiting"), assistant(now_utc - timedelta(seconds=10), "C:/proj-waiting", stop_reason="end_turn")],
        )
        # active: mid tool-call, touched 1s ago -- more recent than waiting's last event
        write_transcript(
            self.root / "proj-active" / "s.jsonl",
            [human(now_utc - timedelta(seconds=50), "C:/proj-active"), assistant(now_utc - timedelta(seconds=1), "C:/proj-active", stop_reason="tool_use")],
        )
        # idle: 400s of silence
        write_transcript(
            self.root / "proj-idle" / "s.jsonl",
            [human(now_utc - timedelta(seconds=500), "C:/proj-idle"), assistant(now_utc - timedelta(seconds=400), "C:/proj-idle", stop_reason="end_turn")],
        )

    def test_waiting_beats_active_and_idle_even_when_less_recent(self):
        now_utc = BASE + timedelta(seconds=200)
        self.build_three_sessions(now_utc)
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-waiting")
        self.assertEqual(chosen.derive(now_utc)["st"], "waiting")

    def test_active_beats_idle_when_no_session_is_waiting(self):
        now_utc = BASE + timedelta(seconds=200)
        # Only active + idle this time.
        write_transcript(
            self.root / "proj-active" / "s.jsonl",
            [assistant(now_utc - timedelta(seconds=1), "C:/proj-active", stop_reason="tool_use")],
        )
        write_transcript(
            self.root / "proj-idle" / "s.jsonl",
            [assistant(now_utc - timedelta(seconds=400), "C:/proj-idle", stop_reason="end_turn")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-active")

    def test_ties_within_the_same_state_go_to_most_recent_activity(self):
        now_utc = BASE + timedelta(seconds=200)
        # Two idle sessions; proj-idle-newer was touched more recently.
        write_transcript(
            self.root / "proj-idle-older" / "s.jsonl",
            [assistant(now_utc - timedelta(seconds=1000), "C:/proj-idle-older", stop_reason="end_turn")],
        )
        write_transcript(
            self.root / "proj-idle-newer" / "s.jsonl",
            [assistant(now_utc - timedelta(seconds=400), "C:/proj-idle-newer", stop_reason="end_turn")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-idle-newer")


# ---------------------------------------------------------------------------
# stop_reason=="tool_use" on a human-input tool must read as "question"
# ---------------------------------------------------------------------------

class HumanInputToolStateTests(SessionSelectionTestBase):
    """Regression coverage for the bug where a session parked on
    AskUserQuestion/ExitPlanMode -- genuinely blocked on the human, and more
    specifically than an ordinary end-of-turn -- read as "active" (implying
    Claude is busy) because those tool calls end the turn with
    stop_reason=="tool_use", same as any ordinary agent-loop-resolved tool
    call. Fixed via the dedicated "question" state (PROTOCOL.md), which
    outranks "waiting" wherever both are compared."""

    def _session_after(self, now_utc, tool_name, elapsed_seconds):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(now_utc - timedelta(seconds=elapsed_seconds + 50), "C:/proj"),
            assistant(now_utc - timedelta(seconds=elapsed_seconds), "C:/proj", stop_reason="tool_use", tool_name=tool_name),
        ])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        return state

    def test_ask_user_question_reads_as_question_not_active(self):
        now_utc = BASE + timedelta(seconds=200)
        state = self._session_after(now_utc, "AskUserQuestion", elapsed_seconds=30)
        self.assertEqual(state.derive(now_utc)["st"], "question")

    def test_exit_plan_mode_reads_as_question_not_active(self):
        now_utc = BASE + timedelta(seconds=200)
        state = self._session_after(now_utc, "ExitPlanMode", elapsed_seconds=30)
        self.assertEqual(state.derive(now_utc)["st"], "question")

    def test_ordinary_tool_call_still_reads_as_active_while_pending(self):
        now_utc = BASE + timedelta(seconds=200)
        state = self._session_after(now_utc, "Bash", elapsed_seconds=30)
        self.assertEqual(state.derive(now_utc)["st"], "active")

    def test_ask_user_question_beats_a_merely_active_session_in_priority_mode(self):
        now_utc = BASE + timedelta(seconds=200)
        # proj-question: parked on AskUserQuestion 30s ago.
        write_transcript(
            self.root / "proj-question" / "s.jsonl",
            [human(now_utc - timedelta(seconds=80), "C:/proj-question"),
             assistant(now_utc - timedelta(seconds=30), "C:/proj-question", stop_reason="tool_use", tool_name="AskUserQuestion")],
        )
        # proj-active: an ordinary tool call, touched far more recently.
        write_transcript(
            self.root / "proj-active" / "s.jsonl",
            [human(now_utc - timedelta(seconds=50), "C:/proj-active"),
             assistant(now_utc - timedelta(seconds=1), "C:/proj-active", stop_reason="tool_use")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-question")
        self.assertEqual(chosen.derive(now_utc)["st"], "question")

    def test_question_beats_a_merely_waiting_session_in_priority_mode(self):
        """question outranks waiting too, not just active -- both mean
        "Claude is blocked on you", but a question is more specific."""
        now_utc = BASE + timedelta(seconds=200)
        write_transcript(
            self.root / "proj-question" / "s.jsonl",
            [human(now_utc - timedelta(seconds=80), "C:/proj-question"),
             assistant(now_utc - timedelta(seconds=30), "C:/proj-question", stop_reason="tool_use", tool_name="ExitPlanMode")],
        )
        # proj-waiting: an ordinary ended turn, touched far more recently.
        write_transcript(
            self.root / "proj-waiting" / "s.jsonl",
            [human(now_utc - timedelta(seconds=50), "C:/proj-waiting"),
             assistant(now_utc - timedelta(seconds=6), "C:/proj-waiting", stop_reason="end_turn")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-question")

    def test_a_later_ordinary_tool_call_clears_the_question_state(self):
        """A session must not read "question" forever after one
        AskUserQuestion -- once a later, ordinary turn ends (or is mid-
        flight), the question is resolved and must not keep outranking
        everything else."""
        now_utc = BASE + timedelta(seconds=200)
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="tool_use", tool_name="AskUserQuestion", msg_id="m1"),
            human(BASE + timedelta(seconds=2), "C:/proj"),
            # 8s: inside the WAITING_HOLD_SECONDS window, so this asserts
            # "the question cleared", not "the waiting then expired" --
            # WaitingExpiryTests covers that separately.
            assistant(now_utc - timedelta(seconds=8), "C:/proj", stop_reason="end_turn", msg_id="m2"),
        ])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        self.assertEqual(state.derive(now_utc)["st"], "waiting")

    def test_a_question_never_expires_the_way_waiting_does(self):
        """WAITING_HOLD_SECONDS deliberately does not apply to `question`:
        an unanswered question names something specific and keeps naming it
        until you answer, however long that takes."""
        now_utc = BASE + timedelta(seconds=4000)
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="tool_use", tool_name="AskUserQuestion"),
        ])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        # Well past IDLE_AFTER_SECONDS, which is checked first and wins --
        # so the honest claim is about the window before that, not forever.
        near_idle = BASE + timedelta(seconds=1 + bridge.IDLE_AFTER_SECONDS - 1)
        self.assertEqual(state.derive(near_idle)["st"], "question")
        self.assertEqual(state.derive(now_utc)["st"], "idle")


# ---------------------------------------------------------------------------
# Regression: answering AskUserQuestion/ExitPlanMode must clear "question",
# not leave it stuck -- the bug was that answering produces a tool_result
# "user" entry with no "origin" key, which the origin.get("kind")=="human"
# check in _consume_entry never sees. See
# SessionState._detect_question_answered's docstring for the full story.
# ---------------------------------------------------------------------------

class QuestionAnsweredViaToolResultTests(SessionSelectionTestBase):
    def _answered_session(self, tool_name: str) -> "bridge.SessionState":
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="tool_use", tool_name=tool_name, msg_id="m1"),
            tool_result(BASE + timedelta(seconds=30), "C:/proj", tool_use_id="t1"),
        ])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        return state

    def test_answering_ask_user_question_clears_the_question_state(self):
        state = self._answered_session("AskUserQuestion")
        self.assertFalse(state.awaiting_question)
        self.assertTrue(state.pending_turn, "the agent is working on the answer, not idle mid-turn")
        # Immediately after the answer (well inside ACTIVE_RECENCY_SECONDS).
        self.assertEqual(state.derive(BASE + timedelta(seconds=31))["st"], "active")
        # Past the active-recency grace window too -- this is exactly the
        # window where the old bug kept showing "question" on screen while
        # waiting for the agent's next message.
        stale_check = BASE + timedelta(seconds=30) + timedelta(seconds=bridge.ACTIVE_RECENCY_SECONDS + 60)
        self.assertEqual(state.derive(stale_check)["st"], "active")

    def test_answering_exit_plan_mode_clears_the_question_state(self):
        state = self._answered_session("ExitPlanMode")
        self.assertFalse(state.awaiting_question)
        stale_check = BASE + timedelta(seconds=30) + timedelta(seconds=bridge.ACTIVE_RECENCY_SECONDS + 60)
        self.assertEqual(state.derive(stale_check)["st"], "active")

    def test_question_selection_does_not_stick_after_the_answer_arrives(self):
        """End-to-end via MultiSessionTracker: a session that was winning
        selection as "question" must stop winning on that basis once its
        answer lands, even though another session is plainly active."""
        now_utc = BASE + timedelta(seconds=200)
        write_transcript(
            self.root / "proj-question" / "s.jsonl",
            [human(BASE, "C:/proj-question"),
             assistant(BASE + timedelta(seconds=1), "C:/proj-question", stop_reason="tool_use", tool_name="AskUserQuestion", msg_id="m1"),
             tool_result(now_utc - timedelta(seconds=30), "C:/proj-question", tool_use_id="t1")],
        )
        write_transcript(
            self.root / "proj-active" / "s.jsonl",
            [human(now_utc - timedelta(seconds=50), "C:/proj-active"),
             assistant(now_utc - timedelta(seconds=1), "C:/proj-active", stop_reason="tool_use")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-active")
        self.assertNotEqual(chosen.derive(now_utc)["st"], "question")

    def test_tool_result_with_uncorrelated_id_still_clears_a_pending_question(self):
        """Falls back to "any tool_result while awaiting a question" when
        the id isn't in _tool_name_by_id -- e.g. the AskUserQuestion
        tool_use happened further back than _rebuild_state's tail-replay
        window, so its id was never cached. See
        _detect_question_answered's docstring for why that fallback is
        still a safe read."""
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj")])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        state.awaiting_question = True
        state.pending_turn = False
        state._consume_entry(tool_result(BASE + timedelta(seconds=5), "C:/proj", tool_use_id="never-seen-id"))
        self.assertFalse(state.awaiting_question)
        self.assertTrue(state.pending_turn)

    def test_tool_result_for_a_different_known_tool_leaves_the_question_pending(self):
        """The precision half of the same check: a tool_result that DOES
        correlate, but to an ordinary tool rather than the human-input one,
        must not be mistaken for the answer -- awaiting_question stays
        True."""
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj")])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        state._tool_name_by_id["b1"] = "Bash"
        state.awaiting_question = True
        state.pending_turn = False
        state._consume_entry(tool_result(BASE + timedelta(seconds=5), "C:/proj", tool_use_id="b1"))
        self.assertTrue(state.awaiting_question)


# ---------------------------------------------------------------------------
# rotate mode
# ---------------------------------------------------------------------------

class RotateModeTests(SessionSelectionTestBase):
    def setUp(self):
        super().setUp()
        self.now_utc = BASE
        for name in ("proj-a", "proj-b", "proj-c"):
            write_transcript(self.root / name / "s.jsonl", [assistant(self.now_utc, f"C:/{name}")])

    def test_stays_put_until_the_interval_elapses_then_advances(self):
        tracker = self.make_tracker(mode="rotate", rotate_interval=3.0)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()

        first = tracker.select(1000.0, self.now_utc).project
        self.assertEqual(tracker.select(1001.0, self.now_utc).project, first)
        self.assertEqual(tracker.select(1002.9, self.now_utc).project, first)
        after = tracker.select(1003.0, self.now_utc).project
        self.assertNotEqual(after, first, "must switch once rotate_interval has elapsed")

    def test_cycles_through_every_session_and_wraps_around(self):
        tracker = self.make_tracker(mode="rotate", rotate_interval=3.0)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()

        seen = []
        mono = 1000.0
        for _ in range(12):  # 3 sessions x 3 ticks each = one full lap, x4 for a repeat
            seen.append(tracker.select(mono, self.now_utc).project)
            mono += 1.0
        # One value held per 3-tick window; 12 ticks / 3 = 4 windows.
        per_window = [seen[i] for i in range(0, len(seen), 3)]
        self.assertEqual(len(per_window), 4)
        self.assertEqual(len(set(per_window)), 3, "must visit all three sessions, no more no less")
        self.assertEqual(per_window[0], per_window[3], "must wrap back to the first session after a full lap")

    def test_switches_away_immediately_if_current_session_disappears(self):
        tracker = self.make_tracker(mode="rotate", rotate_interval=3.0)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        current = tracker.select(1000.0, self.now_utc)
        current_path = current.path
        # Simulate that session vanishing from the candidate pool (e.g. aged
        # out), the same way maybe_rescan() itself evicts one -- pop (not
        # del) and close it, so its file handle doesn't leak past this test.
        tracker.sessions.pop(current_path).close()
        chosen = tracker.select(1000.5, self.now_utc)  # well before the next scheduled rotation
        self.assertIsNotNone(chosen)
        self.assertNotEqual(chosen.path, current_path)


# ---------------------------------------------------------------------------
# pinned mode
# ---------------------------------------------------------------------------

class PinnedModeTests(SessionSelectionTestBase):
    def setUp(self):
        super().setUp()
        self.now_utc = BASE
        write_transcript(self.root / "proj-one" / "s.jsonl", [assistant(self.now_utc, "C:/proj-one")])
        write_transcript(self.root / "proj-two" / "s.jsonl", [assistant(self.now_utc, "C:/proj-two")])

    def test_pin_selects_the_named_project_case_insensitively(self):
        tracker = self.make_tracker(mode="pinned", pin_project="PROJ-TWO")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, self.now_utc)
        self.assertEqual(chosen.project, "proj-two")

    def test_pin_with_no_match_returns_none_not_a_fallback_session(self):
        tracker = self.make_tracker(mode="pinned", pin_project="does-not-exist")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        self.assertIsNone(tracker.select(1000.0, self.now_utc))
        # derive() must report the bridge-wide offline state, not silently
        # show some other session instead of the one the user asked to pin.
        self.assertEqual(tracker.derive(1000.0, self.now_utc)["st"], "offline")

    def test_pinned_mode_without_pin_set_returns_none(self):
        tracker = self.make_tracker(mode="pinned", pin_project=None)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        self.assertIsNone(tracker.select(1000.0, self.now_utc))


# ---------------------------------------------------------------------------
# No sessions at all -> bridge-wide offline, for every mode
# ---------------------------------------------------------------------------

class NoSessionsTests(SessionSelectionTestBase):
    def test_empty_projects_root_reports_offline_in_every_mode(self):
        for mode in bridge.VALID_SESSION_MODES:
            tracker = self.make_tracker(mode=mode, pin_project="whatever")
            tracker.maybe_rescan(1000.0)
            tracker.poll_all()
            derived = tracker.derive(1000.0, datetime.now(timezone.utc))
            self.assertEqual(derived["st"], "offline", f"mode={mode}")


# ---------------------------------------------------------------------------
# Per-project collapsing: the "Pin session menu shows 'localllm' ten times"
# bug. --pin matches a project name, so N sessions of the same project are
# N identical menu actions -- every selection mode needs to operate on
# projects, not raw sessions, for this to make sense.
# ---------------------------------------------------------------------------

class ProjectDedupTests(SessionSelectionTestBase):
    def write_project_sessions(self, project_dir: str, cwd: str, sessions: list) -> None:
        """sessions: [(filename, ts, state_kwargs), ...] -- state_kwargs go
        straight to assistant()/human() to control each session's resulting
        st (waiting/active/idle)."""
        for filename, ts, kwargs in sessions:
            path = self.root / project_dir / filename
            entries = [human(ts - timedelta(seconds=5), cwd)]
            entries.append(assistant(ts, cwd, **kwargs))
            write_transcript(path, entries)

    def test_list_sessions_collapses_many_sessions_of_one_project_to_one_entry(self):
        now_utc = BASE + timedelta(seconds=100)
        # Three "localllm" sessions (all idle) plus one "waveshare" session.
        for i in range(3):
            write_transcript(
                self.root / "localllm" / f"s{i}.jsonl",
                [assistant(now_utc - timedelta(seconds=400 + i), "D:/localllm", stop_reason="end_turn", msg_id=f"m{i}")],
            )
        write_transcript(self.root / "waveshare" / "s.jsonl", [assistant(now_utc, "C:/waveshare")])

        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        sessions = tracker.list_sessions(now_utc)
        projects = sorted(d["project"] for d in sessions)
        self.assertEqual(projects, ["localllm", "waveshare"], "3 localllm sessions must collapse to 1 entry")

    def test_collapsed_entry_shows_the_highest_priority_sessions_state(self):
        now_utc = BASE + timedelta(seconds=1000)
        # Two localllm sessions: one long idle, one currently waiting.
        write_transcript(
            self.root / "localllm" / "idle.jsonl",
            [assistant(now_utc - timedelta(seconds=400), "D:/localllm", stop_reason="end_turn", msg_id="idle")],
        )
        write_transcript(
            self.root / "localllm" / "waiting.jsonl",
            [
                human(now_utc - timedelta(seconds=50), "D:/localllm"),
                assistant(now_utc - timedelta(seconds=10), "D:/localllm", stop_reason="end_turn", msg_id="waiting"),
            ],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        sessions = tracker.list_sessions(now_utc)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["project"], "localllm")
        self.assertEqual(sessions[0]["st"], "waiting", "must show the waiting session's state, not the idle one's")

    def test_rotate_cycles_projects_not_raw_sessions(self):
        now_utc = BASE
        # "localllm" has 3 sessions, "waveshare" has 1 -- rotate must still
        # only ever visit 2 distinct stops (projects), not 4.
        for i in range(3):
            write_transcript(self.root / "localllm" / f"s{i}.jsonl", [assistant(now_utc, "D:/localllm", msg_id=f"m{i}")])
        write_transcript(self.root / "waveshare" / "s.jsonl", [assistant(now_utc, "C:/waveshare")])

        tracker = self.make_tracker(mode="rotate", rotate_interval=3.0)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()

        seen_projects = []
        mono = 1000.0
        for _ in range(12):  # two full laps at 2 projects x 3 ticks each
            seen_projects.append(tracker.select(mono, now_utc).project)
            mono += 1.0
        self.assertEqual(len(set(seen_projects)), 2, "must visit exactly the 2 projects, not the 4 raw sessions")

    def test_rotate_does_not_switch_early_when_one_of_several_sessions_in_the_current_project_is_removed(self):
        now_utc = BASE
        for i in range(2):
            write_transcript(self.root / "localllm" / f"s{i}.jsonl", [assistant(now_utc, "D:/localllm", msg_id=f"m{i}")])
        write_transcript(self.root / "waveshare" / "s.jsonl", [assistant(now_utc, "C:/waveshare")])

        tracker = self.make_tracker(mode="rotate", rotate_interval=3.0)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        first = tracker.select(1000.0, now_utc)
        self.assertEqual(first.project, "localllm")  # alphabetically first

        # Remove ONE of localllm's two sessions -- the project itself is
        # still live via its other session, so this must NOT force an
        # early switch to waveshare.
        removed_path = next(p for p in tracker.sessions if p != first.path and tracker.sessions[p].display_project == "localllm")
        tracker.sessions.pop(removed_path).close()
        still = tracker.select(1000.5, now_utc)  # well before rotate_interval elapses
        self.assertEqual(still.project, "localllm")

    def test_pinned_mode_picks_the_best_representative_among_several_matching_sessions(self):
        now_utc = BASE + timedelta(seconds=1000)
        write_transcript(
            self.root / "localllm" / "idle.jsonl",
            [assistant(now_utc - timedelta(seconds=400), "D:/localllm", stop_reason="end_turn", msg_id="idle")],
        )
        write_transcript(
            self.root / "localllm" / "active.jsonl",
            [assistant(now_utc - timedelta(seconds=1), "D:/localllm", stop_reason="tool_use", msg_id="active")],
        )
        tracker = self.make_tracker(mode="pinned", pin_project="localllm")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.derive(now_utc)["st"], "active")

    def test_priority_mode_unaffected_by_duplicate_sessions_in_a_project(self):
        # Sanity check: priority already picks the single best session
        # across everything, so collapsing by project first shouldn't
        # change its answer -- a waiting session in a heavily-duplicated
        # project must still win over an active one elsewhere.
        now_utc = BASE + timedelta(seconds=1000)
        for i in range(5):
            write_transcript(
                self.root / "localllm" / f"idle{i}.jsonl",
                [assistant(now_utc - timedelta(seconds=400 + i), "D:/localllm", stop_reason="end_turn", msg_id=f"idle{i}")],
            )
        write_transcript(
            self.root / "proj-waiting" / "s.jsonl",
            [
                human(now_utc - timedelta(seconds=50), "C:/proj-waiting"),
                assistant(now_utc - timedelta(seconds=10), "C:/proj-waiting", stop_reason="end_turn"),
            ],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-waiting")


# ---------------------------------------------------------------------------
# pj stability: the "reported pj:'bridge', an hour ago pj:'waveshare'" bug
# ---------------------------------------------------------------------------

# The real directory names under ~/.claude/projects/ on the development
# machine, paired with the project label decode_project_dir_name() should
# produce for each -- verified by hand against `ls ~/.claude/projects/`.
# 'c--Github' (no project under it, just the root) is the one legitimate
# non-project entry in this listing; decoding it to plain 'Github' is
# correct-enough (there's no project name to recover -- it's the Github
# folder itself), not a miss.
REAL_PROJECT_DIR_NAMES = [
    ("c--AI", "AI"),
    ("c--Github", "Github"),
    ("C--Github-addictive-game-test", "addictive-game-test"),
    ("c--Github-agentic-architecture", "agentic-architecture"),
    ("C--Github-AI-Accelerated-Engineering-Intelligence", "AI-Accelerated-Engineering-Intelligence"),
    ("c--Github-ai-news", "ai-news"),
    ("C--Github-BalanceBot2", "BalanceBot2"),
    ("C--Github-blocky-jump", "blocky-jump"),
    ("c--Github-cryptic", "cryptic"),
    ("C--Github-deco", "deco"),
    ("c--Github-deepflap", "deepflap"),
    ("c--Github-deep-vamp", "deep-vamp"),
    ("C--Github--experiment-geometry-war", "geometry-war"),
    ("c--Github--experiment-job-nav", "job-nav"),
    ("C--Github--experiment-PhaserForge", "PhaserForge"),
    ("C--Github--experiment-piggy", "piggy"),
    ("C--Github--experiment-waveshare", "waveshare"),
    ("C--Github--experiment-waveshare-firmware", "waveshare-firmware"),
    ("c--Github-gmail", "gmail"),
    ("C--Github-go-race", "go-race"),
    ("c--Github-ha-vibe", "ha-vibe"),
    ("C--Github-jade-career", "jade-career"),
    ("C--Github-kimi-idle", "kimi-idle"),
    ("c--Github-money", "money"),
    ("C--Github-ShadowCharts", "ShadowCharts"),
    ("c--Github-unity-flap", "unity-flap"),
    ("c--Github-vibe-assets", "vibe-assets"),
    ("C--Users-alice", "alice"),
    ("d--localllm", "localllm"),
    ("D--localllm2", "localllm2"),
]


class ProjectNameDerivationTests(SessionSelectionTestBase):
    def test_decoder_matches_every_real_directory_name_on_this_machine(self):
        for encoded, expected in REAL_PROJECT_DIR_NAMES:
            with self.subTest(encoded=encoded):
                self.assertEqual(bridge.decode_project_dir_name(encoded), expected)

    def test_pj_does_not_drift_when_a_tool_call_cds_elsewhere(self):
        """Direct regression test for the reported bug: pj reported
        'bridge' after a tool call cd'd into claude-usage-display/bridge,
        having reported 'waveshare' an hour earlier in the very same
        session. cwd must only ever set the *first* time it's seen."""
        path = self.root / "C--Github--experiment-waveshare" / "sess.jsonl"
        write_transcript(path, [
            human(BASE, "C:/Github/_experiment/waveshare"),
            assistant(BASE + timedelta(seconds=1), "C:/Github/_experiment/waveshare"),
            human(BASE + timedelta(minutes=30), "C:/Github/_experiment/waveshare/claude-usage-display/bridge"),
            assistant(BASE + timedelta(minutes=30, seconds=1), "C:/Github/_experiment/waveshare/claude-usage-display/bridge"),
            human(BASE + timedelta(minutes=59), "C:/Github/_experiment/waveshare/claude-usage-display/bridge/tests"),
            assistant(BASE + timedelta(minutes=59, seconds=1), "C:/Github/_experiment/waveshare/claude-usage-display/bridge/tests"),
        ])
        now_utc = BASE + timedelta(minutes=59, seconds=2)
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        derived = tracker.derive(1000.0, now_utc)
        self.assertEqual(derived["pj"], "waveshare", "pj must stay the session's original project, not the latest cwd")

    def test_pj_stays_stable_across_live_polls_too_not_just_at_rebuild(self):
        """Same drift, but arriving via poll() (new bytes appended while
        already tailing) rather than all being present at adoption time --
        the guard in _consume_entry() must hold for live entries too."""
        path = self.root / "C--Github--experiment-waveshare" / "sess.jsonl"
        write_transcript(path, [human(BASE, "C:/Github/_experiment/waveshare")])
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        state = next(iter(tracker.sessions.values()))
        self.assertEqual(state.project, "waveshare")

        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant(BASE + timedelta(minutes=30), "C:/Github/_experiment/waveshare/bridge")) + "\n")
        tracker.poll_all()
        self.assertEqual(state.project, "waveshare", "a cwd arriving live must not overwrite the already-locked project")

    def test_first_cwd_is_found_even_beyond_the_tail_replay_window(self):
        """_rebuild_state() only replays the last 500 lines for efficiency,
        but _find_first_cwd() must still find the TRUE first cwd by reading
        forward from the start of the file, for a session long enough that
        the tail window wouldn't reach back to it."""
        path = self.root / "C--Github--experiment-waveshare" / "sess.jsonl"
        entries = [human(BASE, "C:/Github/_experiment/waveshare")]
        # Pad well past the 500-line tail-replay window with entries from a
        # *different* cwd -- if the bug were present, this cwd would win.
        for i in range(600):
            entries.append(assistant(BASE + timedelta(seconds=i + 1), "C:/Github/_experiment/waveshare/bridge", msg_id=f"m{i}"))
        write_transcript(path, entries)

        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        state = next(iter(tracker.sessions.values()))
        self.assertEqual(state.project, "waveshare", "must find the session's true first cwd, not one from within the tail-replay window")

    def test_falls_back_to_decoded_directory_name_when_no_cwd_ever_appears(self):
        path = self.root / "C--Github--experiment-waveshare" / "sess.jsonl"
        entry_without_cwd = {
            "type": "assistant", "timestamp": BASE.isoformat(),
            "message": {
                "model": "claude-sonnet-5", "id": "m1", "stop_reason": "end_turn",
                "usage": {"input_tokens": 5, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                "content": [{"type": "text", "text": "ok"}],
            },
        }
        write_transcript(path, [entry_without_cwd])
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        state = next(iter(tracker.sessions.values()))
        self.assertEqual(state.project, "", "no cwd was ever seen, so the exact source stays empty")
        self.assertEqual(state.display_project, "waveshare", "falls back to the decoded directory name")


if __name__ == "__main__":
    unittest.main()
