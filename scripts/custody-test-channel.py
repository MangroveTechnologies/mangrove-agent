"""Select a separate test channel in the independent human Terminal; never fund it."""
import argparse
import json
import os
import sys
import uuid
from pathlib import Path


def public_selection(snapshot):
    return {key: snapshot.get(key) for key in (
        'selected_wallet', 'chain_id', 'service_origin', 'channel_id', 'channel_salt')}


def select_channel(client, identifier, confirm=input):
    identifier = str(uuid.UUID(identifier))
    before = client.call('guided_status', {})
    if before.get('chain_id') != 84532 or not before.get('selected_wallet'):
        raise ValueError('Select an existing Base Sepolia custody wallet first')
    print('Separate escrow channel - Base Sepolia TEST FUNDS ONLY')
    print(json.dumps(public_selection(before), indent=2))
    print('Selection request:', identifier)
    print('This selects a new channel for future setup. It does not sign or deposit funds.')
    print('Existing escrow, requests, signing history and allowance holds remain intact.')
    print('Funding and any allowance increase require their own separate approvals.')
    if confirm('Type CREATE TEST CHANNEL to select, or press Enter to cancel: ').strip() != 'CREATE TEST CHANNEL':
        print('Cancelled. Channel selection unchanged.')
        return None
    after = client.call('guided_new_channel', {
        'identifier': identifier,
        'expected_wallet': before['selected_wallet'],
        'expected_channel_salt': before.get('channel_salt', '0x' + '00' * 32),
        'expected_service_origin': before['service_origin'],
    })
    print(json.dumps(public_selection(after), indent=2))
    print('Channel selected. No deposit, payment signature, or allowance increase was made.')
    print('Open Wallet approvals to review allowance and funding separately.')
    return after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--action', choices=['status', 'select'], default='status')
    parser.add_argument('--request-id', help='Stable UUID; reuse this value after interruption')
    args = parser.parse_args()
    if not sys.flags.isolated or not sys.stdin.isatty() or os.geteuid() == 0:
        raise ValueError('Use installed Python -I in your independent human Terminal, without sudo')
    if args.action == 'select' and not args.request_id:
        parser.error('--request-id is required for selection; reuse it after interruption')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
    from src.custody.human_client import initialize
    client = initialize('/Library/MangroveCustody/configuration/policy.json').client
    if args.action == 'status':
        print(json.dumps(public_selection(client.call('guided_status', {})), indent=2))
        return
    select_channel(client, args.request_id)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nInterrupted. Inspect status and reuse the same request ID; existing records are retained.')
        sys.exit(130)
    except Exception:
        print('Channel selection could not complete. Inspect status and reuse the same request ID.')
        print('No funding was requested by this command. Existing requests and holds are retained.')
        sys.exit(1)
