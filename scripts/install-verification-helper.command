#!/bin/bash
# Independent human code-update window only; no setup progression or signing.
set -euo pipefail
cd "$(dirname "$0")/.."
for candidate in python3.13 python3.12 python3.11 python3; do
  if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    "$candidate" -I - <<'PY'
import importlib.util
import os
import sys
from pathlib import Path
if sys.platform != 'darwin' or os.geteuid() == 0 or not os.isatty(1):
    raise SystemExit('Open this file in your independent human macOS Terminal, without sudo.')
# The bootstrap reads its human approvals from the terminal, not this heredoc.
sys.stdin = open('/dev/tty')
path = Path.cwd() / 'scripts/custody_bootstrap.py'
spec = importlib.util.spec_from_file_location('verification_installer', path)
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
record = bootstrap.review_code_update(bootstrap.protected_record(allow_pending=True))
expected = bootstrap.clean_revision()
if record['revision'] != expected:
    raise SystemExit('Update not installed. No verification or signing was performed.')
print('Verification helper installed. No verification, setup progression or wallet approval was performed.')
PY
    read -r -p 'Press Return to close this installer window. ' _
    exit 0
  fi
done
printf '%s\n' 'Python 3.11+ is required.' >&2
exit 1
