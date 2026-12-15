"""Human-only launch preflight. No wallet operation or spending approval."""
import argparse
import sys
from pathlib import Path


def main():
    if not sys.flags.isolated:
        raise SystemExit('Use the protected Claude launcher.')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
    from src.custody.human_client import initialize
    from src.custody.launch_eligibility import LaunchRefused
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    try:
        controller = initialize(args.config)
        current = controller.guided_status()
        selected = controller.client.call('wallet_launch_check', {
            'token': (current.get('wallet_selection') or {}).get('token'),
            'wallet_address': current.get('selected_wallet'),
        })
        print('Using wallet ' + selected['wallet'])
        print('Paid requests still require verified funds, spending permission and custody approval.')
    except LaunchRefused as error:
        raise SystemExit('Claude launch refused. ' + str(error)) from None
    except Exception:
        raise SystemExit('Claude launch refused. Verify wallet backup, active allowance and usable escrow in the wallet app. A submitted deposit alone is insufficient.') from None


if __name__ == '__main__':
    main()
