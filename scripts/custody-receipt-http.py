"""Protected receipt helper: public signed input only, no custody initialization."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from src.custody.receipt_transport import child_main

if __name__ == '__main__':
    child_main()
