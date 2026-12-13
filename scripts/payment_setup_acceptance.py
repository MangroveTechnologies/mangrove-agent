"""Disposable native-CI check of the real interactive setup; chooses Finish later."""
import os
import pty
import select
import subprocess
import sys
import time
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    master, terminal = pty.openpty()
    child = subprocess.Popen(
        [sys.executable, '-I', str(root / 'scripts/setup-payment-wallet.py')],
        stdin=terminal, stdout=terminal, stderr=terminal,
        env={**os.environ, 'TERM': 'dumb', 'NO_COLOR': '1'},
    )
    os.close(terminal)
    output = b''
    answered = False
    deadline = time.monotonic() + 300
    try:
        while time.monotonic() < deadline:
            if select.select([master], [], [], 0.2)[0]:
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                if not answered and b'Choice [1]: ' in output:
                    assert b'Set up your payment wallet:' in output
                    os.write(master, b'4\n')
                    answered = True
            elif child.poll() is not None:
                break
        assert child.wait(timeout=10) == 0, 'Interactive setup failed'
        assert answered, 'The real wallet wizard was not reached'
        assert b'Wallet configuration is incomplete.' in output
        assert b'No paid call was made.' in output
    finally:
        os.close(master)
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)


if __name__ == '__main__':
    main()
