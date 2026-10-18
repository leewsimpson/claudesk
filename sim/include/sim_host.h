// sim_host.h -- the seam between the Arduino compatibility shim and the
// desktop host application.
//
// Two sides talk through this header and nothing else:
//
//   * sim/shim/*  + sim/src/sim_runtime.cpp   implement the Arduino-facing
//     API (millis, delay, Serial, Wire, Preferences, the fake CST9217 touch
//     driver, and the stub Arduino_CO5300 panel) on top of these functions.
//
//   * sim/src/sim_main.cpp  is the host: it owns the window / the headless
//     frame dumper, drives setup()/loop(), pushes input in and pulls frames
//     out through these functions.
//
// Nothing in this file may include <Arduino.h> or any Arduino_GFX header --
// the host side must stay free of Arduino's min/max macros.
#pragma once

#include <stdint.h>

namespace sim {

// ---------------------------------------------------------------------------
// Clock
// ---------------------------------------------------------------------------
// Realtime mode (default): millis()/micros() follow wall time and delay()
// really sleeps -- what you want for interactive play.
//
// Virtual mode: the clock only moves when the sketch calls delay() or when
// the host calls advanceVirtualUs(). Frames then render as fast as the CPU
// allows and every run is bit-identical, which is what headless capture and
// scripted regression runs need.
void useVirtualClock(bool on);
bool virtualClock();
void advanceVirtualUs(uint64_t us);

// Microseconds since runtimeInit(). Backs both micros() and millis().
uint64_t nowMicros();

// Backs Arduino's delay(): sleeps in realtime mode, advances the virtual
// clock in virtual mode.
void hostDelay(uint32_t ms);

// ---------------------------------------------------------------------------
// Touch  (host writes, fake TouchDrvCST92xx reads)
// ---------------------------------------------------------------------------
// Coordinates are in panel space: 0..465 on both axes, origin top-left.
void setTouch(bool down, int16_t x, int16_t y);
bool touchDown();
int16_t touchX();
int16_t touchY();

// ---------------------------------------------------------------------------
// Panel  (shim writes, host reads)
// ---------------------------------------------------------------------------
// The stub Arduino_CO5300 calls submitFrame() from canvas->flush(). `fb` is
// RGB565, w*h pixels, row-major, and is only valid for the duration of the
// callback -- copy it if you need to keep it.
typedef void (*FrameSink)(const uint16_t *fb, int16_t w, int16_t h, void *user);
void setFrameSink(FrameSink sink, void *user);
void submitFrame(const uint16_t *fb, int16_t w, int16_t h);

// Frames presented since startup -- lets the host tell "loop() drew a frame"
// from "loop() returned without flushing".
uint64_t frameCount();

// gfx->setBrightness() lands here (0..255). Purely informational; the host
// may dim its rendering to match, or ignore it.
void setBrightness(uint8_t v);
uint8_t brightness();

// ---------------------------------------------------------------------------
// Serial (TX: sketch writes, host reads)
// ---------------------------------------------------------------------------
// Everything the sketch writes to Serial is delivered here one line at a
// time, newline stripped. Defaults to printing "[serial] <line>" on stdout.
typedef void (*SerialSink)(const char *line, void *user);
void setSerialSink(SerialSink sink, void *user);

// ---------------------------------------------------------------------------
// Serial RX (host writes, shim's HardwareSerialSim reads)
// ---------------------------------------------------------------------------
// A byte queue standing in for the USB CDC RX FIFO. The host (sim_main.cpp)
// feeds bytes in from --serial-in/--serial-tail; HardwareSerialSim::available/
// read/peek() in the shim drain it, mirroring the real Serial.available()/
// read()/peek() surface. Capped at 8KB -- pushSerialRx() drops the oldest
// bytes on overflow rather than growing unbounded.
void pushSerialRx(const char *bytes, size_t n);
int serialRxAvailable();
int serialRxRead();
int serialRxPeek();

// ---------------------------------------------------------------------------
// NVS  (backs Preferences)
// ---------------------------------------------------------------------------
// Key/value store persisted as a small text file so high scores survive a
// restart, the way NVS does on the real board. Must be called before
// setup(). Pass nullptr for an in-memory-only store.
void setNvsPath(const char *path);

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------
// Call once before setup(): zeroes the clock, clears touch, opens the NVS
// file. Call shutdown() after the last loop() to flush NVS to disk.
void runtimeInit();
void runtimeShutdown();

// Deterministic PRNG seed for random()/esp_random(). Set before setup() so
// headless runs replay identically. Default 1.
void setRandomSeed(uint32_t seed);

} // namespace sim

// ---------------------------------------------------------------------------
// The sketch itself -- firmware/src/main.cpp, compiled unmodified.
// ---------------------------------------------------------------------------
void setup();
void loop();
