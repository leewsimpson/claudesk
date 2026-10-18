// Arduino_GFX_Library.h -- desktop shim's replacement for the real GFX
// library's umbrella header.
//
// Pulls in the *real*, unmodified Arduino_GFX.h and canvas/Arduino_Canvas.h
// (found via the GFX library's own src/ directory later on the include
// path -- see the -I order note in the task brief) so all the actual
// rasterization code (Arduino_GFX.cpp, Arduino_G.cpp, canvas/Arduino_Canvas.cpp)
// is the genuine library, unmodified.
//
// On top of that this header supplies the two classes main.cpp instantiates
// that don't exist on desktop: a stub QSPI bus (Arduino_ESP32QSPI) and a
// stub CO5300 panel driver (Arduino_CO5300) whose draw16bitRGBBitmap() is
// the one real seam -- it's what canvas->flush() ultimately calls, so it's
// wired straight to sim::submitFrame().
#pragma once

#include "Arduino_GFX.h"
#include "canvas/Arduino_Canvas.h"

#include "sim_host.h"

// ---------------------------------------------------------------------------
// Arduino_ESP32QSPI -- stub bus
// ---------------------------------------------------------------------------
// main.cpp only ever constructs this and hands the pointer to Arduino_CO5300
// -- nothing calls any of its methods directly -- so every Arduino_DataBus
// pure virtual is a no-op. Real signature match (constructor + pure
// virtuals) is all that's needed for the sketch to compile and link.
class Arduino_ESP32QSPI : public Arduino_DataBus {
public:
  Arduino_ESP32QSPI(int8_t cs, int8_t sclk, int8_t d0, int8_t d1, int8_t d2, int8_t d3) {
    (void)cs;
    (void)sclk;
    (void)d0;
    (void)d1;
    (void)d2;
    (void)d3;
  }

  bool begin(int32_t speed = SPI_DEFAULT_FREQ, int8_t dataMode = GFX_NOT_DEFINED) override {
    (void)speed;
    (void)dataMode;
    return true;
  }
  void beginWrite() override {}
  void endWrite() override {}
  void writeCommand(uint8_t) override {}
  void writeCommand16(uint16_t) override {}
  void writeCommandBytes(uint8_t *, uint32_t) override {}
  void write(uint8_t) override {}
  void write16(uint16_t) override {}
  void writeRepeat(uint16_t, uint32_t) override {}
  void writeBytes(uint8_t *, uint32_t) override {}
  void writePixels(uint16_t *, uint32_t) override {}
};

// ---------------------------------------------------------------------------
// Arduino_CO5300 -- stub panel driver
// ---------------------------------------------------------------------------
// Derives from Arduino_G directly (not the real driver's Arduino_TFT
// chain) since Arduino_Canvas's constructor only requires an Arduino_G*
// output target, and main.cpp never calls anything on `gfx` beyond
// setBrightness() -- everything else goes through `canvas`.
class Arduino_CO5300 : public Arduino_G {
public:
  Arduino_CO5300(Arduino_DataBus *bus, int8_t rst, uint8_t rotation, int16_t w, int16_t h,
                 uint8_t col_offset1 = 0, uint8_t row_offset1 = 0,
                 uint8_t col_offset2 = 0, uint8_t row_offset2 = 0)
      : Arduino_G(w, h) {
    (void)bus;
    (void)rst;
    (void)rotation;
    (void)col_offset1;
    (void)row_offset1;
    (void)col_offset2;
    (void)row_offset2;
  }

  bool begin(int32_t speed = GFX_NOT_DEFINED) override {
    (void)speed;
    return true;
  }

  void drawBitmap(int16_t, int16_t, uint8_t *, int16_t, int16_t, uint16_t, uint16_t) override {}
  void drawIndexedBitmap(int16_t, int16_t, uint8_t *, uint16_t *, int16_t, int16_t, int16_t = 0) override {}
  void draw3bitRGBBitmap(int16_t, int16_t, uint8_t *, int16_t, int16_t) override {}
  void draw24bitRGBBitmap(int16_t, int16_t, uint8_t *, int16_t, int16_t) override {}

  // The one real seam: canvas->flush() calls this with the whole framebuffer.
  void draw16bitRGBBitmap(int16_t x, int16_t y, uint16_t *bitmap, int16_t w, int16_t h) override {
    (void)x;
    (void)y;
    sim::submitFrame(bitmap, w, h);
  }

  void setBrightness(uint8_t v) { sim::setBrightness(v); }
};
