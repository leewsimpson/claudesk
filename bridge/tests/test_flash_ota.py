"""Tests for tools/flash_ota.py's sender side against a fake board that
plays the usage-display/src/ota.cpp script (PROTOCOL.md "Firmware update")."""

import hashlib
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import flash_ota  # noqa: E402


class FakeBoard:
    """Minimal pyserial stand-in. Parses the header line, then counts image
    bytes and queues ACKs the way ota.cpp does. Knobs simulate failures."""

    def __init__(self, chunk=2048, ready=True, bad_md5=False, lie_ack=False, noise=True):
        self.chunk = chunk
        self.ready = ready
        self.bad_md5 = bad_md5
        self.lie_ack = lie_ack
        self.out = []  # lines queued for readline()
        self.header = None
        self.received = bytearray()
        self.size = 0
        self.pending = bytearray()
        if noise:
            self.out.append(b"fps:16  rings:1 face:2 flush:55000 (us/frame)\n")

    def reset_input_buffer(self):
        self.out = []

    def readline(self):
        return self.out.pop(0) if self.out else b""

    def write(self, data):
        if self.header is None:
            self.pending += data
            for line in bytes(self.pending).split(b"\n"):
                if line.startswith(b"{"):
                    self.header = json.loads(line)
                    self.size = self.header["sz"]
                    if self.ready:
                        self.out.append(b"fps:16 noise between header and ready\n")
                        self.out.append(f"OTA:READY {self.chunk}\n".encode())
            self.pending = bytearray()
            return
        self.received += data
        acked = len(self.received) + (1 if self.lie_ack else 0)
        self.out.append(f"OTA:ACK {acked}\n".encode())
        if len(self.received) == self.size:
            ok = hashlib.md5(self.received).hexdigest() == self.header["md5"] and not self.bad_md5
            self.out.append(b"OTA:DONE\n" if ok else b"OTA:ERR verify: MD5 Check Failed\n")


IMAGE = bytes([flash_ota.ESP_IMAGE_MAGIC]) + bytes(range(256)) * 20  # 5121 bytes: 2 full chunks + a tail


class SendImageTests(unittest.TestCase):
    def setUp(self):
        # Keep failure-path tests fast.
        self._saved = (flash_ota.READY_TIMEOUT, flash_ota.ACK_TIMEOUT, flash_ota.DONE_TIMEOUT)
        flash_ota.READY_TIMEOUT = flash_ota.ACK_TIMEOUT = flash_ota.DONE_TIMEOUT = 0.05

    def tearDown(self):
        flash_ota.READY_TIMEOUT, flash_ota.ACK_TIMEOUT, flash_ota.DONE_TIMEOUT = self._saved

    def test_happy_path_sends_whole_image_in_board_sized_chunks(self):
        board = FakeBoard(chunk=2048)
        seen = []
        flash_ota.send_image(board, IMAGE, lambda d, t: seen.append(d))
        self.assertEqual(bytes(board.received), IMAGE)
        self.assertEqual(board.header, {"t": "ota", "sz": len(IMAGE), "md5": hashlib.md5(IMAGE).hexdigest()})
        self.assertEqual(seen, [2048, 4096, len(IMAGE)])

    def test_header_line_fits_the_firmware_parser(self):
        board = FakeBoard()
        flash_ota.send_image(board, IMAGE)
        line = json.dumps(board.header, separators=(",", ":"))
        self.assertLess(len(line), 512)
        self.assertTrue(all(len(k) < 8 for k in board.header))  # applyLine's key[8]

    def test_old_firmware_that_ignores_the_header_explains_the_first_flash(self):
        with self.assertRaisesRegex(flash_ota.OtaError, "first flash"):
            flash_ota.send_image(FakeBoard(ready=False), IMAGE)

    def test_board_error_is_surfaced(self):
        with self.assertRaisesRegex(flash_ota.OtaError, "MD5 Check Failed"):
            flash_ota.send_image(FakeBoard(bad_md5=True), IMAGE)

    def test_ack_count_mismatch_aborts(self):
        with self.assertRaisesRegex(flash_ota.OtaError, "desynced"):
            flash_ota.send_image(FakeBoard(lie_ack=True), IMAGE)


class MainTests(unittest.TestCase):
    def test_rejects_non_image_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            elf = Path(d) / "firmware.elf"
            elf.write_bytes(b"\x7fELF....")
            self.assertEqual(flash_ota.main([str(elf), "--port", "COM_NOPE"]), 2)


if __name__ == "__main__":
    unittest.main()
