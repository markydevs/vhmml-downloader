#!/bin/bash
cd -- "$(dirname -- "$0")" || exit 1

# Finder and Terminal can use different PATHs. Prefer an existing working setup.
needs_tk=1
for arg in "$@"; do
  case "$arg" in --cli|--help|-h) needs_tk=0 ;; esac
done
for python in .venv/bin/python /usr/local/bin/python3 "$(command -v python3)" /opt/homebrew/bin/python3; do
  [ -x "$python" ] || continue
  "$python" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null || continue
  if [ "$needs_tk" -eq 1 ]; then
    "$python" -c 'import tkinter' 2>/dev/null || continue
  fi
  "$python" bootstrap.py "$@"
  result=$?
  if [ "$result" -ne 0 ] && [ -t 0 ]; then
    read -r -p "Press Return to close. "
  fi
  exit "$result"
done
echo "Install Python 3.11 or newer with Tcl/Tk from https://www.python.org/downloads/ and try again."
if [ -t 0 ]; then read -r -p "Press Return to close. "; fi
exit 1
