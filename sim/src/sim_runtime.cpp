// sim_runtime.cpp -- implements everything declared in sim_host.h, plus the
// backing state for Serial, Wire, Preferences, TouchDrvCST92xx, and Arduino's
// random()/randomSeed()/esp_random().
//
// IMPORTANT: this TU includes Arduino.h, which #defines min/max/constrain as
// function-like macros (see Arduino.h's own design-rule comment). Any
// standard-library header whose *text* contains an unqualified `min(`/`max(`
// call (std::min/std::max show up inside <map>, <algorithm>, <fstream>, etc.
// in libstdc++) must therefore be #included BEFORE Arduino.h in this file --
// the macro corrupts the token stream at preprocessing time regardless of
// `std::` qualification, so ordering is the only fix. Hence the split below:
// all plain STL headers first, Arduino.h (and the shim headers that need its
// class declarations) after. Do not use std::min/std::max anywhere in this
// file as a result -- write the comparison out by hand instead.
// windows.h must come first and with NOMINMAX -- it defines its own min/max
// macros that would collide with Arduino.h's.
#define NOMINMAX
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <mmsystem.h>  // timeBeginPeriod/timeEndPeriod (WIN32_LEAN_AND_MEAN omits it)

#include <chrono>
#include <cstdio>
#include <cstdint>
#include <deque>
#include <fstream>
#include <map>
#include <string>
#include <thread>

#include "Arduino.h"
#include "Wire.h"
#include "Preferences.h"
#include "TouchDrvCSTXXX.hpp"

// ---------------------------------------------------------------------------
// Clock
// ---------------------------------------------------------------------------

namespace {
using SteadyClock = std::chrono::steady_clock;

SteadyClock::time_point g_epoch;
bool g_virtualClock = false;
uint64_t g_virtualUs = 0;
} // namespace

namespace sim {

void useVirtualClock(bool on) { g_virtualClock = on; }
bool virtualClock() { return g_virtualClock; }
void advanceVirtualUs(uint64_t us) { g_virtualUs += us; }

uint64_t nowMicros() {
  if (g_virtualClock) return g_virtualUs;
  auto elapsed = SteadyClock::now() - g_epoch;
  return (uint64_t)std::chrono::duration_cast<std::chrono::microseconds>(elapsed).count();
}

void hostDelay(uint32_t ms) {
  if (g_virtualClock) {
    advanceVirtualUs((uint64_t)ms * 1000ULL);
    return;
  }
  if (ms == 0) return;
  // Plain Sleep()/sleep_for() rounds up to the system timer granularity,
  // which defaults to ~15.6ms on Windows -- so the sketch's delay(16) at the
  // end of loop() was really sleeping ~30ms and pinning the sim at ~35fps
  // instead of the 60fps it asks for. runtimeInit() raises the timer
  // resolution to 1ms (timeBeginPeriod); here we sleep for the bulk and spin
  // out the last ~2ms so pacing lands within about a millisecond.
  const uint64_t target = nowMicros() + (uint64_t)ms * 1000ULL;
  for (;;) {
    const uint64_t now = nowMicros();
    if (now >= target) break;
    const uint64_t remain = target - now;
    if (remain > 2000) {
      ::Sleep((DWORD)((remain - 2000) / 1000));
    } else {
      std::this_thread::yield();
    }
  }
}

} // namespace sim

// ---------------------------------------------------------------------------
// Touch
// ---------------------------------------------------------------------------

namespace {
bool g_touchDown = false;
int16_t g_touchX = 0;
int16_t g_touchY = 0;
} // namespace

namespace sim {

void setTouch(bool down, int16_t x, int16_t y) {
  g_touchDown = down;
  g_touchX = x;
  g_touchY = y;
}
bool touchDown() { return g_touchDown; }
int16_t touchX() { return g_touchX; }
int16_t touchY() { return g_touchY; }

} // namespace sim

uint8_t TouchDrvCST92xx::getPoint(int16_t *x, int16_t *y, uint8_t count) {
  (void)count;
  if (!sim::touchDown()) return 0;
  if (x) *x = sim::touchX();
  if (y) *y = sim::touchY();
  return 1;
}

// ---------------------------------------------------------------------------
// Panel (frame sink + brightness)
// ---------------------------------------------------------------------------

namespace {
sim::FrameSink g_frameSink = nullptr;
void *g_frameSinkUser = nullptr;
uint64_t g_frameCount = 0;
uint8_t g_brightness = 255;
} // namespace

namespace sim {

void setFrameSink(FrameSink sink, void *user) {
  g_frameSink = sink;
  g_frameSinkUser = user;
}

void submitFrame(const uint16_t *fb, int16_t w, int16_t h) {
  g_frameCount++;
  if (g_frameSink) g_frameSink(fb, w, h, g_frameSinkUser);
}

uint64_t frameCount() { return g_frameCount; }

void setBrightness(uint8_t v) { g_brightness = v; }
uint8_t brightness() { return g_brightness; }

} // namespace sim

// ---------------------------------------------------------------------------
// Serial
// ---------------------------------------------------------------------------

namespace {
sim::SerialSink g_serialSink = nullptr;
void *g_serialSinkUser = nullptr;
std::string g_serialLineBuf;

void deliverSerialLine(const std::string &line) {
  if (g_serialSink) {
    g_serialSink(line.c_str(), g_serialSinkUser);
  } else {
    std::printf("[serial] %s\n", line.c_str());
  }
}
} // namespace

namespace sim {

void setSerialSink(SerialSink sink, void *user) {
  g_serialSink = sink;
  g_serialSinkUser = user;
}

} // namespace sim

HardwareSerialSim Serial;

size_t HardwareSerialSim::write(uint8_t c) {
  if (c == '\n') {
    if (!g_serialLineBuf.empty() && g_serialLineBuf.back() == '\r') {
      g_serialLineBuf.pop_back();
    }
    deliverSerialLine(g_serialLineBuf);
    g_serialLineBuf.clear();
  } else {
    g_serialLineBuf.push_back((char)c);
  }
  return 1;
}

// ---------------------------------------------------------------------------
// Serial RX -- host writes (sim::pushSerialRx, from --serial-in/--serial-tail
// in sim_main.cpp), HardwareSerialSim::available/read/peek() drain.
// ---------------------------------------------------------------------------

namespace {
constexpr size_t kSerialRxCap = 8192; // bytes; oldest dropped past this
std::deque<uint8_t> g_serialRxQueue;
} // namespace

namespace sim {

void pushSerialRx(const char *bytes, size_t n) {
  if (!bytes) return;
  for (size_t i = 0; i < n; i++) g_serialRxQueue.push_back((uint8_t)bytes[i]);
  while (g_serialRxQueue.size() > kSerialRxCap) g_serialRxQueue.pop_front();
}

int serialRxAvailable() { return (int)g_serialRxQueue.size(); }

int serialRxRead() {
  if (g_serialRxQueue.empty()) return -1;
  uint8_t b = g_serialRxQueue.front();
  g_serialRxQueue.pop_front();
  return b;
}

int serialRxPeek() {
  if (g_serialRxQueue.empty()) return -1;
  return g_serialRxQueue.front();
}

} // namespace sim

// ---------------------------------------------------------------------------
// Wire
// ---------------------------------------------------------------------------

TwoWire Wire;

// ---------------------------------------------------------------------------
// NVS (backs Preferences)
// ---------------------------------------------------------------------------

namespace {
std::map<std::string, int> g_nvs;
std::string g_nvsPath;
bool g_nvsHasPath = false;

void nvsLoad() {
  g_nvs.clear();
  if (!g_nvsHasPath) return;
  std::ifstream f(g_nvsPath);
  if (!f) return;
  std::string line;
  while (std::getline(f, line)) {
    size_t eq = line.find('=');
    if (eq == std::string::npos || eq == 0) continue;
    std::string key = line.substr(0, eq);
    std::string val = line.substr(eq + 1);
    if (val.empty()) continue;
    char *end = nullptr;
    long v = std::strtol(val.c_str(), &end, 10);
    if (end != val.c_str()) g_nvs[key] = (int)v;
  }
}

void nvsSave() {
  if (!g_nvsHasPath) return;
  std::ofstream f(g_nvsPath, std::ios::trunc);
  if (!f) return;
  for (const auto &kv : g_nvs) {
    f << kv.first << "=" << kv.second << "\n";
  }
}
} // namespace

namespace sim {

void setNvsPath(const char *path) {
  if (path) {
    g_nvsPath = path;
    g_nvsHasPath = true;
  } else {
    g_nvsPath.clear();
    g_nvsHasPath = false;
  }
}

} // namespace sim

bool Preferences::begin(const char *name, bool readOnly) {
  _ns = name ? name : "";
  _readOnly = readOnly;
  _open = true;
  return true;
}

void Preferences::end() { _open = false; }

int Preferences::getInt(const char *key, int defaultValue) {
  if (!_open || !key) return defaultValue;
  auto it = g_nvs.find(_ns + "/" + key);
  return it != g_nvs.end() ? it->second : defaultValue;
}

size_t Preferences::putInt(const char *key, int value) {
  if (!_open || !key || _readOnly) return 0;
  g_nvs[_ns + "/" + key] = value;
  nvsSave();
  return sizeof(int);
}

// ---------------------------------------------------------------------------
// Random -- deterministic xorshift32, seeded via sim::setRandomSeed() (host
// side, before setup()) or the sketch's own randomSeed()/esp_random() calls.
// Never libc rand(), so headless/virtual-clock replays stay reproducible.
// ---------------------------------------------------------------------------

namespace {
uint32_t g_rngState = 1; // sim_host.h: "Default 1"

uint32_t xorshift32Next() {
  uint32_t x = g_rngState;
  x ^= x << 13;
  x ^= x >> 17;
  x ^= x << 5;
  g_rngState = x;
  return x;
}

void seedRng(uint32_t seed) {
  // xorshift32 has a fixed point at state 0 (stays 0 forever) -- remap it
  // to an arbitrary nonzero constant rather than let the sequence degenerate.
  g_rngState = seed ? seed : 0x9E3779B9u;
}
} // namespace

namespace sim {

void setRandomSeed(uint32_t seed) { seedRng(seed); }

} // namespace sim

void randomSeed(unsigned long seed) { seedRng((uint32_t)seed); }

uint32_t esp_random() { return xorshift32Next(); }

long random(long howsmall, long howbig) {
  if (howsmall >= howbig) return howsmall;
  uint32_t span = (uint32_t)(howbig - howsmall);
  return howsmall + (long)(xorshift32Next() % span);
}

long random(long howbig) { return random(0L, howbig); }

// ---------------------------------------------------------------------------
// Lifecycle
// ---------------------------------------------------------------------------

namespace sim {

void runtimeInit() {
  // Zero the clock but do NOT touch the clock *mode* -- the host selects
  // realtime vs virtual with useVirtualClock() before calling us, and
  // resetting it here would silently drop headless runs back onto the wall
  // clock (non-deterministic, and --dt ignored).
  g_virtualUs = 0;
  ::timeBeginPeriod(1); // 1ms Sleep() granularity -- see hostDelay()
  g_epoch = SteadyClock::now();

  g_touchDown = false;
  g_touchX = 0;
  g_touchY = 0;

  g_frameCount = 0;

  g_serialLineBuf.clear();
  g_serialRxQueue.clear();

  nvsLoad();
}

void runtimeShutdown() {
  ::timeEndPeriod(1);
  if (!g_serialLineBuf.empty()) {
    deliverSerialLine(g_serialLineBuf);
    g_serialLineBuf.clear();
  }
  nvsSave();
}

} // namespace sim
