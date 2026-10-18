#!/usr/bin/env python3
"""Unit tests for the desk-pet selection: the `pet` snapshot key, the --pet
flag, and the tray's explicit flag > persisted config > default precedence.

TestTrayPet needs pystray + Pillow and is skipped automatically without them.

Run with:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


class SnapshotPetTests(unittest.TestCase):
    def test_default_pet_is_cat(self):
        obj = json.loads(bridge.Snapshot().to_line())
        self.assertEqual(obj["pet"], "cat")
        self.assertEqual(bridge.PET_DEFAULT, "cat")

    def test_snapshot_carries_each_known_pet(self):
        for pet in bridge.PET_IDS:
            obj = json.loads(bridge.Snapshot(pet=pet).to_line())
            self.assertEqual(obj["pet"], pet)

    def test_pet_id_is_capped_at_12_chars(self):
        obj = json.loads(bridge.Snapshot(pet="x" * 40).to_line())
        self.assertLessEqual(len(obj["pet"]), 12)

    def test_empty_pet_falls_back_to_default(self):
        obj = json.loads(bridge.Snapshot(pet="").to_line())
        self.assertEqual(obj["pet"], "cat")

    def test_worst_case_line_stays_within_limit(self):
        snap = bridge.Snapshot(
            st="question", md="m" * 40, pj="p" * 40, tl="t" * 40, ta=99999, tps=99999,
            ctx=100, h5=100, wk=100, h5r="Thu 12:00pm", wkr="Thu 12:00pm",
            idle=999999, seq=2**31, wkc=2, h5c=2, ctxc=2,
            ag="bqwi" * 10, agn=40, agi=3, pet="x" * 40,
        )
        line = snap.to_line()
        self.assertLessEqual(len(line.encode("ascii")), bridge.MAX_LINE_BYTES - 1)
        self.assertEqual(json.loads(line)["pet"], "x" * 12)


class PetFlagTests(unittest.TestCase):
    def test_flag_unset_is_none(self):
        self.assertIsNone(bridge.parse_args(["--stdout"]).pet)

    def test_flag_accepts_known_ids(self):
        for pet in bridge.PET_IDS:
            self.assertEqual(bridge.parse_args(["--stdout", "--pet", pet]).pet, pet)

    def test_flag_rejects_unknown_id(self):
        with self.assertRaises(SystemExit):
            bridge.parse_args(["--stdout", "--pet", "dragon"])

    def _run_fake(self, extra):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        path = Path(out.name) / "feed.jsonl"
        args = bridge.parse_args(["--fake", "--out", str(path), "--duration", "0", *extra])
        bridge.run_loop(args, bridge.build_outputs(args))
        lines = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
        return [l for l in lines if l["t"] == "u"]

    def test_fake_stream_defaults_to_cat(self):
        snaps = self._run_fake([])
        self.assertTrue(snaps)
        self.assertTrue(all(s["pet"] == "cat" for s in snaps))

    def test_fake_stream_honours_flag(self):
        snaps = self._run_fake(["--pet", "robot"])
        self.assertTrue(all(s["pet"] == "robot" for s in snaps))


_HAVE_TRAY_DEPS = importlib.util.find_spec("pystray") is not None and importlib.util.find_spec("PIL") is not None

if _HAVE_TRAY_DEPS:
    import tray  # noqa: E402


@unittest.skipUnless(_HAVE_TRAY_DEPS, "pystray/Pillow not installed")
class TrayPetTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name)
        self.config_path = self.root / "tray_session_config.json"
        self._orig = tray.SESSION_CONFIG_PATH
        tray.SESSION_CONFIG_PATH = self.config_path
        self.addCleanup(lambda: setattr(tray, "SESSION_CONFIG_PATH", self._orig))
        self._sups = []
        self.addCleanup(lambda: [s.stop(join=True) for s in self._sups])

    def make_supervisor(self, extra=None):
        argv = ["--out", str(self.root / f"feed{len(self._sups)}.jsonl"), "--no-usage",
                "--projects-root", str(self.root / "projects")] + (extra or [])
        sup = tray.BridgeSupervisor(bridge.parse_args(argv))
        self._sups.append(sup)
        return sup

    def test_default_when_nothing_set(self):
        self.assertEqual(self.make_supervisor().pet, "cat")

    def test_persisted_pet_used_when_no_flag(self):
        tray.save_session_config({"pet": "crab"})
        self.assertEqual(self.make_supervisor().pet, "crab")

    def test_explicit_flag_overrides_persisted_pet(self):
        tray.save_session_config({"pet": "crab"})
        self.assertEqual(self.make_supervisor(["--pet", "blob"]).pet, "blob")

    def test_invalid_persisted_pet_falls_back_to_default(self):
        tray.save_session_config({"pet": "dragon"})
        self.assertEqual(self.make_supervisor().pet, "cat")

    def test_menu_click_applies_live_and_persists(self):
        sup = self.make_supervisor(["--pet", "cat"])
        sup.set_pet("robot")
        self.assertEqual(sup._get_pet(), "robot")
        self.assertEqual(tray.load_session_config()["pet"], "robot")

    def test_unknown_pet_click_is_ignored(self):
        sup = self.make_supervisor()
        sup.set_pet("dragon")
        self.assertEqual(sup.pet, "cat")

    def test_pet_preserved_alongside_session_settings(self):
        sup = self.make_supervisor()
        sup.set_pet("blob")
        sup.set_pin("proj-x")
        cfg = tray.load_session_config()
        self.assertEqual((cfg["pet"], cfg["pin_project"], cfg["session_mode"]), ("blob", "proj-x", "pinned"))


if __name__ == "__main__":
    unittest.main()
