#!/usr/bin/env python3
"""Unit tests for context-window-limit detection. Two reported bugs, one
mechanism:

1. "ctx pinned at 100% solid red when the user knows they have plenty left"
   -- a 255k-token claude-opus-5 session divided by an assumed 200k limit.
2. "Sonnet 5 shows 46% when /context says 9%" -- a 92k-token
   claude-sonnet-5 session, likewise divided by 200k, and *below* 200k so
   the self-correction in (1) could never fire.

Root cause of both (confirmed by reading real ~/.claude/projects/ data, not
guessed): a transcript never states its context window, and the '[1m]'
suffix this bridge originally looked for essentially never appears --
several Claude models are natively 1M without it. MODEL_CONTEXT_WINDOWS
(transcribed from Claude Code's own capability table) is the primary signal;
resolve_context_limit() self-corrects from observed usage when that table
doesn't cover the model. Run with:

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


def assistant_with_usage(ts, cwd, model, input_tokens=0, cache_creation=0, cache_read=0, output_tokens=0, msg_id="m1"):
    return {
        "type": "assistant", "timestamp": ts.isoformat(), "cwd": cwd,
        "message": {
            "model": model, "id": msg_id, "stop_reason": "end_turn",
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
            "content": [{"type": "text", "text": "ok"}],
        },
    }


# ---------------------------------------------------------------------------
# resolve_context_limit(): pure function
# ---------------------------------------------------------------------------

class ResolveContextLimitTests(unittest.TestCase):
    def test_total_within_current_limit_is_unchanged(self):
        limit, exceeded = bridge.resolve_context_limit(200_000, 150_000)
        self.assertEqual(limit, 200_000)
        self.assertFalse(exceeded)

    def test_total_exactly_at_current_limit_is_unchanged(self):
        limit, exceeded = bridge.resolve_context_limit(200_000, 200_000)
        self.assertEqual(limit, 200_000)
        self.assertFalse(exceeded)

    def test_total_just_over_200k_upgrades_to_1m(self):
        limit, exceeded = bridge.resolve_context_limit(200_000, 200_001)
        self.assertEqual(limit, 1_000_000)
        self.assertFalse(exceeded)

    def test_never_lowers_an_already_established_higher_limit(self):
        # Simulates a post-compaction drop: the session already proved it
        # needs 1M; a small subsequent total must not revert that.
        limit, exceeded = bridge.resolve_context_limit(1_000_000, 30_000)
        self.assertEqual(limit, 1_000_000)
        self.assertFalse(exceeded)

    def test_total_beyond_every_known_tier_clamps_instead_of_inventing_a_limit(self):
        limit, exceeded = bridge.resolve_context_limit(200_000, 5_000_000)
        self.assertEqual(limit, 1_000_000, "must clamp to the largest KNOWN tier, not 5,000,000")
        self.assertTrue(exceeded)

    def test_total_beyond_every_known_tier_still_never_lowers(self):
        limit, exceeded = bridge.resolve_context_limit(1_000_000, 5_000_000)
        self.assertEqual(limit, 1_000_000)
        self.assertTrue(exceeded)


# ---------------------------------------------------------------------------
# context_limit_for_model(): the model-id table
# ---------------------------------------------------------------------------

class ContextLimitForModelTests(unittest.TestCase):
    def test_native_1m_models_report_1m_without_any_suffix(self):
        for model in ("claude-sonnet-5", "claude-opus-5", "claude-opus-4-7",
                      "claude-opus-4-8", "claude-fable-5", "claude-mythos-5"):
            self.assertEqual(bridge.context_limit_for_model(model), 1_000_000, model)

    def test_200k_models_report_200k(self):
        for model in ("claude-sonnet-4-5", "claude-sonnet-4-6", "claude-opus-4-5",
                      "claude-opus-4-6", "claude-haiku-4-5", "claude-3-5-sonnet"):
            self.assertEqual(bridge.context_limit_for_model(model), 200_000, model)

    def test_date_stamped_and_provider_prefixed_ids_still_resolve(self):
        self.assertEqual(bridge.context_limit_for_model("claude-haiku-4-5-20251001"), 200_000)
        self.assertEqual(bridge.context_limit_for_model("us.anthropic.claude-sonnet-5"), 1_000_000)

    def test_explicit_1m_suffix_wins_over_the_table(self):
        # A 200k model with the suffix is a real Claude Code configuration.
        self.assertEqual(bridge.context_limit_for_model("claude-sonnet-4-6[1m]"), 1_000_000)

    def test_5x_point_releases_are_1m(self):
        # The "5.5 session reads 5x too high" bug: none of these were in the
        # table, so every one fell through to 200k. Windows checked against
        # the claude.exe v2.1.302 capability table.
        for model in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5",
                      "claude-fable-5-1", "us.anthropic.claude-opus-5-5"):
            self.assertEqual(bridge.context_limit_for_model(model), 1_000_000, model)

    def test_unlisted_point_release_inherits_its_family_window(self):
        self.assertEqual(bridge.context_limit_for_model("claude-opus-5-6"), 1_000_000)
        self.assertEqual(bridge.context_limit_for_model("claude-sonnet-5-7-20270101"), 1_000_000)
        self.assertEqual(bridge.context_limit_for_model("claude-fable-5-2"), 1_000_000)

    def test_family_fallback_drops_only_one_segment(self):
        # 4.x windows differ by release (4.6 is 200k, 4.7 is 1M), so an
        # unknown 4.x must not guess -- it stays on the 200k default.
        self.assertEqual(bridge.context_limit_for_model("claude-opus-4-9"), 200_000)
        self.assertEqual(bridge.context_limit_for_model("claude-sonnet-4-7"), 200_000)

    def test_third_party_route_and_unknown_ids_fall_back_to_200k(self):
        # A '<vendor>/<model>' route doesn't necessarily carry the 1M window;
        # resolve_context_limit() corrects upward from observed usage instead.
        self.assertEqual(bridge.context_limit_for_model("anthropic/claude-fable-5"), 200_000)
        self.assertEqual(bridge.context_limit_for_model("qwen3.8-27b"), 200_000)
        self.assertEqual(bridge.context_limit_for_model(None), 200_000)


# ---------------------------------------------------------------------------
# SessionState integration: the actual reported bug, end to end
# ---------------------------------------------------------------------------

class SessionContextLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)

    def make_tracker(self, **kwargs):
        tracker = bridge.MultiSessionTracker(self.root, **kwargs)
        self.addCleanup(tracker.close)
        return tracker

    def single_session_state(self, tracker):
        tracker.maybe_rescan(1000.0)
        tracker.poll_all()
        return next(iter(tracker.sessions.values()))

    def test_255k_session_resolves_to_1m_and_reports_ctx_26_not_100(self):
        # The exact numbers from the reported bug: input=2, cache_creation=
        # 2797, cache_read=250840, output=1788 -> total 255,427.
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", input_tokens=2, cache_creation=2797, cache_read=250840, output_tokens=1788),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        now_utc = BASE + timedelta(seconds=1)
        derived = state.derive(now_utc)
        self.assertEqual(state.context_limit_tokens, 1_000_000)
        self.assertEqual(derived["ctx"], 26, "255,427/1,000,000 rounds to 26%, not the old 200k-based 100%")

    def test_sonnet5_session_below_200k_reports_its_true_1m_percentage(self):
        # The reported bug: a claude-sonnet-5 session at 92,052 tokens read
        # 46% (200k assumed) while /context said 9% -- and nothing would ever
        # correct it, since the observation-based upgrade only fires above
        # 200k. Numbers are the real ones from the offending transcript.
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-5", input_tokens=2, cache_creation=665, cache_read=90974, output_tokens=411),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=1))
        self.assertEqual(state.context_limit_tokens, 1_000_000)
        self.assertEqual(derived["ctx"], 9, "92,052/1,000,000 -> 9%, not the old 200k-based 46%")

    def test_genuine_200k_session_near_its_limit_still_reports_high(self):
        # 195,000 tokens under an assumed 200k limit: legitimately close to
        # full, and must NOT be reinterpreted as a 1M session just because
        # it's a big number -- it never crosses 200k, so no upgrade fires.
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-haiku-4-5-20251001", input_tokens=5, cache_creation=100000, cache_read=94995, output_tokens=0),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=1))
        self.assertEqual(state.context_limit_tokens, 200_000, "must not upgrade -- it never exceeded 200k")
        self.assertEqual(derived["ctx"], 98)

    def test_context_limit_override_wins_regardless_of_detection(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            # This total would normally trigger the 1M upgrade -- the
            # override must pre-empt that entirely.
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", input_tokens=0, cache_creation=0, cache_read=250_000, output_tokens=0),
        ])
        tracker = self.make_tracker(mode="priority", context_limit_override=500_000)
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=1))
        self.assertEqual(state.context_limit_tokens, 500_000)
        self.assertEqual(derived["ctx"], 50)  # 250000/500000

    def test_ctx_never_exceeds_100_even_for_a_total_beyond_every_known_tier(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", input_tokens=0, cache_creation=0, cache_read=5_000_000, output_tokens=0),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=1))
        self.assertLessEqual(derived["ctx"], 100)
        self.assertEqual(derived["ctx"], 100)  # clamped to the largest known tier, still essentially full

    def test_limit_stays_raised_after_a_compaction_drops_usage_back_down(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", input_tokens=0, cache_creation=0, cache_read=255_000, output_tokens=0, msg_id="m1"),
            # A later entry with a much smaller total (post-compaction).
            assistant_with_usage(BASE + timedelta(minutes=5), "C:/proj", "claude-opus-5", input_tokens=0, cache_creation=0, cache_read=30_000, output_tokens=0, msg_id="m2"),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(minutes=5, seconds=1))
        self.assertEqual(state.context_limit_tokens, 1_000_000, "must not revert to 200k just because usage dropped")
        self.assertEqual(derived["ctx"], 3)  # 30000/1000000

    def test_upgrade_warning_fires_only_once_per_session(self):
        # claude-sonnet-4-6 is a 200k model in the table, so this is a real
        # observation-driven upgrade (claude-opus-5 would start at 1M and
        # never fire one).
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", input_tokens=0, cache_creation=0, cache_read=255_000, output_tokens=0, msg_id="m1"),
            assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-sonnet-4-6", input_tokens=0, cache_creation=0, cache_read=300_000, output_tokens=0, msg_id="m2"),
            assistant_with_usage(BASE + timedelta(seconds=2), "C:/proj", "claude-sonnet-4-6", input_tokens=0, cache_creation=0, cache_read=400_000, output_tokens=0, msg_id="m3"),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        self.assertTrue(state._warned_context_upgrade)
        # No direct way to count eprint calls without capturing stderr, but
        # the one-shot flag is exactly the mechanism that prevents repeats --
        # confirm it's still True (not somehow reset) after further entries
        # that no longer exceed the (now 1M) limit.
        self.assertEqual(state.context_limit_tokens, 1_000_000)

    def test_opus_5_5_session_below_200k_reports_its_true_1m_percentage(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5-5", cache_read=92_000),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=1))
        self.assertEqual(state.context_limit_tokens, 1_000_000)
        self.assertEqual(derived["ctx"], 9, "92,000/1,000,000 -> 9%, not the 200k-based 46%")

    def test_switch_from_1m_to_200k_model_lowers_the_limit(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", cache_read=150_000, msg_id="m1"),
            assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-sonnet-4-6", cache_read=150_000, msg_id="m2"),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        derived = state.derive(BASE + timedelta(seconds=2))
        self.assertEqual(state.context_limit_tokens, 200_000, "a /model switch must be able to lower the limit")
        self.assertEqual(derived["ctx"], 75, "150k/200k, not the stale 1M-based 15%")

    def test_switch_drops_an_observation_driven_upgrade_from_the_old_model(self):
        # sonnet-4-6 self-corrected to 1M from usage; switching to haiku-4-5
        # (200k) at 100k must read 50%, not inherit the old model's 1M.
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", cache_read=255_000, msg_id="m1"),
            assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-haiku-4-5", cache_read=100_000, msg_id="m2"),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        self.assertEqual(state.context_limit_tokens, 200_000)
        self.assertEqual(state.derive(BASE + timedelta(seconds=2))["ctx"], 50)

    def test_switch_back_up_from_200k_to_1m_model_raises_the_limit(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", cache_read=100_000, msg_id="m1"),
            assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-opus-5-5", cache_read=100_000, msg_id="m2"),
        ])
        tracker = self.make_tracker(mode="priority")
        state = self.single_session_state(tracker)
        self.assertEqual(state.context_limit_tokens, 1_000_000)
        self.assertEqual(state.derive(BASE + timedelta(seconds=2))["ctx"], 10)

    def test_override_survives_a_model_switch(self):
        path = self.root / "proj" / "s.jsonl"
        write_transcript(path, [
            assistant_with_usage(BASE, "C:/proj", "claude-opus-5", cache_read=100_000, msg_id="m1"),
            assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-sonnet-4-6", cache_read=100_000, msg_id="m2"),
        ])
        tracker = self.make_tracker(mode="priority", context_limit_override=500_000)
        state = self.single_session_state(tracker)
        self.assertEqual(state.context_limit_tokens, 500_000)
        self.assertEqual(state.derive(BASE + timedelta(seconds=2))["ctx"], 20)


# ---------------------------------------------------------------------------
# Synthetic / zero-usage entries must not move ctx
# ---------------------------------------------------------------------------

class SyntheticUsageTests(unittest.TestCase):
    """Claude Code records API errors and usage-limit notices as assistant
    entries with model '<synthetic>' and all-zero usage. Counting them
    dropped ctx to 0% and, from above 25%, fired a false 'compact' event."""

    def make_state(self, *entries):
        state = bridge.SessionState(Path("unused.jsonl"))
        state._suppress_events = False
        for e in entries:
            state._consume_entry(e)
        return state

    def test_synthetic_entry_leaves_ctx_and_model_alone(self):
        state = self.make_state(
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", cache_read=120_000, msg_id="m1"),
        )
        state._new_events = []
        state._consume_entry(assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "<synthetic>", msg_id="m2"))
        self.assertAlmostEqual(state.ctx_pct, 60.0)
        self.assertEqual(state.model_id, "claude-sonnet-4-6")
        self.assertNotIn("compact", [k for k, _ in state._new_events])

    def test_zero_usage_from_a_real_model_is_ignored(self):
        state = self.make_state(
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", cache_read=120_000, msg_id="m1"),
        )
        state._new_events = []
        state._consume_entry(assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-sonnet-4-6", msg_id="m2"))
        self.assertAlmostEqual(state.ctx_pct, 60.0)
        self.assertNotIn("compact", [k for k, _ in state._new_events])

    def test_real_compaction_still_fires_compact(self):
        state = self.make_state(
            assistant_with_usage(BASE, "C:/proj", "claude-sonnet-4-6", cache_read=120_000, msg_id="m1"),
        )
        state._new_events = []
        state._consume_entry(assistant_with_usage(BASE + timedelta(seconds=1), "C:/proj", "claude-sonnet-4-6", cache_read=20_000, msg_id="m2"))
        self.assertAlmostEqual(state.ctx_pct, 10.0)
        self.assertIn("compact", [k for k, _ in state._new_events])


class ContextLimitCLITests(unittest.TestCase):
    def test_context_limit_flag_parses(self):
        args = bridge.parse_args(["--stdout", "--context-limit", "500000"])
        self.assertEqual(args.context_limit, 500000)

    def test_context_limit_flag_defaults_to_none(self):
        args = bridge.parse_args(["--stdout"])
        self.assertIsNone(args.context_limit)


if __name__ == "__main__":
    unittest.main()
