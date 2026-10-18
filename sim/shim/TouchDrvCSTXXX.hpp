// TouchDrvCSTXXX.hpp -- stand-in for SensorLib's CST9217 touch driver.
//
// Real hardware polling (getPoint()) is replaced with a direct read of the
// sim runtime's touch state (sim::touchDown()/touchX()/touchY()), which the
// host app drives via sim_host.h's setTouch(). setPins()/begin() are kept
// as no-ops that just validate the call shape main.cpp uses -- there's no
// real I2C bus underneath to fail against, so begin() always succeeds.
#pragma once

#include <cstdint>

#include "Wire.h"

#define CST92XX_SLAVE_ADDRESS 0x5A

class TouchDrvCST92xx {
public:
  TouchDrvCST92xx() {}

  void setPins(int rst, int intPin) {
    _rst = rst;
    _int = intPin;
  }

  bool begin(TwoWire &wire, uint8_t addr, int sda, int scl) {
    (void)wire;
    (void)addr;
    (void)sda;
    (void)scl;
    return true;
  }

  // Returns the number of touch points written into x[]/y[] (0 or 1 --
  // this stub, like the real single-point polling usage in main.cpp, only
  // ever reports one point).
  uint8_t getPoint(int16_t *x, int16_t *y, uint8_t count = 1);

private:
  int _rst = -1;
  int _int = -1;
};
