"""Protected wallet startup entry; private dialogs remain separate from the desktop."""
import argparse
import importlib.util
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def verify_bundle(root, owned):
    bundle = root / 'scripts/desktop/Mangrove Wallet.app'
    binary = bundle / 'Contents/MacOS/mangrove-custody-desktop'
    if not binary.is_file():
        raise ValueError('The new wallet app is missing. Install a complete wallet release; the legacy dashboard will not be opened.')
    # The bundle and every ancestor/resource must be immutable to the agent.
    for path in (*bundle.parents, bundle, *bundle.rglob('*')):
        owned(path, 0)
    return bundle


def run_desktop(bundle):
    # LaunchServices reuses an already-open app. Waiting keeps the existing
    # LaunchAgent identity alive until Quit; SIGUSR1 only brings the app forward.
    wake = False
    def request_show(*_):
        nonlocal wake
        wake = True
    previous = signal.getsignal(signal.SIGUSR1)
    signal.signal(signal.SIGUSR1, request_show)
    try:
        child = subprocess.Popen(['/usr/bin/open', '-W', str(bundle)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        while True:
            if wake:
                wake = False
                subprocess.run(['/usr/bin/open', str(bundle)], check=True, timeout=10,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
            try:
                result = child.wait(timeout=.25)
            except subprocess.TimeoutExpired:
                continue
            if result != 0:
                raise ValueError('The protected wallet app could not be opened. Reinstall a complete wallet release.')
            return
    finally:
        signal.signal(signal.SIGUSR1, previous)


def main():
    # Ignore presentation-only wakeups until initialization finishes.
    signal.signal(signal.SIGUSR1, lambda *_: None)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    try:
        if sys.platform != 'darwin':
            raise ValueError('Unsupported desktop platform')
        sys.path.insert(0, str(ROOT / 'server'))
        from src.custody.human_client import initialize
        controller = initialize(args.config)
        controller.require_role()
        spec = importlib.util.spec_from_file_location('protected_bootstrap', ROOT / 'scripts/custody_bootstrap.py')
        bootstrap = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bootstrap)
        bundle = verify_bundle(ROOT, bootstrap.owned)
        run_desktop(bundle)
    except Exception:  # Never expose private service errors or fall back to legacy UI.
        print('Protected wallet app unavailable. Install the complete desktop release and reopen setup. '
              'No wallet action was approved.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
