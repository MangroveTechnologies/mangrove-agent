#!/bin/bash
# Opened by setup.sh in Terminal.app; never authenticate inside a coding client.
set -euo pipefail
cd "$(dirname "$0")/.."
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    exec "$candidate" -I scripts/custody_bootstrap.py human
  fi
done
printf '%s\n' 'Python 3.11+ is needed to run setup.' >&2
exit 1
