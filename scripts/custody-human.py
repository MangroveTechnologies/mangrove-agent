"""Run with the protected installation's Python -I as the enrolled human UID."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from src.custody.human_terminal import main

try:
    main()
except (Exception, KeyboardInterrupt):
    raise SystemExit('Human custody action did not complete normally. Inspect its original request status before retrying; no private details are displayed.') from None
