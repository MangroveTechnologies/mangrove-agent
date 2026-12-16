"""Fixed public desktop bridge. Only an installed, immutable Python runtime may run it."""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
from src.custody.desktop_view import snapshot
from src.custody.human_client import initialize
from src.custody.transport import MAX_FRAME


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', choices=('snapshot', 'refresh', 'open-approvals', 'setup', 'wallet', 'private-wallet', 'native-wallet', 'manage'), required=True)
    args = parser.parse_args()
    try:
        controller = initialize(args.config)
        if args.action == 'open-approvals':
            if sys.platform != 'darwin':
                raise ValueError('Unsupported platform')
            controller.require_role()
            # Show the existing registered human UI. Do not create another
            # approval process or introduce a second approval authority.
            subprocess.run(['/bin/launchctl', 'kill', 'SIGUSR1',
                            f'gui/{os.geteuid()}/io.mangrove.wallet-approvals'],
                           check=True, timeout=10, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            result = {'opened': True}
        elif args.action in {'wallet', 'private-wallet', 'native-wallet'}:
            from src.custody.desktop_wallet import dispatch, open_private
            payload = sys.stdin.buffer.read(4097)
            if len(payload) > 4096:
                raise ValueError('Wallet request exceeds size limit')
            request = json.loads(payload)
            if args.action == 'private-wallet':
                from src.custody.private_session import private_dialog_lock
                with private_dialog_lock():
                    open_private(controller, request)
                return  # Never serialize even a private dialog result.
            if args.action == 'native-wallet':
                from src.custody.desktop_wallet import dispatch_private
                from src.custody.private_session import private_dialog_lock
                with private_dialog_lock():
                    result = dispatch_private(controller, request)
            else:
                result = dispatch(controller, request)
        elif args.action in {'setup', 'manage'}:
            if args.action == 'manage':
                from src.custody.desktop_manage import dispatch
            else:
                from src.custody.desktop_setup import dispatch
            payload = sys.stdin.buffer.read(4097)
            if len(payload) > 4096:
                raise ValueError('Setup request exceeds size limit')
            result = dispatch(controller, json.loads(payload))
        else:
            result = snapshot(controller, refresh=args.action == 'refresh')
        encoded = json.dumps(result, separators=(',', ':'), allow_nan=False)
        if len(encoded.encode()) + 1 > MAX_FRAME:
            raise ValueError('Projection exceeds size limit')
        print(encoded)
    except Exception:  # noqa: BLE001 -- never return private service errors
        raise SystemExit('Protected desktop request unavailable or refused. No private error details are included.') from None


if __name__ == '__main__':
    main()
