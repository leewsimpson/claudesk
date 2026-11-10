#!/usr/bin/env python3
"""model_badge(): the `md` chip text. Point releases must keep their minor
version -- every 5.x model once badged as plain "Opus 5"/"Sonnet 5"."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import claude_usage_bridge as bridge  # noqa: E402


class ModelBadgeTests(unittest.TestCase):
    def test_badges(self):
        cases = {
            "claude-opus-5-5": "Opus 5.5",
            "claude-opus-5": "Opus 5",
            "claude-sonnet-5-5": "Sonnet 5.5",
            "claude-fable-5-1": "Fable 5.1",
            "claude-haiku-4-5-20251001": "Haiku 4.5",
            "claude-opus-4-1": "Opus 4.1",
            "us.anthropic.claude-sonnet-5[1m]": "Sonnet 5",
            "claude-3-5-sonnet-20241022": "Sonnet 3.5",
            "": "",
        }
        for model_id, want in cases.items():
            with self.subTest(model_id=model_id):
                self.assertEqual(bridge.model_badge(model_id), want)

    def test_badge_fits_the_wire_field(self):
        self.assertLessEqual(len(bridge.model_badge("claude-sonnet-5-5")), bridge.FIELD_MAX["md"])


if __name__ == "__main__":
    unittest.main()
