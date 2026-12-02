#!/bin/bash
# Opened by setup.sh in Terminal.app; never authenticate inside a coding client.
set -euo pipefail
finish() {
  result=$?
  trap - EXIT
  if [ "$result" -eq 130 ]; then
    exit 130
  fi
  if [ "$result" -ne 0 ]; then
    printf '\n%s\n' 'Guided setup stopped before completion. Read the error above.' >&2
    printf '%s\n' 'After resolving it, run scripts/setup.sh again from this same checkout.' >&2
  fi
  if [ -t 0 ]; then
    trap 'printf "\nSetup window closed.\n"; exit 130' INT
    read -r -p 'Press Return to close this setup window. ' _ || true
  fi
  exit "$result"
}
trap finish EXIT
cd "$(dirname "$0")/.."
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    "$candidate" -I scripts/custody_bootstrap.py human
    exit 0
  fi
done
printf '%s\n' 'Python 3.11+ is needed to run setup.' >&2
exit 1
