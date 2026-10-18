// Wire.h -- do-nothing stand-in for Arduino's TwoWire (I2C) API.
//
// Nothing in the sim talks real I2C -- the touch driver reads its state
// straight from sim::touchDown()/touchX()/touchY() -- but main.cpp calls
// Wire.begin(sda, scl) and passes the global `Wire` by reference into
// touch.begin(), so the type and the global instance both need to exist.
#pragma once

#include <cstdint>

class TwoWire {
public:
  bool begin(int sda = -1, int scl = -1, uint32_t frequency = 0) {
    (void)sda;
    (void)scl;
    (void)frequency;
    return true;
  }
};

extern TwoWire Wire;
