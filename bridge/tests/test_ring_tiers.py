#!/usr/bin/env python3
"""Unit tests for the wkc/h5c/ctxc ring-colour tiers: requirements.md's
"Ring colour = pace, not magnitude" and PROTOCOL.md's tier table.

Pure arithmetic with sharp edges -- every guard, both exact ratio
boundaries (1.0 and 1.25), clock-skew clamping, unknown (-1) inputs, and
the two scenarios the user named by hand (90% late = green, 20% early =
red) are each their own test. Run with:

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
FIVE_H = bridge.FIVE_HOUR_WINDOW_SECONDS
SEVEN_D = bridge.SEVEN_DAY_WINDOW_SECONDS


def resets_in(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# The two scenarios the user named by hand -- "if these don't pass, nothing
# else matters"
# ---------------------------------------------------------------------------

class NamedScenarioTests(unittest.TestCase):
    def test_90_percent_used_with_an_hour_left_is_green(self):
        # "An hour left" reads naturally as late in the *weekly* window (an
        # hour is a small slice of 7 days; against the 5h session window it
        # would mean elapsed_frac=0.8/expected=80%, which is NOT what makes
        # this example green -- against the 7-day window, 1h left is
        # elapsed_frac=0.994/expected=99.4%, comfortably above 90% actual).
        tier = bridge.pace_tier(90, resets_in(3600), SEVEN_D, NOW)
        self.assertEqual(tier, 0, "90% used with an hour left in the week must be green")

    def test_20_percent_used_ten_minutes_in_is_red(self):
        # "Ten minutes into the window" reads naturally as the 5-hour
        # session window -- ten minutes left in a 5h window means 4h50m
        # (17400s) still remain.
        tier = bridge.pace_tier(20, resets_in(FIVE_H - 600), FIVE_H, NOW)
        self.assertEqual(tier, 2, "20% used ten minutes into the session window must be red")


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------

class GuardTests(unittest.TestCase):
    def test_floor_below_5_percent_is_always_ok_even_if_ratio_would_be_huge(self):
        # Reset time chosen so expected_pct is tiny (window barely started)
        # -- without the floor guard this would compute a huge ratio.
        tier = bridge.pace_tier(4, resets_in(FIVE_H - 1), FIVE_H, NOW)
        self.assertEqual(tier, 0)

    def test_exactly_5_percent_is_not_floored_and_proceeds_to_ratio_math(self):
        # 5.0 itself is NOT "< 5%", so this must NOT be forced to 0 by the
        # floor -- set up a reset time where the honest ratio is clearly red,
        # and confirm the floor guard doesn't swallow it.
        tier = bridge.pace_tier(5, resets_in(FIVE_H - 1), FIVE_H, NOW)  # expected_pct ~ 0
        self.assertEqual(tier, 2, "5% exactly must reach the ratio math, not be floored to ok")

    def test_ceiling_at_99_percent_is_always_crit_even_if_ratio_would_be_ok(self):
        # Window just ended (time_until_reset clamps to 0) -> expected_pct
        # ~100 -> ratio 99/100 < 1.0, which would be green WITHOUT the
        # ceiling guard. The ceiling must override that.
        tier = bridge.pace_tier(99, resets_in(-3600), FIVE_H, NOW)
        self.assertEqual(tier, 2, "99% actual must always be crit, regardless of pace")

    def test_just_under_the_ceiling_is_not_force_crit(self):
        tier = bridge.pace_tier(98, resets_in(-3600), FIVE_H, NOW)  # expected_pct ~100, ratio ~0.98
        self.assertEqual(tier, 0, "98% must reach the honest ratio math, not be ceiling-forced")


# ---------------------------------------------------------------------------
# Ratio bands, both exact boundaries (1.0 and 1.25)
# ---------------------------------------------------------------------------

class RatioBandTests(unittest.TestCase):
    """All against a fixed setup: half the 5h window remains ->
    elapsed_frac=0.5 -> expected_pct=50, so actual_pct alone controls the
    ratio (actual/50) with clean numbers."""

    HALF_WINDOW_RESET = resets_in(FIVE_H / 2)

    def tier_at(self, actual_pct):
        return bridge.pace_tier(actual_pct, self.HALF_WINDOW_RESET, FIVE_H, NOW)

    def test_ratio_exactly_1_0_is_ok_not_warn(self):
        self.assertEqual(self.tier_at(50), 0)  # ratio == 1.0 exactly

    def test_ratio_just_over_1_0_is_warn(self):
        self.assertEqual(self.tier_at(51), 1)  # ratio 1.02

    def test_ratio_just_under_1_25_is_still_warn(self):
        self.assertEqual(self.tier_at(62), 1)  # ratio 1.24

    def test_ratio_exactly_1_25_is_warn_not_crit(self):
        self.assertEqual(self.tier_at(62.5), 1)  # ratio == 1.25 exactly

    def test_ratio_just_over_1_25_is_crit(self):
        self.assertEqual(self.tier_at(63), 2)  # ratio 1.26

    def test_ratio_well_over_1_25_is_crit(self):
        self.assertEqual(self.tier_at(75), 2)  # ratio 1.5


# ---------------------------------------------------------------------------
# Clock skew / stale cached reset time -- must clamp, never crash
# ---------------------------------------------------------------------------

class ClockSkewTests(unittest.TestCase):
    def test_reset_time_already_in_the_past_clamps_to_zero_time_left(self):
        # time_until_reset negative -> clamped to 0 -> elapsed_frac=1 ->
        # expected_pct=100 -> ratio = actual/100, a sane number, not garbage.
        tier = bridge.pace_tier(80, resets_in(-7200), FIVE_H, NOW)
        self.assertEqual(tier, 0)  # 80/100 = 0.8 <= 1.0

    def test_reset_time_far_beyond_the_window_clamps_to_full_window_left(self):
        # time_until_reset > window_seconds -> clamped to window_seconds ->
        # elapsed_frac=0 -> expected_pct=0 -> the divide-by-zero guard, not
        # a crash, and (since actual cleared the floor) reads as crit.
        tier = bridge.pace_tier(10, resets_in(FIVE_H * 3), FIVE_H, NOW)
        self.assertEqual(tier, 2)

    def test_reset_time_far_in_the_past_does_not_crash(self):
        tier = bridge.pace_tier(10, resets_in(-999999), FIVE_H, NOW)
        self.assertIn(tier, (0, 1, 2))


# ---------------------------------------------------------------------------
# Unknown inputs
# ---------------------------------------------------------------------------

class UnknownInputTests(unittest.TestCase):
    def test_minus_one_sentinel_is_ok_not_crit(self):
        # Choosing ok/green for unknown h5/wk: colouring a ring red because
        # the OAuth endpoint was unreachable would look like a usage crisis
        # when it's actually a network problem.
        self.assertEqual(bridge.pace_tier(-1, resets_in(3600), FIVE_H, NOW), 0)

    def test_no_reset_time_is_ok(self):
        self.assertEqual(bridge.pace_tier(50, None, FIVE_H, NOW), 0)

    def test_none_actual_is_ok(self):
        self.assertEqual(bridge.pace_tier(None, resets_in(3600), FIVE_H, NOW), 0)

    def test_both_unknown_is_ok(self):
        self.assertEqual(bridge.pace_tier(-1, None, FIVE_H, NOW), 0)


# ---------------------------------------------------------------------------
# ctxc: fixed thresholds, not pace
# ---------------------------------------------------------------------------

class ContextTierTests(unittest.TestCase):
    def test_below_50_is_ok(self):
        for v in (0, 1, 49, 49.9):
            with self.subTest(v=v):
                self.assertEqual(bridge.context_tier(v), 0)

    def test_50_to_74_is_warn(self):
        for v in (50, 60, 74, 74.9):
            with self.subTest(v=v):
                self.assertEqual(bridge.context_tier(v), 1)

    def test_75_and_up_is_crit(self):
        for v in (75, 90, 100):
            with self.subTest(v=v):
                self.assertEqual(bridge.context_tier(v), 2)

    def test_non_numeric_is_ok_not_a_crash(self):
        self.assertEqual(bridge.context_tier(None), 0)
        self.assertEqual(bridge.context_tier("not a number"), 0)


# ---------------------------------------------------------------------------
# UsagePoller.tiers(): recomputed fresh each call, cached-h5/wk-aware
# ---------------------------------------------------------------------------

class UsagePollerTiersTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        creds = Path(self._tmpdir.name) / "creds.json"
        creds.write_text('{"claudeAiOauth": {"accessToken": "tok"}}', encoding="utf-8")
        self.creds = creds

    def make_poller(self):
        return bridge.UsagePoller(
            interval=bridge.USAGE_INTERVAL_MIN, credentials_path=self.creds, cli_version="9.9.9",
            http_get=lambda token, cli_version: {
                "five_hour": {"utilization": 90.0, "resets_at": resets_in(3600).isoformat()},
                "seven_day": {"utilization": 20.0, "resets_at": resets_in(SEVEN_D - 600).isoformat()},
            },
        )

    def test_never_polled_reports_ok_for_both_rings(self):
        poller = self.make_poller()  # have_good False, h5/wk still -1
        h5c, wkc = poller.tiers(NOW)
        self.assertEqual((h5c, wkc), (0, 0))

    def test_tiers_reflect_the_last_good_poll_and_move_with_now_utc(self):
        poller = self.make_poller()
        poller.maybe_poll(0.0)
        self.assertTrue(poller.have_good)
        # five_hour: 90% actual, 1h left in a 5h window -> expected 80%,
        # ratio 1.125 -> warn.
        h5c, wkc = poller.tiers(NOW)
        self.assertEqual(h5c, 1)
        # An hour later (now well past the 5h window's reset), the SAME
        # cached h5=90 against the same (now-past) reset time clamps to
        # "window over" -> expected 100% -> ratio 0.9 -> ok. Proves tiers()
        # recomputes against the now_utc passed in, not a cached tier.
        h5c_later, _ = poller.tiers(NOW + timedelta(hours=2))
        self.assertEqual(h5c_later, 0)


if __name__ == "__main__":
    unittest.main()
