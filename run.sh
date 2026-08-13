#!/usr/bin/env bash
# Convenience launcher for the terminal emulator.
# Passes any arguments straight through to linux_terminal.py
exec python3 "$(dirname "$(readlink -f "$0")")/linux_terminal.py" "$@"
