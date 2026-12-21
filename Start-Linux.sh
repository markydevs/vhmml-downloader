#!/bin/sh
cd -- "$(dirname -- "$0")" || exit 1
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python bootstrap.py "$@"
fi
if ! command -v python3 >/dev/null 2>&1; then
  echo "Install Python 3.11 or newer, python3-venv and python3-tk, then try again."
  exit 1
fi
exec python3 bootstrap.py "$@"
