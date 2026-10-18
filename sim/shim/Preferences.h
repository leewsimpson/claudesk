// Preferences.h -- stand-in for ESP32 Arduino's NVS-backed Preferences API.
//
// Just enough surface for main.cpp: begin(namespace, readOnly), getInt,
// putInt. Backed by sim_runtime.cpp's in-memory key/value map (namespace-
// qualified keys, e.g. "flappy/hi"), which is optionally persisted to the
// text file named via sim::setNvsPath() -- see sim_runtime.cpp for the
// actual storage. Method bodies live there (out-of-line), not here, since
// they need access to that shared store.
#pragma once

#include <cstddef>
#include <string>

class Preferences {
public:
  bool begin(const char *name, bool readOnly = false);
  void end();

  int getInt(const char *key, int defaultValue = 0);
  size_t putInt(const char *key, int value);

private:
  std::string _ns;
  bool _readOnly = false;
  bool _open = false;
};
