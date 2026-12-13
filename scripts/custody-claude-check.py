"""Human-only launch preflight. No wallet operation or spending approval."""
import argparse
import sys
from pathlib import Path


def main():
    if not sys.flags.isolated:
        raise SystemExit('Use the protected Claude launcher.')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
    from src.custody.human_client import initialize
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args()
    try:
        controller = initialize(args.config)
        selected = controller.client.call('wallet_launch_check', {})
        print('Using wallet ' + selected['wallet'])
        print('This is the shared payment wallet for Mangrove Agent.')
    except Exception:
        raise SystemExit('Wallet not ready. Open Wallet overview, complete wallet setup and wait for agent confirmation.') from None


if __name__ == '__main__':
    main()
