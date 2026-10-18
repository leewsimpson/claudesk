#!/usr/bin/env python3
"""Unit tests for the --session-mode/--rotate-interval/--pin precedence
chain: explicit CLI flag > persisted tray config > documented default.

Split into two parts:
  - TestResolveSessionSettings / TestPinnedValidation: claude_usage_bridge.py
    alone (stdlib only, no pystray/Pillow needed).
  - TestTrayPrecedence: tray.py's BridgeSupervisor, which needs pystray +
    Pillow to even import -- skipped automatically if they're not installed
    (claude_usage_bridge.py must stay usable without them; this file
    shouldn't break `unittest discover` in an environment that lacks them).

Run with:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


# ---------------------------------------------------------------------------
# claude_usage_bridge.py's half: raw parsing + the resolution function
# ---------------------------------------------------------------------------

class ResolveSessionSettingsTests(unittest.TestCase):
    """resolve_session_settings() is what turns a `None` (flag not passed)
    into the documented default -- this is the piece run_loop() relies on
    for the plain-CLI path, and it's small enough to look obviously correct
    without actually being exercised."""

    def test_neither_flag_passed_resolves_to_documented_defaults(self):
        args = bridge.parse_args(["--stdout"])
        self.assertIsNone(args.session_mode)  # raw parse: nothing baked in
        self.assertIsNone(args.rotate_interval)
        mode, rotate = bridge.resolve_session_settings(args)
        self.assertEqual(mode, bridge.SESSION_MODE_DEFAULT)
        self.assertEqual(rotate, bridge.ROTATE_INTERVAL_DEFAULT)

    def test_explicit_session_mode_is_preserved_through_resolution(self):
        args = bridge.parse_args(["--stdout", "--session-mode", "rotate"])
        self.assertEqual(args.session_mode, "rotate")  # raw value, not None
        mode, _ = bridge.resolve_session_settings(args)
        self.assertEqual(mode, "rotate")

    def test_explicit_rotate_interval_is_preserved_through_resolution(self):
        args = bridge.parse_args(["--stdout", "--rotate-interval", "9"])
        self.assertEqual(args.rotate_interval, 9.0)
        _, rotate = bridge.resolve_session_settings(args)
        self.assertEqual(rotate, 9.0)

    def test_pin_has_no_baked_in_default_either(self):
        args = bridge.parse_args(["--stdout"])
        self.assertIsNone(args.pin)


class PinnedValidationTests(unittest.TestCase):
    """The --session-mode pinned / --pin cross-check must keep working
    against the raw CLI args -- it validates what the user actually typed,
    not a resolved-with-tray-config value (a JSON config file isn't
    something argparse should be reaching into)."""

    def test_pinned_without_pin_still_errors(self):
        with self.assertRaises(SystemExit):
            bridge.parse_args(["--stdout", "--session-mode", "pinned"])

    def test_pinned_with_pin_is_accepted(self):
        args = bridge.parse_args(["--stdout", "--session-mode", "pinned", "--pin", "waveshare"])
        self.assertEqual(args.session_mode, "pinned")
        self.assertEqual(args.pin, "waveshare")

    def test_no_session_mode_flag_at_all_never_triggers_the_pinned_check(self):
        # Regression guard: this must NOT raise, even though a persisted
        # tray config could later resolve session_mode to "pinned" -- that
        # resolution happens in tray.py, after parse_args, and must not be
        # second-guessed by argparse validation against the raw (None) value.
        args = bridge.parse_args(["--stdout"])
        self.assertIsNone(args.session_mode)


# ---------------------------------------------------------------------------
# tray.py's half: BridgeSupervisor's startup precedence
# ---------------------------------------------------------------------------

_HAVE_TRAY_DEPS = importlib.util.find_spec("pystray") is not None and importlib.util.find_spec("PIL") is not None

if _HAVE_TRAY_DEPS:
    import tray  # noqa: E402


def _write_synthetic_session(path: Path, cwd: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    entry = {
        "type": "assistant", "timestamp": now, "cwd": cwd,
        "message": {
            "model": "claude-opus-5", "id": "m1", "stop_reason": "end_turn",
            "usage": {"input_tokens": 5, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
            "content": [{"type": "text", "text": "ok"}],
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(entry) + "\n", encoding="utf-8")


@unittest.skipUnless(_HAVE_TRAY_DEPS, "pystray/Pillow not installed")
class TrayPrecedenceTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.projects = self.root / "projects"
        _write_synthetic_session(self.projects / "proj-one" / "s1.jsonl", "C:/proj-one")
        _write_synthetic_session(self.projects / "proj-two" / "s2.jsonl", "C:/proj-two")

        self.config_path = self.root / "tray_session_config.json"
        self._orig_config_path = tray.SESSION_CONFIG_PATH
        tray.SESSION_CONFIG_PATH = self.config_path
        self.addCleanup(self._restore_config_path)

        self._sups_to_stop = []
        self.addCleanup(self._stop_all)

    def _restore_config_path(self):
        tray.SESSION_CONFIG_PATH = self._orig_config_path

    def _stop_all(self):
        for sup in self._sups_to_stop:
            sup.stop(join=True)

    def make_args(self, extra=None):
        argv = ["--out", str(self.root / f"feed{len(self._sups_to_stop)}.jsonl"), "--no-usage", "--projects-root", str(self.projects)]
        argv += extra or []
        return bridge.parse_args(argv)

    def make_supervisor(self, extra=None) -> "tray.BridgeSupervisor":
        sup = tray.BridgeSupervisor(self.make_args(extra))
        self._sups_to_stop.append(sup)
        return sup

    # -- the three-way precedence chain --------------------------------

    def test_persisted_config_used_when_no_flag_passed(self):
        tray.save_session_config({"session_mode": "pinned", "pin_project": "proj-two"})
        sup = self.make_supervisor()
        self.assertEqual(sup.session_mode, "pinned")
        self.assertEqual(sup.pin_project, "proj-two")

    def test_explicit_flag_overrides_persisted_config(self):
        tray.save_session_config({"session_mode": "pinned", "pin_project": "proj-two"})
        sup = self.make_supervisor(["--session-mode", "rotate"])
        self.assertEqual(sup.session_mode, "rotate", "an explicit flag must beat a persisted value")
        # --pin wasn't passed this run, so *that* field still falls back to
        # the persisted value -- the two resolve independently.
        self.assertEqual(sup.pin_project, "proj-two")

    def test_default_used_when_no_flag_and_no_persisted_config(self):
        self.assertFalse(self.config_path.exists())
        sup = self.make_supervisor()
        self.assertEqual(sup.session_mode, bridge.SESSION_MODE_DEFAULT)
        self.assertIsNone(sup.pin_project)

    def test_persisted_config_naming_removed_recent_mode_falls_back_to_default(self):
        # A config file written by an older tray.py, before 'recent' mode
        # was removed. BridgeSupervisor must not just trust the persisted
        # string -- it re-validates against the CURRENT VALID_SESSION_MODES
        # and falls back rather than handing an invalid mode to the tracker.
        tray.save_session_config({"session_mode": "recent", "pin_project": None})
        sup = self.make_supervisor()
        self.assertEqual(sup.session_mode, bridge.SESSION_MODE_DEFAULT)

    def test_explicit_pin_overrides_persisted_pin_independently_of_mode(self):
        tray.save_session_config({"session_mode": "priority", "pin_project": "proj-one"})
        sup = self.make_supervisor(["--pin", "proj-two"])
        self.assertEqual(sup.pin_project, "proj-two")

    # -- a menu click always wins immediately and persists ------------------

    def test_menu_click_wins_immediately_even_over_an_explicit_startup_flag(self):
        sup = self.make_supervisor(["--session-mode", "priority"])
        self.assertEqual(sup.session_mode, "priority")
        sup.set_session_mode("rotate")  # simulates clicking the tray menu
        self.assertEqual(sup.session_mode, "rotate", "a menu click must win immediately regardless of startup precedence")
        persisted = tray.load_session_config()
        self.assertEqual(persisted["session_mode"], "rotate", "a menu click must persist even in a run that started from an explicit flag")

    def test_menu_pin_click_persists_and_switches_to_pinned_mode(self):
        sup = self.make_supervisor(["--session-mode", "rotate"])
        sup.set_pin("proj-one")
        self.assertEqual(sup.pin_project, "proj-one")
        self.assertEqual(sup.session_mode, "pinned")
        persisted = tray.load_session_config()
        self.assertEqual(persisted, {"session_mode": "pinned", "pin_project": "proj-one", "pet": "cat"})


if __name__ == "__main__":
    unittest.main()
