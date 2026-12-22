"""Sign-in flow on the wire: snapshot `au`/`lg`, board `login` requests read
back over serial, and the tray's sign-in notification. The login itself is in
test_claudesk_login.py."""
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


class SnapshotAuTests(unittest.TestCase):
    def test_au_on_the_wire(self):
        self.assertIn('"au":0', bridge.Snapshot().to_line())
        self.assertIn('"au":1', bridge.Snapshot(au=1).to_line())

    def test_lg_on_the_wire(self):
        self.assertIn('"lg":""', bridge.Snapshot().to_line())
        self.assertIn('"lg":"wait"', bridge.Snapshot(lg="wait").to_line())

    def test_fullest_snapshot_still_fits_a_line(self):
        line = bridge.Snapshot(
            st="question", md="M" * 40, pj="P" * 40, tl="T" * 40, ta=999999, tps=9999, ctx=100, h5=100, wk=100,
            h5r="H" * 40, wkr="W" * 40, idle=999999, seq=10**9, wkc=2, h5c=2, ctxc=2, ag="b" * 40, agn=99, agi=11,
            pet="p" * 40, au=1, lg="open").to_line()
        self.assertLess(len(line), bridge.MAX_LINE_BYTES)
        self.assertIn("P" * 20, line)  # without the last-resort shrink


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
