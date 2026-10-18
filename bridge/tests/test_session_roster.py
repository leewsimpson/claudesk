#!/usr/bin/env python3
"""Unit tests for the roster row (`ag`/`agn`/`agi`) and the two state rules
that feed it. Three reported problems, one theme -- the display was
answering "what is this one chat doing" when the question is "what are all
my chats doing":

1. "if an agent finished but subagents are running, treat it as busy" --
   a turn that ends while background subagents keep working reported
   `waiting`, so the board showed YOUR TURN for a session that was not in
   fact waiting on anyone. Covered by BusySubagentTests.
2. "two agents running should be two green icons, not 1" -- the row only
   ever drew the selected session plus its subagents, so a second live chat
   contributed no circle at all. Covered by SessionRosterTests.
3. "your turn should only show for ~10 seconds, then it's idle and not
   priority to track" -- `waiting` had no expiry, so a chat you had walked
   away from outranked chats that were still working, indefinitely. Covered
   by WaitingExpiryTests.

Run with:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


BASE = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)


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


def spawn_subagent(session_path: Path, name: str, mtime: datetime) -> Path:
    """A subagent transcript under the real layout, with its mtime forced.

    mtime rather than content is what refresh_subagent_busy reads, and it
    has to be set explicitly here: a file written during the test run
    carries a wall-clock mtime years away from these BASE-relative
    fixtures, which would make every probe trivially true."""
    path = bridge.subagents_dir(session_path) / f"agent-{name}.jsonl"
    write_transcript(path, [assistant(BASE, "C:/proj", stop_reason="tool_use", tool_name="Read")])
    ts = mtime.timestamp()
    os.utime(path, (ts, ts))
    return path


class TrackerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        # addCleanup, not tearDown: cleanups run LIFO and make_tracker()
        # registers tracker.close() after this, so file handles are released
        # before the tempdir is unlinked -- Windows can't delete an open file.
        self.addCleanup(self._tmpdir.cleanup)

    def make_tracker(self, **kwargs) -> bridge.MultiSessionTracker:
        tracker = bridge.MultiSessionTracker(self.root, **kwargs)
        self.addCleanup(tracker.close)
        return tracker

    def make_state(self, path: Path) -> bridge.SessionState:
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        return state


# ---------------------------------------------------------------------------
# 3. "your turn" expires
# ---------------------------------------------------------------------------

class WaitingExpiryTests(TrackerTestBase):
    def _ended_turn(self, ended_at: datetime) -> bridge.SessionState:
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj"), assistant(ended_at, "C:/proj", stop_reason="end_turn")])
        return self.make_state(path)

    def test_waiting_holds_for_exactly_the_documented_window(self):
        """The window is measured from the end of the active-recency grace
        period, so WAITING_HOLD_SECONDS is literally how long YOUR TURN is
        on screen -- not how long since the turn ended."""
        ended = BASE + timedelta(seconds=100)
        state = self._ended_turn(ended)
        grace = bridge.ACTIVE_RECENCY_SECONDS

        self.assertEqual(state.derive(ended + timedelta(seconds=grace - 1))["st"], "active")
        self.assertEqual(state.derive(ended + timedelta(seconds=grace))["st"], "waiting")
        self.assertEqual(
            state.derive(ended + timedelta(seconds=grace + bridge.WAITING_HOLD_SECONDS - 0.1))["st"],
            "waiting",
        )

    def test_waiting_degrades_to_idle_once_the_window_passes(self):
        ended = BASE + timedelta(seconds=100)
        state = self._ended_turn(ended)
        expired = ended + timedelta(seconds=bridge.ACTIVE_RECENCY_SECONDS + bridge.WAITING_HOLD_SECONDS)
        self.assertEqual(state.derive(expired)["st"], "idle")
        self.assertEqual(state.derive(expired + timedelta(seconds=120))["st"], "idle")

    def test_an_expired_chat_stops_outranking_one_that_is_still_working(self):
        """The point of the expiry: a chat you walked away from must not
        keep winning selection over a chat that is mid-turn."""
        now_utc = BASE + timedelta(seconds=500)
        write_transcript(
            self.root / "proj-abandoned" / "s.jsonl",
            [human(BASE, "C:/proj-abandoned"),
             assistant(now_utc - timedelta(seconds=60), "C:/proj-abandoned", stop_reason="end_turn")],
        )
        write_transcript(
            self.root / "proj-working" / "s.jsonl",
            [human(BASE, "C:/proj-working"),
             assistant(now_utc - timedelta(seconds=30), "C:/proj-working", stop_reason="tool_use", tool_name="Bash")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        self.assertEqual(tracker.select(1000.0, now_utc).project, "proj-working")

    def test_a_fresh_your_turn_still_wins(self):
        # The expiry must not gut the feature: inside the window, waiting
        # still outranks a session that is merely busy.
        now_utc = BASE + timedelta(seconds=500)
        write_transcript(
            self.root / "proj-waiting" / "s.jsonl",
            [human(BASE, "C:/proj-waiting"),
             assistant(now_utc - timedelta(seconds=8), "C:/proj-waiting", stop_reason="end_turn")],
        )
        write_transcript(
            self.root / "proj-working" / "s.jsonl",
            [human(BASE, "C:/proj-working"),
             assistant(now_utc - timedelta(seconds=30), "C:/proj-working", stop_reason="tool_use", tool_name="Bash")],
        )
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        self.assertEqual(tracker.select(1000.0, now_utc).project, "proj-waiting")


# ---------------------------------------------------------------------------
# 1. an ended turn with subagents still running is busy, not waiting
# ---------------------------------------------------------------------------

class BusySubagentTests(TrackerTestBase):
    def _session_that_ended_its_turn(self, ended_at: datetime) -> bridge.SessionState:
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj"), assistant(ended_at, "C:/proj", stop_reason="end_turn")])
        return self.make_state(path)

    def test_a_subagent_writing_after_the_parent_counts_as_running(self):
        ended = BASE + timedelta(seconds=100)
        state = self._session_that_ended_its_turn(ended)
        spawn_subagent(state.path, "explore", ended + timedelta(seconds=10))
        now = ended + timedelta(seconds=20)
        self.assertTrue(state.refresh_subagent_busy(now.timestamp()))

    def test_a_subagent_that_finished_before_the_parent_spoke_does_not(self):
        """When a subagent finishes, its result lands in the parent
        transcript -- which pushes the parent's last entry back in front of
        the subagent's last write. That ordering IS the finished signal."""
        ended = BASE + timedelta(seconds=100)
        state = self._session_that_ended_its_turn(ended)
        spawn_subagent(state.path, "explore", ended - timedelta(seconds=5))
        now = ended + timedelta(seconds=20)
        self.assertFalse(state.refresh_subagent_busy(now.timestamp()))

    def test_a_subagent_abandoned_past_the_max_age_stops_counting(self):
        # Bounds the one failure mode: a subagent killed without the parent
        # ever noticing would otherwise pin the session busy forever.
        ended = BASE + timedelta(seconds=100)
        state = self._session_that_ended_its_turn(ended)
        spawn_subagent(state.path, "explore", ended + timedelta(seconds=10))
        long_after = ended + timedelta(seconds=bridge.AGENT_MAX_AGE_DEFAULT + 60)
        self.assertFalse(state.refresh_subagent_busy(long_after.timestamp()))

    def test_no_subagents_dir_at_all_is_simply_not_busy(self):
        state = self._session_that_ended_its_turn(BASE + timedelta(seconds=100))
        self.assertFalse(state.refresh_subagent_busy((BASE + timedelta(seconds=200)).timestamp()))

    def test_busy_subagents_override_waiting(self):
        ended = BASE + timedelta(seconds=100)
        state = self._session_that_ended_its_turn(ended)
        now = ended + timedelta(seconds=bridge.ACTIVE_RECENCY_SECONDS + 1)
        self.assertEqual(state.derive(now)["st"], "waiting")
        state.busy_subagents = True
        self.assertEqual(state.derive(now)["st"], "active")

    def test_busy_subagents_override_idle_too(self):
        """Not just the 10s waiting window: a long fan-out leaves the parent
        transcript silent for minutes, and a session with five agents
        churning under it is the opposite of idle."""
        ended = BASE + timedelta(seconds=100)
        state = self._session_that_ended_its_turn(ended)
        now = ended + timedelta(seconds=bridge.IDLE_AFTER_SECONDS + 60)
        self.assertEqual(state.derive(now)["st"], "idle")
        state.busy_subagents = True
        self.assertEqual(state.derive(now)["st"], "active")

    def test_busy_subagents_do_not_override_a_question(self):
        # An AskUserQuestion is blocked on a human no matter how much
        # background work is in flight; downgrading it to `active` would
        # hide the one state the display exists to shout about.
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=100), "C:/proj", stop_reason="tool_use", tool_name="AskUserQuestion"),
        ])
        state = self.make_state(path)
        state.busy_subagents = True
        self.assertEqual(state.derive(BASE + timedelta(seconds=110))["st"], "question")

    def test_the_tracker_refreshes_the_flag_for_every_session_not_just_the_selected_one(self):
        """The roster row needs every chat's state, so an unselected chat
        whose subagents are running still has to read busy."""
        now_utc = BASE + timedelta(seconds=200)
        other = self.root / "proj-other" / "s.jsonl"
        write_transcript(other, [human(BASE, "C:/proj-other"),
                                 assistant(BASE + timedelta(seconds=100), "C:/proj-other", stop_reason="end_turn")])
        spawn_subagent(other, "explore", BASE + timedelta(seconds=150))
        selected = self.root / "proj-selected" / "s.jsonl"
        write_transcript(selected, [human(BASE, "C:/proj-selected"),
                                    assistant(now_utc - timedelta(seconds=1), "C:/proj-selected", stop_reason="tool_use", tool_name="Bash")])

        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.project, "proj-selected")
        self.assertEqual(tracker.session_roster(now_utc, chosen)[0], "bb",
                         "the unselected chat's subagents must still make it a busy circle")

    def test_an_ended_turn_with_running_subagents_yields_no_your_turn_anywhere(self):
        """End to end for the reported bug: turn ended, subagents running,
        and neither the face nor the circle says 'waiting'."""
        now_utc = BASE + timedelta(seconds=200)
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj"),
                                assistant(BASE + timedelta(seconds=100), "C:/proj", stop_reason="end_turn")])
        spawn_subagent(path, "explore", BASE + timedelta(seconds=150))

        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        chosen = tracker.select(1000.0, now_utc)
        self.assertEqual(chosen.derive(now_utc)["st"], "active")
        self.assertEqual(tracker.session_roster(now_utc, chosen), ("b", 1, 0))


# ---------------------------------------------------------------------------
# 2. one circle per live chat, ordered busy-first, current one flagged
# ---------------------------------------------------------------------------

class SessionRosterTests(TrackerTestBase):
    def _write(self, project: str, st: str, now_utc: datetime, name: str = "s.jsonl") -> Path:
        """A transcript that derives to `st` at now_utc."""
        path = self.root / project / name
        cwd = f"C:/{project}"
        if st == "active":
            last = assistant(now_utc - timedelta(seconds=1), cwd, stop_reason="tool_use", tool_name="Bash")
        elif st == "waiting":
            last = assistant(now_utc - timedelta(seconds=8), cwd, stop_reason="end_turn")
        elif st == "question":
            last = assistant(now_utc - timedelta(seconds=8), cwd, stop_reason="tool_use", tool_name="AskUserQuestion")
        elif st == "idle":
            last = assistant(now_utc - timedelta(seconds=100), cwd, stop_reason="end_turn")
        else:
            raise ValueError(st)
        write_transcript(path, [human(now_utc - timedelta(seconds=200), cwd), last])
        return path

    def _roster(self, now_utc: datetime, mode: str = "priority", **kwargs) -> tuple:
        tracker = self.make_tracker(mode=mode, **kwargs)
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        chosen = tracker.select(1000.0, now_utc)
        return tracker.session_roster(now_utc, chosen), chosen, tracker

    def test_two_busy_chats_are_two_busy_circles(self):
        """The reported bug: only the selected chat was ever represented,
        so a second running chat drew nothing."""
        now_utc = BASE + timedelta(seconds=500)
        self._write("alpha", "active", now_utc)
        self._write("beta", "active", now_utc)
        (ag, agn, agi), _, _ = self._roster(now_utc)
        self.assertEqual(ag, "bb")
        self.assertEqual(agn, 2)

    def test_each_state_gets_its_own_char(self):
        now_utc = BASE + timedelta(seconds=500)
        self._write("a-active", "active", now_utc)
        self._write("b-question", "question", now_utc)
        self._write("c-waiting", "waiting", now_utc)
        self._write("d-idle", "idle", now_utc)
        (ag, agn, _), _, _ = self._roster(now_utc)
        self.assertEqual(agn, 4)
        self.assertEqual(sorted(ag), sorted("bqwi"))

    def test_urgency_ordering_keeps_working_chats_out_of_the_overflow(self):
        """Ordering is the whole reason the row is useful at a glance: a
        quiet chat that happens to be older must not hold an early slot."""
        now_utc = BASE + timedelta(seconds=500)
        self._write("aaa-idle", "idle", now_utc)
        self._write("bbb-waiting", "waiting", now_utc)
        self._write("ccc-active", "active", now_utc)
        self._write("ddd-question", "question", now_utc)
        (ag, _, _), _, _ = self._roster(now_utc)
        self.assertEqual(ag, "qbwi")

    def test_order_is_stable_within_an_urgency_group(self):
        now_utc = BASE + timedelta(seconds=500)
        self._write("aaa", "active", now_utc)
        self._write("bbb", "active", now_utc)
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        tracker.session_roster(now_utc, None)
        first = list(tracker._project_order)
        # A third chat appears later; it must append, not reshuffle the two
        # circles already on screen out from under the highlight.
        self._write("ccc", "active", now_utc)
        tracker.last_scan_mono = -1.0
        tracker.maybe_rescan(2000.0)
        tracker.poll_all(now_utc.timestamp())
        tracker.session_roster(now_utc, None)
        self.assertEqual(tracker._project_order[:2], first)
        self.assertEqual(tracker._project_order[2], "ccc")

    def test_agi_points_at_the_chat_on_screen(self):
        now_utc = BASE + timedelta(seconds=500)
        self._write("aaa-idle", "idle", now_utc)
        self._write("bbb-question", "question", now_utc)
        (ag, _, agi), chosen, _ = self._roster(now_utc)
        self.assertEqual(chosen.project, "bbb-question")
        self.assertEqual(ag[agi], "q")
        self.assertEqual(agi, 0, "question sorts first, and it is also what got selected")

    def test_agi_follows_a_pinned_chat_rather_than_the_urgent_one(self):
        """In pinned (and rotate) mode the highlight and the loudest circle
        come apart -- which is exactly when `agi` earns its keep."""
        now_utc = BASE + timedelta(seconds=500)
        self._write("aaa-idle", "idle", now_utc)
        self._write("bbb-question", "question", now_utc)
        (ag, _, agi), chosen, _ = self._roster(now_utc, mode="pinned", pin_project="aaa-idle")
        self.assertEqual(chosen.project, "aaa-idle")
        self.assertEqual(ag, "qi")
        self.assertEqual(agi, 1)

    def test_no_selected_session_means_no_highlight(self):
        now_utc = BASE + timedelta(seconds=500)
        self._write("aaa", "active", now_utc)
        (_, _, agi), _, tracker = self._roster(now_utc)
        self.assertEqual(tracker.session_roster(now_utc, None)[2], -1)

    def test_no_live_chats_at_all_is_an_empty_roster(self):
        now_utc = BASE + timedelta(seconds=500)
        tracker = self.make_tracker(mode="priority")
        tracker.maybe_rescan(1000.0)
        tracker.poll_all(now_utc.timestamp())
        self.assertEqual(tracker.session_roster(now_utc, None), ("", 0, -1))

    def test_several_sessions_in_one_project_collapse_to_one_circle(self):
        """Same rule as list_sessions: reopening a chat leaves several
        transcripts on disk, and that is one chat to watch, not three."""
        now_utc = BASE + timedelta(seconds=500)
        self._write("alpha", "active", now_utc, name="a.jsonl")
        self._write("alpha", "idle", now_utc, name="b.jsonl")
        self._write("alpha", "idle", now_utc, name="c.jsonl")
        (ag, agn, _), _, _ = self._roster(now_utc)
        self.assertEqual((ag, agn), ("b", 1))

    def test_agn_reports_the_true_total_past_the_wire_cap(self):
        now_utc = BASE + timedelta(seconds=500)
        for i in range(bridge.AGENT_ROSTER_CAP + 3):
            self._write(f"proj{i:02d}", "active", now_utc)
        (ag, agn, _), _, _ = self._roster(now_utc)
        self.assertEqual(len(ag), bridge.AGENT_ROSTER_CAP)
        self.assertEqual(agn, bridge.AGENT_ROSTER_CAP + 3)


# ---------------------------------------------------------------------------
# The wire field itself
# ---------------------------------------------------------------------------

class SnapshotAgiTests(unittest.TestCase):
    def test_agi_is_emitted_and_survives_a_round_trip(self):
        obj = json.loads(bridge.Snapshot(ag="bbq", agn=3, agi=2).to_line())
        self.assertEqual(obj["agi"], 2)

    def test_an_index_past_the_truncated_roster_is_sent_as_minus_one(self):
        """With more live chats than the 12-char cap, the one on screen can
        genuinely be a circle the board was never sent."""
        ag = "b" * (bridge.AGENT_ROSTER_CAP + 4)
        obj = json.loads(bridge.Snapshot(ag=ag, agn=len(ag), agi=13).to_line())
        self.assertEqual(len(obj["ag"]), bridge.AGENT_ROSTER_CAP)
        self.assertEqual(obj["agi"], -1)

    def test_an_empty_roster_has_no_highlight(self):
        obj = json.loads(bridge.Snapshot(ag="", agn=0, agi=0).to_line())
        self.assertEqual(obj["agi"], -1)

    def test_the_fake_generator_walks_the_highlight_across_the_row(self):
        # --fake feeds both the demo capture and the protocol checker, so it
        # has to exercise a non-zero agi somewhere in a run.
        gen = bridge.FakeGenerator(seed=5)
        seen = set()
        for step in range(400):
            ag, agn, agi = gen._roster_at(step * 0.5, "active")
            if ag:
                self.assertTrue(-1 <= agi < len(ag))
                seen.add(agi)
        self.assertGreater(len(seen), 1, "the highlight never moved")


if __name__ == "__main__":
    unittest.main()
