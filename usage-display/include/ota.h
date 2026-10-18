#pragma once

// Firmware update over the USB serial link (no WiFi, no BOOT button) --
// real hardware only, see src/ota.cpp. main.cpp includes this only under
// `#if defined(ARDUINO_ARCH_ESP32)`; the desktop sim gets an inline stub
// that refuses the update instead (no Update/flash shim -- same reasoning
// as audio.h). Wire format: PROTOCOL.md "Firmware update (`t":"ota"`)";
// sender: bridge/tools/flash_ota.py.

#include <stdint.h>

// Chunk size the board asks the sender for. Must stay well under the CDC RX
// queue (OTA_RX_BUFFER): Serial here is TinyUSB CDC (USBCDC -- no
// ARDUINO_USB_MODE in the build, so not the HW USB-Serial/JTAG), whose RX
// callback drops bytes once that queue is full, so a whole chunk has to fit
// in it while loop() is busy elsewhere.
constexpr uint32_t OTA_CHUNK_BYTES = 2048;
// Passed to Serial.setRxBufferSize() before Serial.begin(); the default is
// only 256 bytes.
constexpr uint32_t OTA_RX_BUFFER = 4096;

// Called after each chunk is written to flash, before it is acked -- the
// sender is waiting on the ack, so drawing here can't overrun the RX queue.
typedef void (*OtaProgressFn)(uint32_t done, uint32_t total);

// Receives a `size`-byte app image into the inactive OTA slot, verifies it
// against `md5` (32 hex chars) and reboots into it. Blocks the caller for
// the whole transfer. Returns false (after reporting `OTA:ERR ...` on Serial)
// on any failure -- bad header, timeout, flash error, MD5 mismatch -- and in
// every one of those cases the running firmware stays the boot image. Never
// returns on success.
bool otaReceive(uint32_t size, const char *md5, OtaProgressFn progress);
