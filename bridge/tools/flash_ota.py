#!/usr/bin/env python3
"""flash_ota.py -- flash new firmware to the board over its USB serial link,
no BOOT button needed.

Speaks the board side in usage-display/src/ota.cpp (wire format:
usage-display/PROTOCOL.md "Firmware update"): send one `{"t":"ota",...}`
header line, wait for `OTA:READY <chunk>`, then stream the image one chunk
at a time, waiting for `OTA:ACK <bytes>` after each. The board MD5-checks the
whole image before switching boot slots, so an interrupted or corrupted
transfer leaves the old firmware running.

The board's port is exclusive on Windows: quit the tray / bridge first.

Usage:
  python bridge/tools/flash_ota.py usage-display/.pio/build/ota/firmware.bin
  python bridge/tools/flash_ota.py firmware.bin --port COM5

Normally run for you by `pio run -e ota -t upload` (usage-display/platformio.ini).
Needs pyserial only -- PlatformIO's own Python already has it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

# Same identity claude_usage_bridge.BOARD_HWID matches on. Duplicated rather
# than imported so this runs under PlatformIO's Python, which has pyserial
# but not the bridge's own path.
BOARD_HWID = "VID:PID=303A:1001"

ESP_IMAGE_MAGIC = 0xE9  # first byte of every ESP32 app image (esp_image_header_t)
READY_TIMEOUT = 10.0    # header -> OTA:READY
ACK_TIMEOUT = 10.0      # chunk sent -> OTA:ACK (covers a flash sector erase)
DONE_TIMEOUT = 15.0     # last ACK -> OTA:DONE (MD5 verify + boot-slot switch)


class OtaError(Exception):
    pass


def find_board_port() -> str | None:
    from serial.tools import list_ports  # noqa: PLC0415
    for p in list_ports.comports():
        if BOARD_HWID.lower() in (p.hwid or "").lower():
            return p.device
    return None


def open_port(serial_mod, name: str):
    """DTR on, RTS off. The firmware's Serial is TinyUSB CDC, which discards
    everything the board writes while the host holds DTR low, so with DTR
    off the board's OTA: replies would never arrive. DTR-high/RTS-low on its
    own isn't one of the line-state sequences that USBCDC treats as
    "reboot to bootloader" (arduino-esp32 USBCDC.cpp), so opening this way
    doesn't reset the board."""
    ser = serial_mod.Serial()
    ser.port = name
    ser.baudrate = 115200
    ser.timeout = 0.2
    ser.write_timeout = ACK_TIMEOUT
    ser.dtr = True
    ser.rts = False
    ser.open()
    return ser


def read_ota_line(ser, timeout: float) -> str:
    """Next `OTA:` line from the board. Anything else on the port (boot logs,
    the once-a-second fps line) is skipped."""
    deadline = time.monotonic() + timeout
    buf = b""
    while time.monotonic() < deadline:
        chunk = ser.readline()
        if not chunk:
            continue
        buf += chunk
        if not buf.endswith(b"\n"):
            continue
        line = buf.decode("ascii", "replace").strip()
        buf = b""
        if line.startswith("OTA:"):
            return line
    raise OtaError(f"no reply from the board within {timeout:.0f}s")


def expect(ser, prefix: str, timeout: float) -> str:
    line = read_ota_line(ser, timeout)
    if line.startswith("OTA:ERR"):
        raise OtaError(f"board reported: {line[len('OTA:ERR'):].strip()}")
    if not line.startswith(prefix):
        raise OtaError(f"expected {prefix!r}, got {line!r}")
    return line[len(prefix):].strip()


def send_image(ser, image: bytes, progress=None) -> None:
    """Drives one complete transfer over an open port (or anything with
    write/readline/reset_input_buffer). Raises OtaError on any failure."""
    md5 = hashlib.md5(image).hexdigest()
    ser.reset_input_buffer()
    # Leading '\n' resyncs the board's line parser in case something left a
    # partial line in its buffer.
    header = json.dumps({"t": "ota", "sz": len(image), "md5": md5}, separators=(",", ":"))
    ser.write(("\n" + header + "\n").encode("ascii"))

    try:
        chunk = int(expect(ser, "OTA:READY", READY_TIMEOUT))
    except OtaError as e:
        if "no reply" in str(e):
            raise OtaError(
                f"{e} -- is it running firmware with serial OTA support? "
                "The first flash that adds it has to go over esptool "
                "(`pio run -t upload`, BOOT button if it won't connect)"
            ) from None
        raise
    if chunk <= 0:
        raise OtaError(f"board asked for a bad chunk size: {chunk}")

    done = 0
    while done < len(image):
        piece = image[done:done + chunk]
        ser.write(piece)
        done += len(piece)
        acked = int(expect(ser, "OTA:ACK", ACK_TIMEOUT))
        if acked != done:
            raise OtaError(f"board acked {acked} bytes, expected {done} -- transfer desynced")
        if progress:
            progress(done, len(image))

    expect(ser, "OTA:DONE", DONE_TIMEOUT)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Flash firmware to the usage display over USB serial (no BOOT button).")
    p.add_argument("firmware", type=Path, help="app image to flash (PlatformIO's firmware.bin, not the .elf)")
    p.add_argument("--port", help=f"serial port (default: auto-detect the board by {BOARD_HWID})")
    args = p.parse_args(argv)

    try:
        import serial  # noqa: PLC0415
    except ImportError:
        print("flash_ota.py needs pyserial: pip install pyserial", file=sys.stderr)
        return 2

    image = args.firmware.read_bytes()
    if not image or image[0] != ESP_IMAGE_MAGIC:
        print(f"{args.firmware} doesn't look like an ESP32 app image (want firmware.bin, not the .elf)", file=sys.stderr)
        return 2

    port = args.port or find_board_port()
    if not port:
        print(f"board not found (no serial port with {BOARD_HWID}) -- plugged in? Or pass --port", file=sys.stderr)
        return 1

    try:
        ser = open_port(serial, port)
    except serial.SerialException as e:
        text = str(e)
        if "PermissionError" in text or "Access is denied" in text:
            print(f"{port} is busy -- quit the tray / bridge (or serial monitor) that has it open, then retry", file=sys.stderr)
        else:
            print(f"can't open {port}: {e}", file=sys.stderr)
        return 1

    print(f"flashing {args.firmware} ({len(image)} bytes) to {port}", file=sys.stderr)
    start = time.monotonic()

    def progress(done, total):
        print(f"\r  {done * 100 // total:3d}%  {done}/{total} bytes", end="", file=sys.stderr, flush=True)

    try:
        send_image(ser, image, progress)
    except (OtaError, serial.SerialException) as e:
        print(f"\nOTA failed: {e}\nthe board is still running its previous firmware", file=sys.stderr)
        return 1
    finally:
        ser.close()

    print(f"\ndone in {time.monotonic() - start:.1f}s -- board is rebooting into the new firmware", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
