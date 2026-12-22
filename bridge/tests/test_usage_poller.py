#!/usr/bin/env python3
"""Unit tests for UsagePoller's backoff/caching behavior against the real
OAuth usage endpoint's failure modes -- exercised entirely against a
scripted stub HTTP seam (UsagePoller.http_get), never touching the network.

Run with:
    python -m unittest discover -s bridge/tests -v
or:
    python -m unittest bridge.tests.test_usage_poller -v      (from repo root)
    python -m unittest test_usage_poller -v                    (from bridge/tests/)

stdlib only (unittest + unittest.mock), no pytest dependency.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


def make_credentials_file(dir_path: Path, token: str = "fake-token-abc") -> Path:
    p = dir_path / "credentials.json"
    p.write_text(json.dumps({"claudeAiOauth": {"accessToken": token}}), encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# UsagePoller: backoff / caching, driven by a scripted http_get stub
# ---------------------------------------------------------------------------

class ScriptedHttp:
    """Stand-in for UsagePoller.http_get: a list of zero-arg steps consumed
    in order. Each step returns a dict (success) or raises (failure) -- see
    the ok/http_error/network_error/malformed_200 factories below. Raises
    loudly if a test calls it more times than it scripted, so an assertion
    about call count doubles as a check against extra/missing polls."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, token, cli_version):
        self.calls += 1
        if not self.steps:
            raise AssertionError("ScriptedHttp exhausted: http_get was called more times than the test scripted")
        return self.steps.pop(0)()


def ok(h5=20.0, wk=30.0, h5r="2026-01-01T00:00:00+00:00", wkr="2026-01-08T00:00:00+00:00"):
    data = {
        "five_hour": {"utilization": h5, "resets_at": h5r},
        "seven_day": {"utilization": wk, "resets_at": wkr},
    }
    return lambda: data


def http_error(status):
    def _raise():
        raise bridge.UsageEndpointError(f"HTTP {status}", status=status)
    return _raise


def network_error():
    """A socket-level failure (timeout, DNS, connection reset, ...) -- what
    fetch_usage's generic `except Exception` branch wraps into a status-less
    UsageEndpointError."""
    def _raise():
        raise bridge.UsageEndpointError("TimeoutError: timed out")
    return _raise


def malformed_200():
    """A 200 whose body isn't parseable JSON. Raises a *raw*, unwrapped
    json.JSONDecodeError (rather than a UsageEndpointError) specifically to
    prove UsagePoller._poll's generic `except Exception` fallback treats any
    http_get failure as a failure -- not just the documented exception type.
    fetch_usage's own translation of this exact case into UsageEndpointError
    is covered separately in FetchUsageParsingTests."""
    def _raise():
        json.loads("{not valid json")
    return _raise


class UsagePollerBackoffTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.creds = make_credentials_file(Path(self._tmpdir.name))

    def tearDown(self):
        self._tmpdir.cleanup()

    def make_poller(self, steps, interval=bridge.USAGE_INTERVAL_MIN):
        stub = ScriptedHttp(steps)
        poller = bridge.UsagePoller(
            interval=interval, credentials_path=self.creds, cli_version="9.9.9", http_get=stub
        )
        return poller, stub

    @staticmethod
    def run_polls(poller, n):
        """Advance the fake clock exactly to each scheduled poll time, n
        times, so every call is a real poll (maybe_poll never skips it)."""
        for _ in range(n):
            poller.maybe_poll(poller.next_poll_mono)

    # -- floor: never faster than once a minute, even if asked -------------

    def test_interval_floor_enforced_even_if_configured_lower(self):
        poller, _ = self.make_poller([ok()], interval=5.0)  # asked for 5s
        self.assertEqual(poller.interval, bridge.USAGE_INTERVAL_MIN)  # clamped to the floor
        self.assertEqual(poller.backoff, bridge.USAGE_INTERVAL_MIN)  # starting backoff is the clamped interval

    # -- growth + cap --------------------------------------------------------

    def test_backoff_grows_and_caps_on_consecutive_failures(self):
        # 60 -> 120 -> 240 -> 480 -> 960 -> 1800(cap) -> 1800
        poller, stub = self.make_poller([http_error(429) for _ in range(6)])
        expected = [120.0, 240.0, 480.0, 960.0, 1800.0, 1800.0]
        seen = []
        for _ in range(6):
            self.run_polls(poller, 1)
            seen.append(poller.backoff)
        self.assertEqual(seen, expected)
        self.assertLessEqual(max(seen), bridge.USAGE_BACKOFF_MAX)
        self.assertEqual(stub.calls, 6)

    def test_backoff_resets_after_success(self):
        steps = [http_error(429), http_error(429), ok(h5=42.0, wk=17.0)]
        poller, _ = self.make_poller(steps)
        self.run_polls(poller, 3)
        self.assertEqual(poller.backoff, bridge.USAGE_INTERVAL_MIN)
        self.assertEqual((poller.h5, poller.wk), (42, 17))

    # -- caching: last-good survives failures, -1 only if never good -------

    def test_cached_values_served_through_a_run_of_mixed_failures(self):
        steps = [ok(h5=55.0, wk=66.0), http_error(429), http_error(500), network_error(), malformed_200()]
        poller, stub = self.make_poller(steps)

        self.run_polls(poller, 1)  # the good response
        self.assertTrue(poller.have_good)
        self.assertEqual((poller.h5, poller.wk), (55, 66))

        for _ in range(4):  # each of the four failure flavors in turn
            self.run_polls(poller, 1)
            self.assertEqual((poller.h5, poller.wk), (55, 66), "cached values must survive a failed poll")
            self.assertTrue(poller.have_good)

        self.assertEqual(stub.calls, 5)

    def test_never_good_response_reports_minus_one(self):
        steps = [http_error(429), http_error(500), network_error(), malformed_200()]
        poller, _ = self.make_poller(steps)
        for _ in range(4):
            self.run_polls(poller, 1)
            self.assertFalse(poller.have_good)
            self.assertEqual((poller.h5, poller.wk, poller.h5r, poller.wkr), (-1, -1, "", ""))

    # -- the exact sequence the task asked for ------------------------------

    def test_full_mixed_sequence_200_429x3_then_200(self):
        # 200 -> 429 -> 429 -> 429 -> 200, with a network timeout and a
        # malformed 200 woven into the failure run.
        steps = [
            ok(h5=10.0, wk=20.0),
            http_error(429),
            http_error(429),
            network_error(),
            http_error(429),
            malformed_200(),
            ok(h5=80.0, wk=90.0),
        ]
        poller, stub = self.make_poller(steps)

        self.run_polls(poller, 1)
        self.assertEqual((poller.h5, poller.wk), (10, 20))
        self.assertEqual(poller.backoff, bridge.USAGE_INTERVAL_MIN)  # reset after the first success

        for _ in range(5):  # the five failures in the middle
            prev_backoff = poller.backoff
            self.run_polls(poller, 1)
            self.assertEqual((poller.h5, poller.wk), (10, 20), "must keep serving the first good response")
            self.assertGreater(poller.backoff, prev_backoff, "backoff must grow on each consecutive failure")

        self.run_polls(poller, 1)  # the final success
        self.assertEqual((poller.h5, poller.wk), (80, 90))
        self.assertEqual(poller.backoff, bridge.USAGE_INTERVAL_MIN)  # reset again
        self.assertEqual(stub.calls, 7)

    def test_maybe_poll_skips_before_scheduled_time(self):
        poller, stub = self.make_poller([ok()])
        poller.maybe_poll(-1000.0)  # long before next_poll_mono (0.0 initially)
        self.assertEqual(stub.calls, 0)
        poller.maybe_poll(0.0)
        self.assertEqual(stub.calls, 1)


# ---------------------------------------------------------------------------
# UsagePoller: OAuth token refresh + write-back to the credentials file
# ---------------------------------------------------------------------------

NOW = 1_800_000_000.0  # fixed wall clock for expiry maths


class RecordingRefresh:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []

    def __call__(self, refresh_token, scopes):
        self.calls.append((refresh_token, list(scopes)))
        if not self.steps:
            raise AssertionError("RecordingRefresh exhausted")
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class TokenRefreshTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.creds = Path(self._tmpdir.name) / "credentials.json"

    def tearDown(self):
        self._tmpdir.cleanup()

    def write_creds(self, access="old-access", refresh="old-refresh", expires_in=3600.0, **extra):
        oauth = {
            "accessToken": access,
            "refreshToken": refresh,
            "expiresAt": int((NOW + expires_in) * 1000) if expires_in is not None else 0,
            "scopes": ["user:inference", "user:profile"],
            "subscriptionType": "max",
        }
        self.creds.write_text(json.dumps({"claudeAiOauth": oauth, "organizationUuid": "org-1", **extra}), encoding="utf-8")

    def read_creds(self):
        return json.loads(self.creds.read_text(encoding="utf-8"))

    def make_poller(self, usage_steps, refresh_steps):
        usage = ScriptedHttp(usage_steps)
        tokens_seen = []
        orig_call = usage.__call__

        def get(token, cli_version):
            tokens_seen.append(token)
            return orig_call(token, cli_version)

        refresh = RecordingRefresh(refresh_steps)
        poller = bridge.UsagePoller(
            interval=bridge.USAGE_INTERVAL_MIN, credentials_path=self.creds, cli_version="9.9.9",
            http_get=get, http_refresh=refresh, clock=lambda: NOW,
        )
        return poller, tokens_seen, refresh

    def test_valid_token_is_not_refreshed(self):
        self.write_creds(expires_in=3600)
        poller, tokens, refresh = self.make_poller([ok(h5=4.0, wk=27.0)], [])
        poller.maybe_poll(0.0)
        self.assertEqual(tokens, ["old-access"])
        self.assertEqual(refresh.calls, [])
        self.assertEqual((poller.h5, poller.wk), (4, 27))

    def test_expired_token_is_refreshed_and_saved_preserving_other_fields(self):
        self.write_creds(expires_in=-10)
        poller, tokens, refresh = self.make_poller(
            [ok(h5=4.0, wk=27.0)],
            [{"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 28800,
              "scope": "user:inference user:profile"}],
        )
        poller.maybe_poll(0.0)
        self.assertEqual(refresh.calls, [("old-refresh", ["user:inference", "user:profile"])])
        self.assertEqual(tokens, ["new-access"])
        self.assertEqual((poller.h5, poller.wk), (4, 27))
        saved = self.read_creds()
        self.assertEqual(saved["organizationUuid"], "org-1")
        oauth = saved["claudeAiOauth"]
        self.assertEqual(oauth["accessToken"], "new-access")
        self.assertEqual(oauth["refreshToken"], "new-refresh")
        self.assertEqual(oauth["expiresAt"], int((NOW + 28800) * 1000))
        self.assertEqual(oauth["subscriptionType"], "max")
        self.assertFalse(list(Path(self._tmpdir.name).glob("*.bridge-tmp")))

    def test_token_inside_refresh_margin_is_refreshed_early(self):
        self.write_creds(expires_in=bridge.TOKEN_REFRESH_MARGIN_SECONDS - 1)
        poller, tokens, refresh = self.make_poller([ok()], [{"access_token": "new-access", "expires_in": 3600}])
        poller.maybe_poll(0.0)
        self.assertEqual(len(refresh.calls), 1)
        # No refresh_token in the response: the old one stays valid (CLI rule).
        self.assertEqual(self.read_creds()["claudeAiOauth"]["refreshToken"], "old-refresh")

    def test_401_with_unexpired_token_triggers_one_refresh_and_retry(self):
        self.write_creds(expires_in=3600)
        poller, tokens, refresh = self.make_poller(
            [http_error(401), ok(h5=9.0, wk=9.0)],
            [{"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}],
        )
        poller.maybe_poll(0.0)
        self.assertEqual(tokens, ["old-access", "new-access"])
        self.assertEqual((poller.h5, poller.wk), (9, 9))
        self.assertEqual(poller.backoff, bridge.USAGE_INTERVAL_MIN)

    def test_failed_refresh_backs_off_and_reports_minus_one(self):
        self.write_creds(expires_in=-10)
        poller, tokens, refresh = self.make_poller([], [bridge.UsageEndpointError("token refresh HTTP 400", status=400)])
        poller.maybe_poll(0.0)
        self.assertEqual(tokens, [])
        self.assertEqual((poller.h5, poller.wk), (-1, -1))
        self.assertGreater(poller.backoff, bridge.USAGE_INTERVAL_MIN)
        self.assertEqual(self.read_creds()["claudeAiOauth"]["accessToken"], "old-access")  # untouched

    def test_logged_out_stub_file_makes_no_requests(self):
        # What Claude Code leaves behind after a logout: right shape, empty tokens.
        self.write_creds(access="", refresh="", expires_in=None)
        poller, tokens, refresh = self.make_poller([], [])
        with mock.patch.object(bridge, "eprint") as ep:
            poller.maybe_poll(0.0)
        self.assertEqual((tokens, refresh.calls), ([], []))
        self.assertTrue(poller.auth_needed)
        self.assertIn("sign-in needed", ep.call_args[0][0])

    def test_skips_refresh_when_another_process_already_refreshed(self):
        self.write_creds(expires_in=-10)
        poller, tokens, refresh = self.make_poller([ok()], [])
        oauth = poller._load_own()
        # Another bridge refreshes between our read and our refresh attempt.
        self.write_creds(access="cli-access", refresh="cli-refresh", expires_in=3600)
        self.assertEqual(poller._refresh(oauth)["accessToken"], "cli-access")
        self.assertEqual(refresh.calls, [])

    def test_unsaveable_refresh_is_kept_in_memory(self):
        self.write_creds(expires_in=-10)
        poller, tokens, refresh = self.make_poller(
            [ok(), ok()], [{"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 3600}]
        )
        with mock.patch.object(bridge.os, "replace", side_effect=PermissionError("locked")), \
                mock.patch.object(bridge, "eprint"):
            poller.maybe_poll(0.0)
        self.assertEqual(self.read_creds()["claudeAiOauth"]["accessToken"], "old-access")
        poller.maybe_poll(poller.next_poll_mono)
        self.assertEqual(tokens, ["new-access", "new-access"])  # no second refresh
        self.assertEqual(len(refresh.calls), 1)


# ---------------------------------------------------------------------------
# UsagePoller.problem: what tray.py turns into a notification
# ---------------------------------------------------------------------------

class UsageProblemTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.creds = make_credentials_file(Path(self._tmpdir.name))
        self._ep = mock.patch.object(bridge, "eprint")
        self._ep.start()

    def tearDown(self):
        self._ep.stop()
        self._tmpdir.cleanup()

    def make_poller(self, steps):
        return bridge.UsagePoller(
            interval=bridge.USAGE_INTERVAL_MIN, credentials_path=self.creds, cli_version="9.9.9",
            http_get=ScriptedHttp(steps),
        )

    def test_no_problem_while_usage_flows(self):
        poller = self.make_poller([ok()])
        poller.maybe_poll(0.0)
        self.assertIsNone(poller.problem)

    def test_logged_out_is_a_problem_immediately(self):
        self.creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": ""}}), encoding="utf-8")
        poller = self.make_poller([])
        poller.maybe_poll(0.0)
        self.assertIn("sign-in needed", poller.problem)
        self.assertTrue(poller.auth_needed)

    def test_auth_rejection_is_a_problem_immediately(self):
        poller = self.make_poller([http_error(401)])
        poller.maybe_poll(0.0)
        self.assertIn("sign-in needed", poller.problem)
        self.assertTrue(poller.auth_needed)

    def test_fresh_login_is_picked_up_without_waiting_out_backoff(self):
        poller = self.make_poller([http_error(401), ok()])
        poller.maybe_poll(0.0)
        self.assertTrue(poller.auth_needed)
        poller.maybe_poll(1.0)  # still backing off, file untouched: no request
        self.assertTrue(poller.auth_needed)
        # `claude auth login` rewrites the file mid-backoff
        self.creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "new"}}), encoding="utf-8")
        os.utime(self.creds, (time.time() + 5, time.time() + 5))
        poller.maybe_poll(2.0)
        self.assertFalse(poller.auth_needed)
        self.assertIsNone(poller.problem)

    def test_transient_failures_only_become_a_problem_after_grace(self):
        poller = self.make_poller([http_error(429), http_error(503), network_error(), ok()])
        # _poll() directly: the point is elapsed failure time, not backoff scheduling.
        poller._poll(0.0)
        self.assertIsNone(poller.problem)
        poller._poll(bridge.USAGE_PROBLEM_GRACE_SECONDS - 1)
        self.assertIsNone(poller.problem)
        poller._poll(bridge.USAGE_PROBLEM_GRACE_SECONDS)
        self.assertIn("No usage data for 30 min", poller.problem)
        self.assertFalse(poller.auth_needed)  # a network problem isn't a sign-in one
        poller._poll(bridge.USAGE_PROBLEM_GRACE_SECONDS + 60)  # recovers
        self.assertIsNone(poller.problem)


class UsageNotificationTests(unittest.TestCase):
    """tray.usage_notification(): pure transition logic, no pystray needed
    beyond importing tray (skipped without it)."""

    def setUp(self):
        try:
            import tray  # noqa: F401
        except BaseException:  # tray.py sys.exit()s without pystray/Pillow
            self.skipTest("pystray/Pillow not installed")
        self.tray = tray

    def test_fires_only_on_transitions(self):
        n = self.tray.usage_notification
        self.assertIsNone(n(None, None))
        self.assertEqual(n(None, "logged out")[1], "logged out")
        self.assertIsNone(n("No usage data for 30 min", "No usage data for 60 min"))
        self.assertIn("back", n("logged out", None)[0])


# ---------------------------------------------------------------------------
# fetch_usage(): the real HTTP seam, proven against a monkeypatched urlopen
# ---------------------------------------------------------------------------

class _FakeResponse:
    """Minimal stand-in for the context-manager http.client response object
    urllib.request.urlopen() normally returns."""

    def __init__(self, body: bytes):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class FetchUsageParsingTests(unittest.TestCase):
    """fetch_usage() is the one place that actually converts a real HTTP
    response into UsageEndpointError (or a good dict); UsagePoller's tests
    above stub past it entirely, so this is the piece that proves that
    translation itself is correct."""

    def test_valid_200_returns_parsed_dict(self):
        body = json.dumps({"five_hour": {"utilization": 5.0, "resets_at": None}}).encode("utf-8")
        with mock.patch("urllib.request.urlopen", lambda req, timeout=None: _FakeResponse(body)):
            data = bridge.fetch_usage("tok", "1.0.0")
        self.assertEqual(data["five_hour"]["utilization"], 5.0)

    def test_malformed_200_raises_usage_endpoint_error(self):
        with mock.patch("urllib.request.urlopen", lambda req, timeout=None: _FakeResponse(b"not json at all")):
            with self.assertRaises(bridge.UsageEndpointError):
                bridge.fetch_usage("tok", "1.0.0")

    def test_http_error_raises_with_status(self):
        def raiser(req, timeout=None):
            raise urllib.error.HTTPError(
                "https://api.anthropic.com/api/oauth/usage", 429, "Too Many Requests", None, None
            )

        with mock.patch("urllib.request.urlopen", raiser):
            with self.assertRaises(bridge.UsageEndpointError) as cm:
                bridge.fetch_usage("tok", "1.0.0")
        self.assertEqual(cm.exception.status, 429)

    def test_network_error_raises_usage_endpoint_error_without_status(self):
        def raiser(req, timeout=None):
            raise TimeoutError("timed out")

        with mock.patch("urllib.request.urlopen", raiser):
            with self.assertRaises(bridge.UsageEndpointError) as cm:
                bridge.fetch_usage("tok", "1.0.0")
        self.assertIsNone(cm.exception.status)


if __name__ == "__main__":
    unittest.main()
