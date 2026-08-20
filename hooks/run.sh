#!/usr/bin/env bash
# Pick a working Python and run serial_queue.py with it.
#
# Hardcoding `python3` breaks on Windows, where `python3` is a Microsoft Store
# stub that prints an install prompt and exits non-zero; hardcoding `python`
# breaks on distributions that only ship `python3`. Probe instead, and let
# SERIAL_QUEUE_PYTHON override.
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PY="${SERIAL_QUEUE_PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in python3 python py; do
    if command -v "$candidate" >/dev/null 2>&1 \
       && "$candidate" -c 'import sys' >/dev/null 2>&1; then
      PY="$candidate"
      break
    fi
  done
fi

# No usable interpreter: stay out of the way rather than blocking the turn.
if [ -z "$PY" ]; then
  exit 0
fi

exec "$PY" "$DIR/serial_queue.py" "$@"
