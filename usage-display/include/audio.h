#pragma once

// Notification-beep audio, ES8311 codec over I2S -- real hardware only, see
// src/audio.cpp. main.cpp includes this only under
// `#if defined(ARDUINO_ARCH_ESP32)`; the desktop sim gets an inline no-op
// fallback instead (no I2S/ES8311/FreeRTOS shim -- see CLAUDE.md "Landmines
// if you extend sim/shim/").

#include <stdint.h>

enum BeepKind : uint8_t {
  BEEP_FINISH,   // a session finished its turn (st -> "waiting")
  BEEP_QUESTION, // a session is asking something (st -> "question")
};

// Enables the speaker amp GPIO and starts the dedicated audio task -- I2S
// and ES8311 bring-up happen inside that task, not here, so this call itself
// is O(1) and setup() never blocks on codec I2C register writes. Call once
// from setup(), after Wire.begin() (the codec driver rides the bus Wire
// already brought up -- see audio.cpp).
void audioInit();

// Enqueues a beep request. Never blocks: xQueueSend with a zero-tick
// timeout, safe to call every loop() iteration. A full queue (should not
// happen in practice -- beeps are edge-detected, at most one per state
// transition) just silently drops the request rather than stalling the
// render loop.
void audioRequestBeep(BeepKind kind);
