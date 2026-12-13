"""Human-only attribution of original funding; never changes spending permission."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))


def main():
    from src.custody.human_client import initialize
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--wallet', required=True)
    parser.add_argument('--channel', required=True)
    parser.add_argument('--transaction', action='append', required=True)
    args = parser.parse_args()
    controller = initialize('/Library/MangroveCustody/configuration/policy.json')
    before = controller.guided_status()
    if before['selected_wallet'] != args.wallet.lower():
        raise ValueError('Select the expected wallet before reconciling its funding')
    result = controller.client.call('guided_reconcile_funding', {
        'channel_id': args.channel.lower(), 'transactions': [t.lower() for t in args.transaction],
        'expected_token': before['wallet_selection']['token']})
    after = controller.guided_status()
    allocation = after['allocation']
    print(json.dumps({'result': result, 'allocation': {k: allocation.get(k) for k in (
        'state', 'total_micro_usd', 'committed_micro_usd', 'exposure_hold_micro_usd',
        'verified_external_funding_micro_usd', 'actual_spent_micro_usd',
        'escrow_allocation_micro_usd', 'accounting_state', 'verified_channel_subtotals')}}, indent=2))


if __name__ == '__main__':
    main()
