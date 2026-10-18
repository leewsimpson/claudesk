// pgmspace.h -- desktop stub.
//
// On AVR/ESP, PROGMEM data lives in a separate address space and must be
// read through pgm_read_* accessors. On desktop there's no such thing --
// everything is regular RAM -- so PROGMEM is empty and every accessor is a
// plain dereference.
//
// Arduino_GFX.cpp only pulls this in via <pgmspace.h> under
// __AVR__/ESP8266/ESP32, none of which this shim defines, so it relies on
// the pgm_read_* macros already being visible from Arduino.h by the time
// Arduino_GFX.h's own (weaker, #ifndef-guarded) fallback definitions run.
// Arduino.h includes this header before anything else needs it.
#pragma once

#include <cstring>

#ifndef PROGMEM
#define PROGMEM
#endif

#ifndef PGM_P
#define PGM_P const char *
#endif

#ifndef PSTR
#define PSTR(s) (s)
#endif

#ifndef pgm_read_byte
#define pgm_read_byte(addr) (*(const unsigned char *)(addr))
#endif
#ifndef pgm_read_sbyte
#define pgm_read_sbyte(addr) (*(const signed char *)(addr))
#endif
#ifndef pgm_read_word
#define pgm_read_word(addr) (*(const unsigned short *)(addr))
#endif
#ifndef pgm_read_dword
#define pgm_read_dword(addr) (*(const unsigned long *)(addr))
#endif
#ifndef pgm_read_float
#define pgm_read_float(addr) (*(const float *)(addr))
#endif
#ifndef pgm_read_ptr
#define pgm_read_ptr(addr) (*(void *const *)(addr))
#endif
// NOTE: deliberately not defining pgm_read_pointer here -- Arduino_GFX.h
// defines it itself, unconditionally (not #ifndef-guarded like its other
// pgm_read_* macros), so defining it here too just produces a harmless but
// noisy "redefined" warning when Arduino_GFX.h is included afterward.

inline void *memcpy_P(void *dest, const void *src, size_t n) { return memcpy(dest, src, n); }
inline int strcmp_P(const char *a, const char *b) { return strcmp(a, b); }
inline size_t strlen_P(const char *s) { return strlen(s); }
