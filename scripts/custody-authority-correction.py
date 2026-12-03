"""Independent human terminal entry point; never run on behalf of an agent."""
import json
import os
import subprocess
import sys
from pathlib import Path


def main():
    if not sys.flags.isolated or not sys.stdin.isatty() or os.geteuid() == 0:
        raise ValueError('Use the installed isolated Python in your independent human Terminal, without sudo.')
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'server'))
    from src.custody.human_client import initialize
    controller = initialize('/Library/MangroveCustody/configuration/policy.json')
    client = controller.client
    begun = client.call('authority_begin', {})
    if begun.get('approved'):
        print('Resuming your previously approved authority correction. No deposit is approved.')
        result = client.call('authority_approve', {'expected_digest': begun['review_digest']})
    else:
        response = subprocess.run(['/usr/bin/curl', '--disable', '--fail', '--silent', '--show-error',
            '--proto', '=http,https', '--max-time', '12', '--max-filesize', '4096', '--noproxy', '*', begun['url']],
            check=True, capture_output=True, text=True, timeout=15,
            env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin'})
        review = client.call('authority_review', {'candidate': json.loads(response.stdout)})
        print('Mangrove - correct escrow authority before first funding')
        print('Service:', review['service_origin'])
        print('Network:', 'Base Sepolia (test funds)' if review['chain_id'] == 84532 else 'Base Mainnet')
        print('Wallet:', review['wallet_address'])
        print('Payment recipient (unchanged):', review['pay_to'])
        print('Previous escrow authority:', review['old_authority'])
        print('Verified escrow authority:', review['new_authority'])
        def usdc(value):
            return f'{value // 1_000_000}.{value % 1_000_000:06d}'.rstrip('0').rstrip('.')
        print('Total allowance (unchanged):', usdc(review['total_limit_micro_usd']), 'USDC')
        print('Maximum per payment (unchanged):', usdc(review['max_payment_micro_usd']), 'USDC')
        print('Already used (preserved):', usdc(review['used_micro_usd']), 'USDC')
        print('Original requested deposit (not approved):', usdc(review['funding_micro_usd']), 'USDC')
        print('This approves the corrected authority and renews the same allowance. Deposit approval remains separate.')
        if input('Type CORRECT to approve, or press Enter to cancel: ').strip() != 'CORRECT':
            print('Cancelled. Wallet permissions are unchanged.')
            return
        result = client.call('authority_approve', {'expected_digest': review['review_digest']})
    if result['state'] == 'active':
        print('Authority corrected and allowance synchronized. Return to Wallet approvals to review the original deposit.')
    else:
        print('Correction saved; allowance synchronization is pending. Run this command again to resume the same approval.')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nInterrupted. Existing approvals and wallet state were preserved.')
        sys.exit(130)
    except Exception:  # noqa: BLE001 -- never print provider payloads or private service exceptions
        print('Authority correction could not complete. Existing wallet and request records were preserved.')
        sys.exit(1)
