#!/usr/bin/env bash
# Fetches Waveshare's ESP32-S3-Touch-AMOLED-1.75 repo into ./vendor-repo at a
# pinned commit. Only examples/arduino/ is checked out: it holds the bundled
# Arduino libraries (Arduino_GFX, SensorLib, ...) that both the firmware
# (platformio.ini lib_extra_dirs) and the desktop simulator compile against.
# LVGL and its display driver are version-coupled, so the pin matters.
#
# Usage: scripts/fetch-vendor.sh      (safe to re-run)
set -euo pipefail

REPO_URL="https://github.com/waveshareteam/ESP32-S3-Touch-AMOLED-1.75.git"
COMMIT="e4344e70c2fa78a13e8a06566507f1ba8af6672a"

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$ROOT_DIR/vendor-repo"

if [ ! -d "$DEST/.git" ]; then
  git clone --filter=blob:none --no-checkout "$REPO_URL" "$DEST"
fi

cd "$DEST"
git sparse-checkout set examples/arduino
git fetch --filter=blob:none origin "$COMMIT" 2>/dev/null || true
git -c advice.detachedHead=false checkout "$COMMIT"
echo "vendor-repo ready at $(git rev-parse --short HEAD)"
