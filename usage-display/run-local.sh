#!/usr/bin/env bash
# run-local.sh -- one-command local launcher for usage-display: builds
# the sim if needed, starts the Python bridge writing a feed file, launches
# the sim tailing that feed file (window by default, or headless capture),
# and cleans up the bridge process + feed file on exit.
#
# For MSYS2 / Git Bash. Works from the repo root OR from usage-display/
# -- paths are resolved from this script's own location, not the caller's cwd
# (same pattern as sim/build.sh).
#
# Usage: usage-display/run-local.sh [--fake] [--headless] [sim args...]
#   --fake      pass --fake to the bridge (synthetic data, no real session/API
#               polling)
#   --headless  headless capture instead of a window: adds
#               --headless --frames 300 --every 50 --out sim/out/usage to the
#               sim invocation instead of opening a window. Override any of
#               those by passing your own --frames/--every/--out among the
#               pass-through args (last one wins, sim processes them in order).
#   anything else is forwarded verbatim to the sim executable, e.g.
#     run-local.sh --scale 2
#     run-local.sh --headless --frames 900 --every 30
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
PROJECT_DIR="$ROOT_DIR/usage-display"

SIM_EXE="$ROOT_DIR/sim/build/usage-display-sim.exe"
MAIN_CPP="$PROJECT_DIR/src/main.cpp"
BRIDGE_PY="$ROOT_DIR/bridge/claude_usage_bridge.py"
FEED_DIR="$ROOT_DIR/sim/out/usage"
FEED_FILE="$FEED_DIR/bridge-feed.txt"

# ---------------------------------------------------------------------------
# Args: pull out --fake / --headless, forward everything else to the sim.
# ---------------------------------------------------------------------------
FAKE=0
HEADLESS=0
PASSTHRU=()
for arg in "$@"; do
  case "$arg" in
    --fake) FAKE=1 ;;
    --headless) HEADLESS=1 ;;
    *) PASSTHRU+=("$arg") ;;
  esac
done

# ---------------------------------------------------------------------------
# Find python. Try `python` then `python3`; some Windows setups have a
# `python3` App Execution Alias on PATH that exists but fails when actually
# invoked (opens the Store instead of running), so presence on PATH alone
# isn't enough -- confirm it runs.
# ---------------------------------------------------------------------------
PYTHON=""
for cand in python python3; do
  if command -v "$cand" >/dev/null 2>&1 && "$cand" --version >/dev/null 2>&1; then
    PYTHON="$cand"
    break
  fi
done
if [ -z "$PYTHON" ]; then
  echo "error: python not found on PATH -- install Python 3 and make sure 'python' (or 'python3') actually runs (Windows' App Execution Alias stub doesn't count), then retry" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Build the sim if it's missing or older than the sketch.
# ---------------------------------------------------------------------------
if [ ! -f "$MAIN_CPP" ]; then
  echo "error: $MAIN_CPP not found -- the firmware sketch hasn't been written yet, nothing to build or run" >&2
  exit 1
fi

NEED_BUILD=0
if [ ! -f "$SIM_EXE" ]; then
  NEED_BUILD=1
elif [ "$MAIN_CPP" -nt "$SIM_EXE" ]; then
  NEED_BUILD=1
fi
if [ "$NEED_BUILD" -eq 1 ]; then
  echo "building $SIM_EXE ..."
  bash "$ROOT_DIR/sim/build.sh" usage-display
fi
if [ ! -f "$SIM_EXE" ]; then
  echo "error: build did not produce $SIM_EXE" >&2
  exit 1
fi

if [ ! -f "$BRIDGE_PY" ]; then
  echo "error: $BRIDGE_PY not found -- the bridge script hasn't been written yet, cannot start it" >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Start the bridge in the background, writing the feed file the sim tails.
# ---------------------------------------------------------------------------
mkdir -p "$FEED_DIR"
rm -f "$FEED_FILE"

BRIDGE_ARGS=(--out "$FEED_FILE")
if [ "$FAKE" -eq 1 ]; then
  BRIDGE_ARGS+=(--fake)
fi

echo "starting bridge: $PYTHON $BRIDGE_PY ${BRIDGE_ARGS[*]}"
"$PYTHON" "$BRIDGE_PY" "${BRIDGE_ARGS[@]}" &
BRIDGE_PID=$!

cleanup() {
  if kill -0 "$BRIDGE_PID" 2>/dev/null; then
    kill "$BRIDGE_PID" 2>/dev/null || true
    wait "$BRIDGE_PID" 2>/dev/null || true
  fi
  rm -f "$FEED_FILE"
}
trap cleanup EXIT INT TERM

# ---------------------------------------------------------------------------
# Launch the sim tailing the feed file.
# ---------------------------------------------------------------------------
SIM_ARGS=(--serial-tail "$FEED_FILE")
if [ "$HEADLESS" -eq 1 ]; then
  OUT_DIR="$ROOT_DIR/sim/out/usage"
  mkdir -p "$OUT_DIR"
  SIM_ARGS+=(--headless --frames 300 --every 50 --out "$OUT_DIR")
fi
SIM_ARGS+=("${PASSTHRU[@]}")

echo "launching sim: $SIM_EXE ${SIM_ARGS[*]}"
"$SIM_EXE" "${SIM_ARGS[@]}"
