"""Installed human-only funding verification; never submits or settles payments."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))


def main():
    from src.custody import verification_probe as probe
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--backend-config', type=Path)
    parser.add_argument('--action', choices=['verify', 'status', 'cancel', 'recover-expiry'], default='verify')
    args = parser.parse_args()
    if args.worker:
        import httpx
        raw = sys.stdin.buffer.read(probe.MAX_BYTES + 1)
        if len(raw) > probe.MAX_BYTES:
            raise ValueError('Oversized diagnostic')
        body = json.loads(raw)
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            if body.get('preflight') is True:
                print(json.dumps({'preflight': probe.check_preflight(body['credentials'], client)}))
            else:
                print(json.dumps(probe.check(body['signed'], body['credentials'], client)))
        return
    if not sys.flags.isolated or not sys.stdin.isatty() or os.geteuid() == 0:
        raise ValueError('Use the installed Python -I in your independent human Terminal, without sudo')
    from src.custody.human_client import initialize
    client = initialize('/Library/MangroveCustody/configuration/policy.json').client
    if args.action != 'verify':
        review = client.call('verification_status', {})
        if args.action in {'cancel', 'recover-expiry'}:
            operation = 'verification_cancel' if args.action == 'cancel' else 'verification_recover'
            review = client.call(operation, {'expected_digest': review['revision']})
        print(json.dumps(review, indent=2))
        print('No submission. Any signed voucher exposure remains held, including after deposit expiry recovery.')
        return
    if args.backend_config is None:
        raise ValueError('--backend-config is required; credentials are read locally and never displayed')
    credentials = probe.load_credentials(args.backend_config)
    if not probe.preflight(credentials):
        print('CDP authentication or Base Sepolia batch support unavailable. No reservation or signature created.')
        return
    review = client.call('verification_prepare', {})
    print('CDP funding verification - Base Sepolia TEST FUNDS ONLY')
    print('Diagnostic request:', review['identifier'])
    print('Wallet:', review['wallet'])
    print('Recipient:', review['receiver'])
    print('Escrow authority:', review['receiver_authorizer'])
    print('Separate channel:', review['channel'])
    print('Deposit: 6 USDC. Funding charge authorization within deposit: 0.000001 USDC.')
    print('Tool charge: 0 USDC. Existing total allowance and original request are unchanged.')
    print('Withdrawal delay:', review['withdraw_delay_seconds'], 'seconds after initiating withdrawal; no automatic return.')
    print('Deposit authorization expires UTC:', datetime.fromtimestamp(review['authorization_deadline'], timezone.utc).isoformat())
    print('This signs REAL payment authority. Only CDP /verify and read-only contract simulation will run.')
    print('No funding or billing is performed. Verification does not revoke signatures or release holds.')
    print('The voucher has no deposit-style expiry; its exposure remains recorded after this check.')
    if review['authorization_expired'] or review['state'] not in {'prepared', 'approved', 'signed'}:
        print('Original diagnostic cannot be renewed here. Inspect --action status; no new signature created.')
        return
    if input('Type APPROVE 6 USDC DEPOSIT AND 0.000001 USDC FUNDING CHARGE FOR VERIFY to continue: ').strip() != 'APPROVE 6 USDC DEPOSIT AND 0.000001 USDC FUNDING CHARGE FOR VERIFY':
        print('Not approved. An unsigned reservation remains; use --action cancel to release only this unsigned diagnostic.')
        return
    signed = client.call('verification_sign', {'expected_digest': review['revision']})
    result = probe.run(signed, credentials)
    # Print only bounded public evidence, even if recording the result subsequently fails.
    print(json.dumps(result, indent=2))
    client.call('verification_record', {'expected_digest': review['revision'], 'result': result})
    print('No transaction submitted and no charge billed. Original request untouched; diagnostic holds retained.')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('Interrupted. Any approvals, signatures and holds are preserved. Use --action status.')
        sys.exit(130)
    except Exception as error:
        from src.custody.verification import VerificationRefused
        if isinstance(error, VerificationRefused):
            print(error.code + ': ' + str(error))
        print('Verification helper refused or unavailable. No automatic retry or replacement. Use --action status; existing holds remain.')
        sys.exit(1)
