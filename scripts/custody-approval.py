"""Protected approval window; run installed Python -I in the enrolled human desktop."""
import argparse
import signal
import sys
from pathlib import Path

# A repeated setup may ask an already-starting desktop job to show itself.
# Ignore that presentation-only signal until the native event loop is ready.
if hasattr(signal, 'SIGUSR1'):
    signal.signal(signal.SIGUSR1, lambda *_: None)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))

from src.custody.human_client import initialize

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--config', required=True)
args = parser.parse_args()
try:
    controller = initialize(args.config)
    from src.custody.approval_ui import open_screen
    open_screen(controller)
except Exception:  # noqa: BLE001 - neither secret nor arbitrary exception text may escape
    raise SystemExit('Human approval screen unavailable or refused. Use the protected installation in an independent human desktop session. No error details or wallet secrets are included.') from None
