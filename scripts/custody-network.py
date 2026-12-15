"""Run the installed launcher in an independent human administrator Terminal."""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path('/Library/MangroveCustody')


def main():
    if (sys.platform != 'darwin' or os.geteuid() != 0 or not sys.flags.isolated
            or Path(__file__).resolve() != ROOT / 'app/scripts/custody-network.py'
            or not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ValueError('Use the installed launcher in the enrolled human administrator Terminal')
    sys.path.insert(0, str(ROOT / 'app/server'))
    from src.custody.bootstrap import verify_immutable_runtime
    verify_immutable_runtime()
    sys.path.insert(0, str(ROOT / 'app/scripts'))
    from custody_bootstrap import owned, run
    from custody_network import NetworkMigration, NETWORKS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--network', required=True, choices=NETWORKS)
    args = parser.parse_args()
    migration = NetworkMigration(ROOT, owned, run)
    policy = migration.read(migration.policy_path)
    if os.environ.get('SUDO_UID') != str(policy['human_uid']):
        raise ValueError('Only the enrolled human may request the administrator network switch')

    def confirm(old, new, destination, fresh):
        print('Current network:', old)
        print('Requested network:', new)
        print('Backend:', destination)
        print('Existing wallets, approvals and history remain in their original network profile.')
        if old == 'eip155:84532' and new == 'eip155:8453':
            print('Sepolia will be paused, including any pending approvals, accounting and escrow recovery.')
            print('Its records and funds are not cleared or settled. Mainnet uses a separate wallet profile.')
            print('To recover Sepolia later, resume its profile with a matching local/development backend.')
        if fresh:
            print('The new network profile starts without wallets or spending permissions.')
        if new == 'eip155:8453':
            print('Base Mainnet uses real funds. No spending or deposit is approved by this switch.')
        phrase = 'SWITCH TO ' + args.network.upper()
        if input('Type ' + phrase + ' to continue: ').strip() != phrase:
            raise ValueError('Network switch cancelled')

    migration.apply_network(args.network, confirm=confirm)
    print('Protected network ready:', NETWORKS[args.network][0])
    print('Run normal setup as the enrolled human to start the matching restricted agent and wallet app.')


if __name__ == '__main__':
    try:
        main()
    except (Exception, KeyboardInterrupt):
        raise SystemExit('Network switch did not complete. Check the preceding status. If interrupted, rerun the same network command; do not edit or remove the migration journal.') from None
