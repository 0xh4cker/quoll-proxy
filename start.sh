#!/bin/sh
# First run installs everything into this folder. After that it just starts Quoll.
set -e
cd "$(dirname "$0")"
if [ ! -f .venv/ready ]; then
  if [ ! -x .venv/bin/python ]; then
    # Use the first Python that is 3.11 or newer, or let uv provide one.
    for py in python3 python3.14 python3.13 python3.12 python3.11; do
      if "$py" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then break; fi
      py=
    done
    if [ -n "$py" ]; then
      "$py" -m venv .venv || {
        rm -rf .venv
        echo "Python couldn't set up its environment. On Debian and Ubuntu, run: sudo apt install python3-venv" >&2
        exit 1
      }
    elif command -v uv >/dev/null; then uv venv --seed --python 3.12 .venv
    else echo "Quoll needs Python 3.11 or newer." >&2; exit 1
    fi
  fi
  .venv/bin/python -m pip install -r requirements.txt
  .venv/bin/python -m playwright install chromium || echo "Chromium wasn't installed. Quoll will try Chrome or Edge instead."
  touch .venv/ready
fi
exec .venv/bin/python -m quoll "$@"
