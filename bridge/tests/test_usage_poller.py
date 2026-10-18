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
import sys
import tempfile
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
