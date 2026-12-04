#!/bin/bash
# Independent human code-update window only; no setup progression or signing.
set -euo pipefail
cd "$(dirname "$0")/.."
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    "$candidate" -I scripts/install-verification-helper.py
    read -r -p 'Press Return to close this installer window. ' _
    exit 0
  fi
done
printf '%s\n' 'Python 3.11+ is required.' >&2
exit 1
