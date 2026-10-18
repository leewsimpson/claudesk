// Print.h -- minimal stand-in for Arduino's Print base class.
//
// Arduino_GFX derives from this so canvas->println()/print() work. Only the
// overloads actually exercised by the sketch (const char*, integers via
// snprintf'd buffers, and the no-arg println()) plus enough of the general
// shape to be a believable Print are provided -- not the full Arduino API
// (no Printable, no String/__FlashStringHelper overloads: the sketch never
// calls those on `canvas`).
#pragma once

#include <cstdint>
#include <cstdio>
#include <cstring>

class Print {
public:
  virtual ~Print() {}

  virtual size_t write(uint8_t c) = 0;

  virtual size_t write(const uint8_t *buffer, size_t size) {
    size_t n = 0;
    for (size_t i = 0; i < size; i++) n += write(buffer[i]);
    return n;
  }

  size_t write(const char *str) {
    if (!str) return 0;
    return write((const uint8_t *)str, strlen(str));
  }

  size_t print(const char *str) { return write(str); }
  size_t print(char c) { return write((uint8_t)c); }

  size_t print(int n, int base = 10) { return printNumber((long)n, base); }
  size_t print(unsigned int n, int base = 10) { return printUNumber((unsigned long)n, base); }
  size_t print(long n, int base = 10) { return printNumber(n, base); }
  size_t print(unsigned long n, int base = 10) { return printUNumber(n, base); }
  size_t print(double n, int digits = 2) { return printFloat(n, digits); }

  size_t println() { return write("\r\n"); }
  size_t println(const char *str) { return print(str) + println(); }
  size_t println(char c) { return print(c) + println(); }
  size_t println(int n, int base = 10) { return print(n, base) + println(); }
  size_t println(unsigned int n, int base = 10) { return print(n, base) + println(); }
  size_t println(long n, int base = 10) { return print(n, base) + println(); }
  size_t println(unsigned long n, int base = 10) { return print(n, base) + println(); }
  size_t println(double n, int digits = 2) { return print(n, digits) + println(); }

private:
  size_t printNumber(long n, int base) {
    char buf[34];
    if (base == 10) snprintf(buf, sizeof(buf), "%ld", n);
    else if (n < 0) snprintf(buf, sizeof(buf), "-%lx", -n);
    else snprintf(buf, sizeof(buf), "%lx", n);
    return write(buf);
  }
  size_t printUNumber(unsigned long n, int base) {
    char buf[34];
    snprintf(buf, sizeof(buf), base == 10 ? "%lu" : "%lx", n);
    return write(buf);
  }
  size_t printFloat(double n, int digits) {
    char buf[64];
    snprintf(buf, sizeof(buf), "%.*f", digits, n);
    return write(buf);
  }
};
