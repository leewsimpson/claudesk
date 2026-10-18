// Arduino.h -- desktop stand-in for the Arduino core API, just enough of it
// for firmware/src/main.cpp and the real Arduino_GFX sources to compile and
// run natively on Windows against the sim runtime (sim/src/sim_runtime.cpp).
#pragma once

// Standard headers FIRST -- min/max/constrain below are function-like
// macros, and defining them before pulling in the C++ standard library
// headers risks mangling any std::min/std::max/... those headers use
// internally. See CLAUDE.md-equivalent design rule from the task brief.
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cmath>
#include <cstdarg>
#include <string>

#include "pgmspace.h"
#include "sim_host.h"

// ---------------------------------------------------------------------------
// Math / misc macros
// ---------------------------------------------------------------------------

#ifndef PI
#define PI 3.1415926535897932384626433832795f
#endif
#ifndef DEG_TO_RAD
#define DEG_TO_RAD 0.017453292519943295769236907684886f
#endif
#ifndef RAD_TO_DEG
#define RAD_TO_DEG 57.295779513082320876798154814105f
#endif

#undef min
#undef max
#undef constrain
#undef abs
#undef round

#define min(a, b) ((a) < (b) ? (a) : (b))
#define max(a, b) ((a) > (b) ? (a) : (b))
#define constrain(amt, low, high) ((amt) < (low) ? (low) : ((amt) > (high) ? (high) : (amt)))
#define abs(x) ((x) > 0 ? (x) : -(x))
#define round(x) ((x) >= 0 ? (long)((x) + 0.5) : (long)((x) - 0.5))

// ---------------------------------------------------------------------------
// String / __FlashStringHelper
// ---------------------------------------------------------------------------
// The real GFX library has getTextBounds() overloads for both of these.
// main.cpp never uses either, but Arduino_GFX.cpp must still compile.

class __FlashStringHelper; // never defined -- only ever used as a pointer

class String {
public:
  String() {}
  String(const char *s) : _s(s ? s : "") {}
  String(const String &o) : _s(o._s) {}
  size_t length() const { return _s.size(); }
  const char *c_str() const { return _s.c_str(); }

private:
  std::string _s;
};

// ---------------------------------------------------------------------------
// Time / delay
// ---------------------------------------------------------------------------

inline unsigned long millis() { return (unsigned long)(sim::nowMicros() / 1000ULL); }
inline unsigned long micros() { return (unsigned long)sim::nowMicros(); }
inline void delay(unsigned long ms) { sim::hostDelay((uint32_t)ms); }
inline void delayMicroseconds(unsigned int us) { sim::hostDelay(us / 1000 ? us / 1000 : (us ? 1 : 0)); }

// ---------------------------------------------------------------------------
// Random
// ---------------------------------------------------------------------------
// Backed by the sim runtime's own deterministic PRNG (sim_runtime.cpp) --
// NOT libc rand(), so headless/virtual-clock replays stay reproducible.
// randomSeed()/random()/esp_random() are the Arduino-facing surface; the
// PRNG they share is seeded via sim::setRandomSeed() before setup().

long random(long howsmall, long howbig);
long random(long howbig);
void randomSeed(unsigned long seed);
uint32_t esp_random();

// ---------------------------------------------------------------------------
// Serial
// ---------------------------------------------------------------------------

#include "Print.h"

class HardwareSerialSim : public Print {
public:
  void begin(unsigned long baud) { (void)baud; }
  void end() {}
  size_t write(uint8_t c) override;
  using Print::write;

  // RX surface, matching ESP32 HardwareSerial's signatures -- backed by the
  // host-fed queue behind sim_host.h (see sim::pushSerialRx()).
  int available() { return sim::serialRxAvailable(); }
  int read() { return sim::serialRxRead(); }
  int peek() { return sim::serialRxPeek(); }
  void flush() {}

  int printf(const char *fmt, ...) {
    char buf[512];
    va_list args;
    va_start(args, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, args);
    va_end(args);
    if (n > 0) {
      size_t len = (size_t)n < sizeof(buf) ? (size_t)n : sizeof(buf) - 1;
      write((const uint8_t *)buf, len);
    }
    return n;
  }
};

extern HardwareSerialSim Serial;
