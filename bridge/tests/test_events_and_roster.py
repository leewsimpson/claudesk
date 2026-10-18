#!/usr/bin/env python3
"""Unit tests for the event stream (t":"e") and agent roster (ag/agn) added
in bridge protocol v2 -- see PROTOCOL.md's "Event object" and "Agent
roster" sections.

Covers: the question state and its precedence (also see
test_session_selection.py's HumanInputToolStateTests), the roster char
mapping (especially subagent-done vs main-waiting), event text
sanitization/truncation, history-replay suppression, and event queue
overflow/draining. Everything here is driven by synthetic transcript files
under a temp directory -- no real ~/.claude/projects files. Run with:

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

BASE = datetime(2026, 8, 22, 12, 0, 0, tzinfo=timezone.utc)


def write_transcript(path: Path, entries: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def human(ts: datetime, cwd: str, text: str = "hi") -> dict:
    return {"type": "user", "timestamp": ts.isoformat(), "cwd": cwd, "origin": {"kind": "human"}, "message": {"content": text}}


def tool_result(ts: datetime, cwd: str, tool_use_id: str, is_error: bool = False, content: str = "ok") -> dict:
    return {
        "type": "user", "timestamp": ts.isoformat(), "cwd": cwd,
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool_use_id, "is_error": is_error, "content": content}]},
    }


def assistant(
    ts: datetime, cwd: str, model: str = "claude-sonnet-5", stop_reason: str = "end_turn",
    msg_id: str = "m1", tool_name: str = None, tool_input: dict = None, tool_id: str = "t1",
    text: str = None, input_tokens: int = 5, output_tokens: int = 10,
) -> dict:
    if tool_name:
        content = [{"type": "tool_use", "name": tool_name, "id": tool_id, "input": tool_input or {}}]
    elif text is not None:
        content = [{"type": "text", "text": text}]
    else:
        content = [{"type": "text", "text": "ok"}]
    return {
        "type": "assistant", "timestamp": ts.isoformat(), "cwd": cwd,
        "message": {
            "model": model, "id": msg_id, "stop_reason": stop_reason,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            "content": content,
        },
    }


# ---------------------------------------------------------------------------
# roster_char() -- one char per live session
# ---------------------------------------------------------------------------

class RosterCharTests(unittest.TestCase):
    def test_every_display_state_maps_to_its_char(self):
        self.assertEqual(bridge.roster_char("active"), "b")
        self.assertEqual(bridge.roster_char("question"), "q")
        self.assertEqual(bridge.roster_char("waiting"), "w")
        self.assertEqual(bridge.roster_char("idle"), "i")

    def test_unknown_state_falls_back_to_idle_char(self):
        # "offline" is the display's word for "no session at all", so it is
        # never a per-session state and needs no char of its own.
        self.assertEqual(bridge.roster_char("offline"), "i")
        self.assertEqual(bridge.roster_char(""), "i")


# ---------------------------------------------------------------------------
# sanitize_event_text() -- ASCII, whitespace, backticks, truncation
# ---------------------------------------------------------------------------

class SanitizeEventTextTests(unittest.TestCase):
    def test_collapses_whitespace(self):
        self.assertEqual(bridge.sanitize_event_text("a   b\n\tc"), "a b c")

    def test_strips_backticks(self):
        self.assertEqual(bridge.sanitize_event_text("run `ls -la` now"), "run ls -la now")

    def test_non_ascii_is_dropped(self):
        self.assertEqual(bridge.sanitize_event_text("caf\u00e9 done \u2014 ok"), "caf done  ok")

    def test_truncates_with_double_dot_suffix(self):
        s = bridge.sanitize_event_text("x" * 100, maxlen=10)
        self.assertEqual(s, "xxxxxxxx..")
        self.assertEqual(len(s), 10)

    def test_short_text_is_unchanged(self):
        self.assertEqual(bridge.sanitize_event_text("short"), "short")

    def test_empty_or_none_is_empty_string(self):
        self.assertEqual(bridge.sanitize_event_text(""), "")
        self.assertEqual(bridge.sanitize_event_text(None), "")


# ---------------------------------------------------------------------------
# classify_tool_use() -- per-kind text rules
# ---------------------------------------------------------------------------

class ClassifyToolUseTests(unittest.TestCase):
    def test_bash_passes_the_whole_command_through_for_the_sanitizer_to_clip(self):
        # The builder must NOT pre-truncate. Clipping belongs to
        # sanitize_event_text(), which is the only thing that marks a cut
        # with '..'; a fixed slice here produced a silently-cropped command
        # that read as a complete one on the display.
        command = "pio run -t upload --some-very-long-flag"
        kind, text = bridge.classify_tool_use("Bash", {"command": command})
        self.assertEqual(kind, "tool")
        self.assertEqual(text, f"Bash: {command}")

    def test_a_long_bash_command_is_clipped_with_an_ellipsis_marker(self):
        # End-to-end: what actually reaches the wire for an over-long command.
        _, text = bridge.classify_tool_use("Bash", {"command": "pio run -t upload --some-very-long-flag"})
        wire = bridge.sanitize_event_text(text)
        self.assertLessEqual(len(wire), bridge.EVENT_TEXT_MAXLEN)
        self.assertTrue(wire.endswith(".."), f"a clipped command must show it was clipped: {wire!r}")
        self.assertTrue(wire.startswith("Bash: pio run -t upload"))

    def test_a_short_bash_command_is_left_alone(self):
        _, text = bridge.classify_tool_use("Bash", {"command": "ls -la"})
        self.assertEqual(bridge.sanitize_event_text(text), "Bash: ls -la")

    def test_read_edit_write_show_basename(self):
        for name in ("Read", "Edit", "Write"):
            kind, text = bridge.classify_tool_use(name, {"file_path": "C:\\a\\b\\main.cpp"})
            self.assertEqual(kind, "tool")
            self.assertEqual(text, f"{name}: main.cpp")

    def test_grep_glob_show_pattern(self):
        self.assertEqual(bridge.classify_tool_use("Grep", {"pattern": "TODO"}), ("tool", "Grep: TODO"))
        self.assertEqual(bridge.classify_tool_use("Glob", {"pattern": "**/*.py"}), ("tool", "Glob: **/*.py"))

    def test_unmapped_tool_falls_back_to_bare_name(self):
        self.assertEqual(bridge.classify_tool_use("SomeNewTool", {}), ("tool", "SomeNewTool"))

    def test_agent_uses_name_and_description(self):
        kind, text = bridge.classify_tool_use("Agent", {"name": "firmware", "description": "Add pips"})
        self.assertEqual((kind, text), ("agent", "spawn firmware: Add pips"))
        # Task is the same kind of call under a different name.
        self.assertEqual(bridge.classify_tool_use("Task", {"name": "x", "description": "y"})[0], "agent")

    def test_ask_user_question_uses_first_question(self):
        kind, text = bridge.classify_tool_use("AskUserQuestion", {"questions": [{"question": "which panel shape?"}]})
        self.assertEqual((kind, text), ("ask", "asks: which panel shape?"))

    def test_exit_plan_mode_uses_first_plan_line(self):
        kind, text = bridge.classify_tool_use("ExitPlanMode", {"plan": "# Phase 1: Idea to Playable\n\nmore text"})
        self.assertEqual(kind, "ask")
        self.assertEqual(text, "asks: Phase 1: Idea to Playable")

    def test_skill_and_todo_and_web(self):
        self.assertEqual(bridge.classify_tool_use("Skill", {"skill": "new-firmware"}), ("skill", "skill: new-firmware"))
        self.assertEqual(
            bridge.classify_tool_use("TodoWrite", {"todos": [{"content": "a", "status": "completed"}, {"content": "b", "status": "in_progress"}]}),
            ("todo", "todo: b"),
        )
        self.assertEqual(bridge.classify_tool_use("WebSearch", {"query": "esp32 qspi"}), ("web", "web: esp32 qspi"))
        self.assertEqual(bridge.classify_tool_use("WebFetch", {"url": "https://docs.waveshare.com/x/y"}), ("web", "web: docs.waveshare.com"))


# ---------------------------------------------------------------------------
# EventQueue -- monotonic ids, cap, drain
# ---------------------------------------------------------------------------

class EventQueueTests(unittest.TestCase):
    def test_ids_are_monotonic_from_one(self):
        q = bridge.EventQueue()
        q.push("tool", "", "a")
        q.push("tool", "", "b")
        ids = [ev["id"] for ev in q.drain(10)]
        self.assertEqual(ids, [1, 2])

    def test_drain_respects_limit_and_leaves_the_rest_queued(self):
        q = bridge.EventQueue()
        for i in range(6):
            q.push("tool", "", f"e{i}")
        first = q.drain(4)
        self.assertEqual(len(first), 4)
        self.assertEqual(len(q), 2)
        second = q.drain(4)
        self.assertEqual(len(second), 2)

    def test_overflow_drops_oldest_not_newest(self):
        q = bridge.EventQueue(maxlen=5)
        for i in range(8):
            q.push("tool", "", f"e{i}")
        self.assertEqual(len(q), 5)
        drained = q.drain(10)
        texts = [ev["x"] for ev in drained]
        self.assertEqual(texts, ["e3", "e4", "e5", "e6", "e7"], "oldest 3 must be dropped, ids still monotonic")
        ids = [ev["id"] for ev in drained]
        self.assertEqual(ids, [4, 5, 6, 7, 8], "dropped events' ids are never reused")

    def test_empty_text_after_sanitization_is_not_queued(self):
        q = bridge.EventQueue()
        q.push("tool", "", "")
        q.push("tool", "", "   ")
        self.assertEqual(len(q), 0)

    def test_kind_and_agent_label_are_truncated_to_their_wire_caps(self):
        q = bridge.EventQueue()
        q.push("way-too-long-kind", "way-too-long-agent-label", "hi")
        ev = q.drain(1)[0]
        self.assertLessEqual(len(ev["k"]), bridge.EVENT_KIND_MAXLEN)
        self.assertLessEqual(len(ev["a"]), bridge.EVENT_AGENT_MAXLEN)

    def test_event_line_is_valid_json_with_expected_shape(self):
        q = bridge.EventQueue()
        q.push("tool", "", "Bash: ls")
        line = bridge.event_to_line(q.drain(1)[0])
        obj = json.loads(line)
        self.assertEqual(obj["t"], "e")
        self.assertEqual(set(obj.keys()), {"t", "id", "k", "a", "x"})


# ---------------------------------------------------------------------------
# History-replay suppression -- adopting a session must not dump events
# ---------------------------------------------------------------------------

class ReplaySuppressionTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def test_open_and_rebuild_emits_no_events_for_existing_history(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", tool_name="Bash", tool_input={"command": "ls"}),
            assistant(BASE + timedelta(seconds=2), "C:/proj", stop_reason="end_turn", text="all done here"),
        ])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        # The replay itself must have produced nothing.
        self.assertEqual(state._new_events, [])

    def test_a_new_line_appended_after_adoption_does_emit(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj")])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)

        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(assistant(BASE + timedelta(seconds=1), "C:/proj", tool_name="Bash", tool_input={"command": "ls -la"})) + "\n")
        events = state.poll()
        self.assertEqual(events, [("tool", "Bash: ls -la")])

    def test_poll_returns_empty_list_when_nothing_new(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [human(BASE, "C:/proj")])
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        self.assertEqual(state.poll(), [])


# ---------------------------------------------------------------------------
# Event detection via SessionState -- prompt/reply/done/err/model/compact
# ---------------------------------------------------------------------------

class SessionStateEventDetectionTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def _live_session(self, initial_entries: list) -> bridge.SessionState:
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, initial_entries)
        state = bridge.SessionState(path)
        state.open_and_rebuild()
        self.addCleanup(state.close)
        return state

    def _append(self, state: bridge.SessionState, entry: dict) -> list:
        with open(state.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        return state.poll()

    def test_human_prompt_emits_prompt_event(self):
        state = self._live_session([])
        events = self._append(state, human(BASE, "C:/proj", text="please fix the rim glow"))
        self.assertEqual(events, [("prompt", "please fix the rim glow")])

    def test_main_session_ended_turn_with_text_emits_reply(self):
        state = self._live_session([human(BASE, "C:/proj")])
        events = self._append(state, assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="end_turn", text="Flashed and running."))
        self.assertEqual(events, [("reply", "Flashed and running.")])

    def test_subagent_ended_turn_emits_done_not_reply(self):
        path = self.root / "proj" / "sub.jsonl"
        write_transcript(path, [])
        state = bridge.SessionState(path, is_subagent=True, agent_label="firmware")
        state.open_and_rebuild()
        self.addCleanup(state.close)
        events = self._append(state, assistant(BASE, "C:/proj", stop_reason="end_turn", text="all wired up"))
        self.assertEqual(events, [("done", "firmware finished")])

    def test_tool_result_error_emits_err_with_correlated_tool_name(self):
        state = self._live_session([
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="tool_use", tool_name="Bash", tool_id="tool-abc"),
        ])
        events = self._append(state, tool_result(BASE + timedelta(seconds=2), "C:/proj", tool_use_id="tool-abc", is_error=True, content="Exit code 1"))
        self.assertEqual(events, [("err", "Bash failed")])

    def test_model_change_emits_model_event(self):
        state = self._live_session([assistant(BASE, "C:/proj", model="claude-sonnet-5", stop_reason="tool_use", tool_name="Bash", msg_id="m1")])
        events = self._append(state, assistant(BASE + timedelta(seconds=1), "C:/proj", model="claude-opus-5", stop_reason="tool_use", tool_name="Bash", msg_id="m2"))
        # One event for the model change, one for the ordinary Bash tool_use.
        self.assertIn(("model", "model -> Opus 5"), events)

    def test_first_model_seen_does_not_emit_a_model_event(self):
        state = self._live_session([])
        events = self._append(state, assistant(BASE, "C:/proj", model="claude-sonnet-5", stop_reason="tool_use", tool_name="Bash"))
        self.assertNotIn("model", [k for k, _ in events])

    def test_large_context_drop_emits_compact(self):
        # claude-haiku-4-5 is a 200k model (see MODEL_CONTEXT_WINDOWS), so
        # 180,000 tokens is a real ~90% -- claude-sonnet-5's default model in
        # other tests here is natively 1M and wouldn't get anywhere near the
        # compact threshold at these token counts.
        state = self._live_session([
            assistant(BASE, "C:/proj", model="claude-haiku-4-5", msg_id="m1", input_tokens=180_000, output_tokens=0, stop_reason="tool_use", tool_name="Bash"),
        ])
        self.assertGreater(state.ctx_pct, 80.0)
        events = self._append(
            state,
            assistant(BASE + timedelta(seconds=1), "C:/proj", model="claude-haiku-4-5", msg_id="m2", input_tokens=1_000, output_tokens=0, stop_reason="tool_use", tool_name="Bash"),
        )
        self.assertIn(("compact", "context compacted"), events)

    def test_small_context_change_does_not_emit_compact(self):
        state = self._live_session([
            assistant(BASE, "C:/proj", model="claude-haiku-4-5", msg_id="m1", input_tokens=50_000, output_tokens=0, stop_reason="tool_use", tool_name="Bash"),
        ])
        events = self._append(
            state,
            assistant(BASE + timedelta(seconds=1), "C:/proj", model="claude-haiku-4-5", msg_id="m2", input_tokens=48_000, output_tokens=0, stop_reason="tool_use", tool_name="Bash"),
        )
        self.assertNotIn("compact", [k for k, _ in events])

    def test_ask_user_question_emits_ask_event_and_a_later_ordinary_tool_clears_question(self):
        state = self._live_session([human(BASE, "C:/proj")])
        events = self._append(
            state,
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="tool_use", tool_name="AskUserQuestion",
                      tool_input={"questions": [{"question": "which panel shape?"}]}, msg_id="m1"),
        )
        self.assertIn(("ask", "asks: which panel shape?"), events)
        self.assertTrue(state.awaiting_question)

        self._append(state, human(BASE + timedelta(seconds=2), "C:/proj"))
        self.assertFalse(state.awaiting_question, "a human reply must clear the question state")

        self._append(state, assistant(BASE + timedelta(seconds=3), "C:/proj", stop_reason="tool_use", tool_name="Bash", msg_id="m2"))
        self.assertFalse(state.awaiting_question, "a later ordinary tool call must clear the question state")


# ---------------------------------------------------------------------------
# SubagentRoster -- real layout, stable order, done vs waiting, max-age
# ---------------------------------------------------------------------------

class SubagentRosterTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.session_path = self.root / "proj" / "sess-uuid.jsonl"
        write_transcript(self.session_path, [human(BASE, "C:/proj")])

    def _write_subagent(self, name: str, hash_suffix: str, entries: list, agent_type: str = "general-purpose") -> Path:
        sub_dir = self.session_path.parent / self.session_path.stem / "subagents"
        jsonl_path = sub_dir / f"agent-{name}-{hash_suffix}.jsonl"
        write_transcript(jsonl_path, entries)
        meta_path = sub_dir / f"agent-{name}-{hash_suffix}.meta.json"
        meta_path.write_text(json.dumps({"agentType": agent_type, "description": "test", "name": name, "model": "sonnet"}), encoding="utf-8")
        return jsonl_path

    def test_discovers_subagents_using_the_real_layout_and_reads_name_from_meta(self):
        self._write_subagent("firmware", "abc123", [assistant(BASE, "C:/proj", stop_reason="tool_use", tool_name="Bash", msg_id="m1")])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(len(roster.order), 1)
        label = roster.states[roster.order[0]].agent_label
        self.assertEqual(label, "firmware")

    def test_agent_type_labels_a_subagent_whose_meta_has_no_name(self):
        """Real .meta.json from an unnamed spawn carries agentType and
        description but no `name` at all. Falling through to the file stem
        there gave every agent in a run the same useless label -- the stem
        is `agent-<hash>`, and EVENT_AGENT_MAXLEN clips it to `agent-a2ce`
        before it reaches the feed."""
        sub_dir = self.session_path.parent / self.session_path.stem / "subagents"
        jsonl_path = sub_dir / "agent-a2cedf038d15b79d2.jsonl"
        write_transcript(jsonl_path, [assistant(BASE, "C:/proj", stop_reason="tool_use", tool_name="Bash")])
        meta = {"agentType": "Explore", "description": "Map bridge state", "model": "sonnet"}
        jsonl_path.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")

        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(roster.states[roster.order[0]].agent_label, "Explore")

    def test_a_finished_subagents_state_does_not_go_stale_like_a_main_sessions(self):
        """"Finished" is a permanent fact about a subagent, so the
        WAITING_HOLD_SECONDS expiry that turns a main session's `waiting`
        into `idle` must not apply to it -- it isn't asking you for
        anything that could go stale."""
        self._write_subagent("firmware", "abc123", [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=10), "C:/proj", stop_reason="end_turn"),
        ])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        sub = roster.states[roster.order[0]]
        long_after = BASE + timedelta(seconds=10 + bridge.ACTIVE_RECENCY_SECONDS + bridge.WAITING_HOLD_SECONDS + 60)
        self.assertEqual(sub.derive(long_after)["st"], "waiting")

    def test_a_finished_subagent_stays_tracked_so_its_events_still_flow(self):
        # It has no circle of its own on the roster row any more, but the
        # feed still needs its 'done' line and anything after it.
        self._write_subagent("firmware", "abc123", [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=10), "C:/proj", stop_reason="end_turn"),
        ])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(len(roster.order), 1)

    def test_stable_first_seen_order_across_ticks(self):
        self._write_subagent("aaa", "111", [assistant(BASE, "C:/proj")])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        first_order = list(roster.order)

        # A second subagent appears later -- must be appended, not resorted
        # ahead of the first (e.g. by name or mtime).
        self._write_subagent("zzz", "222", [assistant(BASE, "C:/proj")])
        roster.refresh(self.session_path)
        self.assertEqual(roster.order[: len(first_order)], first_order, "existing agents must not reshuffle")
        self.assertEqual(len(roster.order), 2)

    def test_switching_selected_session_resets_the_roster(self):
        self._write_subagent("aaa", "111", [assistant(BASE, "C:/proj")])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(len(roster.order), 1)

        other_session = self.root / "other" / "sess2.jsonl"
        write_transcript(other_session, [human(BASE, "C:/other")])
        roster.refresh(other_session)
        self.assertEqual(roster.order, [], "a different selected session must not carry over the old roster")

    def test_none_session_empties_the_roster(self):
        self._write_subagent("aaa", "111", [assistant(BASE, "C:/proj")])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(len(roster.order), 1)
        roster.refresh(None)
        self.assertEqual(roster.order, [])

    def test_max_age_drops_a_stale_subagent(self):
        import os
        sub_path = self._write_subagent("aaa", "111", [assistant(BASE, "C:/proj")])
        old = __import__("time").time() - 1000
        os.utime(sub_path, (old, old))
        roster = bridge.SubagentRoster(max_age=100.0)
        self.addCleanup(roster.close)
        roster.refresh(self.session_path)
        self.assertEqual(roster.order, [], "a subagent untouched past max_age must never even be added")

    def test_subagent_replay_is_suppressed_like_any_session(self):
        self._write_subagent("aaa", "111", [
            human(BASE, "C:/proj"),
            assistant(BASE + timedelta(seconds=1), "C:/proj", stop_reason="end_turn", text="finished the task"),
        ])
        roster = bridge.SubagentRoster()
        self.addCleanup(roster.close)
        events = roster.refresh(self.session_path)
        self.assertEqual(events, [], "adopting a subagent must not replay its 'done' event from history")


if __name__ == "__main__":
    unittest.main()
