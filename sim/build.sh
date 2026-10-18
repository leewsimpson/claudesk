#!/usr/bin/env bash
# Builds sim/build/<project>-sim.exe: the desktop simulator for a firmware
# project's unmodified src/main.cpp. Plain g++ + Win32 GDI, zero third-party
# dependencies (no CMake/make/ninja/SDL).
#
# Usage: sim/build.sh [PROJECT_DIR]
#   PROJECT_DIR - path to a PlatformIO firmware project containing
#                 src/main.cpp and include/. Relative paths resolve against
#                 the repo root. Default: usage-display
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT_DIR"

PROJECT_ARG="${1:-usage-display}"
case "$PROJECT_ARG" in
  /*|?:*) PROJECT_DIR="$PROJECT_ARG" ;;         # already absolute (unix or C:/-style)
  *) PROJECT_DIR="$ROOT_DIR/$PROJECT_ARG" ;;
esac
PROJECT_DIR="${PROJECT_DIR%/}"

MAIN_CPP="$PROJECT_DIR/src/main.cpp"
if [ ! -f "$MAIN_CPP" ]; then
  echo "error: no src/main.cpp found for project '$PROJECT_ARG'" >&2
  echo "  looked for: $MAIN_CPP" >&2
  exit 1
fi

GFX="$ROOT_DIR/vendor-repo/examples/arduino/libraries/GFX_Library_for_Arduino/src"

PROJECT_NAME="$(basename "$PROJECT_DIR")"
BUILD_DIR="sim/build"
mkdir -p "$BUILD_DIR"
OUT="$BUILD_DIR/${PROJECT_NAME}-sim.exe"

g++ -std=gnu++17 -O2 -Wall \
  -Isim/include -Isim/shim -I"$PROJECT_DIR/include" -I"$GFX" \
  sim/src/sim_main.cpp sim/src/png_write.cpp sim/src/sim_runtime.cpp \
  "$MAIN_CPP" \
  "$GFX/Arduino_GFX.cpp" "$GFX/Arduino_G.cpp" "$GFX/canvas/Arduino_Canvas.cpp" "$GFX/Arduino_DataBus.cpp" \
  -lgdi32 -luser32 -lwinmm \
  -o "$OUT"

echo "built $OUT"
