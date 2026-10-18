// Firmware update over the USB serial link -- see include/ota.h and
// PROTOCOL.md "Firmware update". Real hardware only; the sim never compiles
// this file (sim/build.sh lists its sources explicitly), same as audio.cpp.
//
// Stop-and-wait: the board acks every OTA_CHUNK_BYTES chunk and the sender
// only sends the next one after the ack. That keeps at most one chunk in
// flight, which is what makes the transfer lossless -- arduino-esp32's
// TinyUSB CDC drops bytes outright when its RX queue is full rather than
// applying backpressure to the host (USBCDC::_onRX, rx_overflow event).
// The MD5 check in Update.end() is the end-to-end integrity guarantee; the
// byte counts in the acks just let the sender fail fast on a desync.

#include "ota.h"

#include <Arduino.h>
#include <string.h>
#include <Update.h>

namespace {

constexpr uint32_t OTA_IDLE_TIMEOUT_MS = 5000; // no bytes for this long = sender gone, abort

uint8_t g_chunk[OTA_CHUNK_BYTES];

bool readExactly(uint8_t *dst, size_t n) {
  size_t got = 0;
  uint32_t lastByteMs = millis();
  while (got < n) {
    int avail = Serial.available();
    if (avail > 0) {
      size_t want = n - got;
      if ((size_t)avail < want) want = (size_t)avail;
      got += Serial.read(dst + got, want);
      lastByteMs = millis();
    } else if (millis() - lastByteMs > OTA_IDLE_TIMEOUT_MS) {
      return false;
    } else {
      delay(1); // yield -- see CLAUDE.md "Loop timing / watchdog"
    }
  }
  return true;
}

bool isHex32(const char *s) {
  if (strlen(s) != 32) return false;
  for (const char *p = s; *p; p++) {
    char c = *p;
    if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F'))) return false;
  }
  return true;
}

bool fail(const char *what) {
  Serial.printf("OTA:ERR %s: %s\n", what, Update.errorString());
  if (Update.isRunning()) Update.abort();
  return false;
}

} // namespace

bool otaReceive(uint32_t size, const char *md5, OtaProgressFn progress) {
  if (size == 0 || !isHex32(md5)) {
    Serial.println("OTA:ERR bad header: need sz > 0 and a 32-char hex md5");
    return false;
  }
  if (!Update.begin(size, U_FLASH)) return fail("begin");
  Update.setMD5(md5);
  Serial.printf("OTA:READY %lu\n", (unsigned long)OTA_CHUNK_BYTES);

  uint32_t done = 0;
  while (done < size) {
    size_t n = size - done < OTA_CHUNK_BYTES ? size - done : OTA_CHUNK_BYTES;
    if (!readExactly(g_chunk, n)) {
      Update.abort();
      Serial.printf("OTA:ERR timeout after %lu of %lu bytes\n", (unsigned long)done, (unsigned long)size);
      return false;
    }
    if (Update.write(g_chunk, n) != n) return fail("write");
    done += n;
    if (progress) progress(done, size);
    Serial.printf("OTA:ACK %lu\n", (unsigned long)done);
  }

  if (!Update.end()) return fail("verify"); // MD5 mismatch lands here; boot slot unchanged
  Serial.println("OTA:DONE");
  Serial.flush();
  delay(200); // let the last line drain over USB before the re-enumeration
  ESP.restart();
  return true; // unreachable
}
