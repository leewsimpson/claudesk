"""Sign-in flow: UsagePoller.auth_needed -> snapshot `au`, board `login`
requests, LoginLauncher's cooldown, and the tray's sign-in notification."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import claude_usage_bridge as bridge  # noqa: E402


class ParseBoardRequestTests(unittest.TestCase):
    def test_login_line(self):
        self.assertEqual(bridge.parse_board_request('{"t":"login"}'), "login")

    def test_ignores_debug_output_and_junk(self):
        for line in ("fps:60  rings:1 face:2 flush:3 (us/frame)", "Setup complete",
                     "{not json", '{"t":"u"}', "[1,2]", "", "OTA:ERR not supported in the sim"):
            self.assertIsNone(bridge.parse_board_request(line), line)


class LoginLauncherTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.launcher = bridge.LoginLauncher(
            popen=lambda cmd, **kw: self.calls.append(cmd), which=lambda name: "/x/claude")

    def test_runs_claude_auth_login(self):
        self.assertTrue(self.launcher.launch("test"))
        self.assertEqual(self.calls, [["/x/claude", "auth", "login", "--claudeai"]])

    def test_cooldown_swallows_repeats(self):
        self.assertTrue(self.launcher.launch())
        self.assertFalse(self.launcher.launch())
        self.assertEqual(len(self.calls), 1)

    def test_cooldown_expires(self):
        self.launcher.cooldown = 0.0
        self.launcher.launch()
        self.launcher.launch()
        self.assertEqual(len(self.calls), 2)

    def test_missing_cli_does_not_raise(self):
        launcher = bridge.LoginLauncher(popen=lambda *a, **k: self.fail("ran"), which=lambda n: None)
        self.assertFalse(launcher.launch())


class SnapshotAuTests(unittest.TestCase):
    def test_au_on_the_wire(self):
        self.assertIn('"au":0', bridge.Snapshot().to_line())
        self.assertIn('"au":1', bridge.Snapshot(au=1).to_line())


class FakeSerial:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    @property
    def in_waiting(self):
        return len(self.chunks[0]) if self.chunks else 0

    def read(self, n):
        return self.chunks.pop(0)


class SerialReadLinesTests(unittest.TestCase):
    def _out(self, chunks):
        out = bridge.SerialOutput.__new__(bridge.SerialOutput)
        out.ser = FakeSerial(chunks)
        return out

    def test_splits_across_chunks(self):
        out = self._out([b'fps:60\n{"t":"lo', b'gin"}\r\npart'])
        self.assertEqual(out.read_lines(), ["fps:60"])
        self.assertEqual(out.read_lines(), ['{"t":"login"}'])
        self.assertEqual(out.read_lines(), [])

    def test_disconnected_port(self):
        out = self._out([])
        out.ser = None
        self.assertEqual(out.read_lines(), [])


class AuthNotificationTests(unittest.TestCase):
    def setUp(self):
        try:
            import tray  # noqa: F401
        except BaseException:  # tray.py sys.exit()s without pystray/Pillow
            self.skipTest("pystray/Pillow not installed")
        self.n = tray.usage_notification

    def test_sign_in_prompt(self):
        self.assertIn("sign-in", self.n(None, "logged out", True)[0])

    def test_network_problem_turning_into_auth_notifies_once(self):
        self.assertIn("sign-in", self.n("No usage data", "rejected", True, False)[0])
        self.assertIsNone(self.n("rejected", "rejected", True, True))


if __name__ == "__main__":
    unittest.main()
