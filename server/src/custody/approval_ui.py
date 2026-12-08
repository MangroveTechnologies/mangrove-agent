"""Independent native human approvals, using a separately authenticated desktop.

No HTTP listener, agent approval RPC or shell command is provided.
Clipboard export is an explicit action in the protected human window only. The installed desktop launcher verifies the enrolled human identity;
custody authenticates it on a separate local socket. The legacy direct human
administrator mode still requires initialized custody. A native window is only
a presentation surface; OS identity isolation is the security boundary.
"""
from __future__ import annotations

import json
import queue
import signal
import threading
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from src.custody import runtime
from src.custody.policy import canonical, digest
from src.custody.review_errors import REVIEW_FAILURES
from src.custody.transport import MAX_FRAME, _unique_object

NETWORKS = {'Base Sepolia (test funds)': ('testnet', 84532), 'Base Mainnet (real funds)': ('mainnet', 8453)}


def optional_amount(value):
    """Unavailable balances are never presented as zero."""
    return amount(value) if type(value) is int and value >= 0 else 'Unavailable'


def balance_card_value(balance, key):
    if not balance or balance.get('state') == 'not_checked':
        return 'Not checked'
    if balance.get('state') != 'verified':
        return 'Could not load'
    return optional_amount(balance.get(key))


def wallet_permission_message(selection):
    return {'permission_required': 'Spending permission required · Review Wallet & limits. No new deposit is required to approve permission.',
            'backup_required': 'Wallet backup required · Open Manage wallets.',
            'wallet_not_found': 'Wallet unavailable · Open Manage wallets.',
            'configuration_mismatch': 'Wallet service or network changed · Review Wallet & limits.',
            'limit_reached': 'Spending limit reached · Review Wallet & limits.'}.get(
                selection.get('reason'), 'Wallet setup required · Open Wallet & limits.')


def channel_status_message(snapshot):
    inventory = snapshot.get('channel_inventory') or {}
    if inventory.get('state') != 'verified':
        return ''
    selected = next((c for c in inventory.get('channels', []) if c['channel_id'] == snapshot.get('channel_id')), None)
    if selected and selected.get('can_select'):
        return ''
    return ('Escrow channel requires review · No verified usable channel is selected.'
            if selected and selected.get('state') == 'review' else
            'Escrow is not ready · Checking for usable funds in the background.')


def wallet_setup_status(snapshot):
    state = (snapshot.get('plan') or {}).get('state')
    if state in {None, 'draft', 'ready'} and channel_status_message(snapshot):
        return channel_status_message(snapshot)
    if state in {'permissions_pending', 'funding_requested', 'funding_submitting'}:
        message = {
            'permissions_pending': 'Spending approval is syncing in the background.',
            'funding_requested': 'Preparing your deposit for separate approval.',
            'funding_submitting': 'Your approved deposit is being submitted or confirmed in the background.',
        }[state]
        return 'Pending · ' + message + ' You can open Mangrove Agent now. Paid tools require active permission and available funds.'
    if state == 'funding_finalizing':
        return ('Finalizing · Deposit verified on chain. Paid tools use available credit within your approved limits; '
                'readiness is checked per call. Final confirmation and collection continue in the background.')
    if state == 'funding_review':
        return 'Action needed · Review and approve the exact deposit in Wallet & limits.'
    if state == 'funding_queued':
        return 'Approved · Your deposit is queued for the first paid tool call.'
    if state == 'needs_review':
        return 'Needs attention · Open Wallet & limits to review the original request.'
    if state == 'ready':
        return 'Setup complete · Paid tools remain subject to your allowance and available funds.'
    selection = snapshot.get('wallet_selection') or {}
    if selection.get('state') == 'ready':
        return 'Spending permission active · Paid tools remain subject to your allowance and available funds.'
    if selection.get('state') == 'switching':
        return 'Switching wallet… Waiting for agent confirmation.'
    if selection.get('state') == 'waiting_for_agent':
        return 'Waiting for agent · Your selected wallet has not been confirmed.'
    if selection.get('state') == 'sync_failed':
        return 'Wallet switch not confirmed · Retry wallet sync.'
    if selection.get('state') == 'setup_required':
        return wallet_permission_message(selection)
    return 'Not set up · Configure spending in Wallet & limits.'


def wallet_launch_status(snapshot):
    selection = (snapshot or {}).get('wallet_selection') or {}
    state = selection.get('state')
    wallet = (snapshot or {}).get('selected_wallet')
    if state == 'ready' and wallet and selection.get('wallet') == wallet and selection.get('token'):
        if channel_status_message(snapshot or {}):
            return False, channel_status_message(snapshot)
        return True, 'Using wallet ' + wallet
    if state == 'setup_required' and selection.get('reason'):
        return False, wallet_permission_message(selection)
    return False, {'switching': 'Switching wallet…', 'waiting_for_agent': 'Waiting for agent',
                   'sync_failed': 'Could not confirm wallet switch · Retry wallet sync',
                   'setup_required': 'Wallet setup required · Open Wallet & limits'}.get(
                       state, 'Waiting for wallet verification')


def recovery_feedback(snapshot):
    plan = snapshot.get('plan') or {}
    state = plan.get('state')
    if state == 'needs_review':
        return 'Recovery is still blocked. Read the explanation below; the original request and its amount are unchanged.'
    if state in {'funding_requested', 'funding_submitting'}:
        return ('Recovery requested. Waiting for the restricted agent; no new approval was granted.'
                if snapshot.get('agent_connected') else
                'Recovery saved, but the restricted agent is disconnected. Start it to continue this original request.')
    if state == 'funding_finalizing':
        return 'Your original deposit is included on chain. Final confirmation continues in the background; no new deposit is needed.'
    if state == 'permissions_pending':
        return 'Waiting for the server to acknowledge the original spending approval.'
    if state == 'funding_review':
        return 'The original deposit is ready for separate review below.'
    if state == 'funding_queued':
        return 'The exact deposit is approved for the first paid tool call. Approval alone does not move funds; funding status updates separately.'
    return 'Setup status refreshed. Review the current state before continuing.'


def review_failure_text(code):
    reason = REVIEW_FAILURES.get(code)
    if reason is None:
        return None
    return (reason + '\nDiagnostic: ' + code
            + '\nThe original deposit and existing allowance holds are retained. No replacement or new approval was created.')


def request_locked(plan):
    """Only a draft or completed setup accepts new terms; uncertainty is immutable."""
    return bool(plan) and plan.get('state') not in {'draft', 'ready'}


def allocation_summary(snapshot):
    """Display custody accounting without inferring bills from signing exposure."""
    allocation = snapshot.get('allocation') or {}
    if not allocation:
        return 'Allocation accounting unavailable. Update the protected service before allocating more funds.'
    labels = [
        ('Total approved allowance', 'total_micro_usd'),
        ('Actually spent on tools', 'tool_spent_micro_usd' if 'tool_spent_micro_usd' in allocation else 'actual_spent_micro_usd'),
        ('Funding charges', 'funding_charges_micro_usd'),
        ('Remaining allocated escrow', 'escrow_allocation_micro_usd'),
        ('Pending deposit allocation', 'pending_deposit_micro_usd'),
        ('Direct-payment authorization holds', 'direct_exposure_micro_usd'),
        ('Other authorization holds', 'exposure_hold_micro_usd'),
        ('Allowance not yet allocated', 'unallocated_micro_usd'),
    ]
    partial = allocation.get('verified_channel_subtotals') if allocation.get('actual_spent_micro_usd') is None else None
    subset = {'tool_spent_micro_usd': 'tool_spent_micro_usd',
              'funding_charges_micro_usd': 'funding_charges_micro_usd',
              'escrow_allocation_micro_usd': 'escrow_micro_usd'}
    lines = [label + (' (verified channels only)' if partial and key in subset else '') + ': '
             + optional_amount(partial.get(subset[key]) if partial and key in subset else allocation.get(key))
             for label, key in labels]
    if type(allocation.get('reserved_micro_usd')) is int:
        lines.append('Pending tools within escrow (already included): ' + amount(allocation['reserved_micro_usd']))
    verified = allocation.get('verified_channel_subtotals') or {}
    if verified.get('restricted_escrow_micro_usd'):
        lines.append('Allocated escrow restricted from new paid calls (included above): '
                     + amount(verified['restricted_escrow_micro_usd']))
    if verified.get('review_channel_count'):
        lines.append(str(verified['review_channel_count'])
                     + ' funded channel(s) require review. Their verified balances remain allocated; review does not release holds.')
    awaiting_check = allocation.get('accounting_state') in {'not_checked', 'wallet_mismatch', 'stale'}
    if awaiting_check:
        lines.append('Accounting check: Refresh balance to check this wallet’s escrow and charges. Existing holds stay reserved.')
    if allocation.get('actual_spent_micro_usd') is None and not awaiting_check:
        lines.append('Overall accounting is incomplete. The verified channel figures above are partial totals, not additional spending permission. Other authorization holds remain reserved and are not billed charges.'
                     if partial else 'Verified billing is unavailable; existing commitments remain held.')
        if partial and partial.get('missing_channel_count'):
            lines.append(str(partial['missing_channel_count']) + ' channel(s) with existing commitments have no current verified billing record.')
    if allocation.get('state') == 'overallocated':
        lines.append('Existing commitments exceed this allowance. New commitments are blocked; recover the original operations or review a higher total.')
    if (snapshot.get('accounting_refresh') or {}).get('state') == 'unavailable':
        lines.append('Signed accounting refresh could not be verified. Wallet chain balances are independent; existing commitments remain held.')
    if allocation.get('accounting_state') == 'stale':
        lines.append('Signed accounting has expired. Refresh balance to verify escrow and charges; no Claude session is needed.')
    lines.append('Funding allocates allowance. Tool charges consume that allocation, without counting the deposit twice.')
    return '\n'.join(lines)


def escrow_card(allocation):
    value = allocation.get('escrow_allocation_micro_usd')
    partial = allocation.get('verified_channel_subtotals')
    if value is None and partial:
        return 'Verified escrow (partial)', optional_amount(partial.get('escrow_micro_usd'))
    if value is None and allocation.get('accounting_state') == 'stale':
        return 'Allocated to escrow', 'Refresh to verify'
    return 'Allocated to escrow', optional_amount(value)


def setup_just_completed(previous, current):
    """Navigate once on verified completion, never on an approval alone."""
    before, after = (previous or {}).get('plan') or {}, (current or {}).get('plan') or {}
    return bool(after.get('id') and before.get('id') == after['id']
                and before.get('state') != 'ready' and after.get('state') == 'ready')


def spending_limit_error(snapshot, proposed):
    """Early guidance only; custody revalidates the latest ledger at review."""
    limits = snapshot.get('limits') or {}
    allocation = snapshot.get('allocation') or {}
    amounts = [value for value in (limits.get('used_micro_usd'), allocation.get('committed_micro_usd'))
               if type(value) is int and value >= 0]
    minimum = max([1, *amounts])
    if proposed < minimum:
        return 'Set a total of at least ' + amount(minimum) + ' to cover existing spending and commitments.'
    return ''


def allowance_summary(snapshot, *, include_balances=True):
    limits = snapshot.get('limits') or {}
    numbers = [
        'Current total allowance: ' + optional_amount(limits.get('total_micro_usd')),
        'Previously authorized exposure: ' + optional_amount(limits.get('used_micro_usd')),
        'Remaining signing allowance: ' + optional_amount(limits.get('remaining_micro_usd')),
    ] if include_balances else []
    return '\n'.join([*numbers,
        'Maximum per payment: ' + optional_amount(limits.get('max_payment_micro_usd')) + ' · protected policy setting',
        '', 'Your new total includes previous spending, escrow allocations and pending commitments. Increasing it does not move any funds.',
        allocation_summary(snapshot) if snapshot.get('allocation') else '',
    ])


def funding_summary(snapshot, *, include_balances=True):
    balance = snapshot.get('balance') or {}
    verified = balance.get('state') == 'verified'
    numbers = [
        'Selected wallet balance: ' + optional_amount(balance.get('wallet_micro_usd') if verified else None),
        'Unclaimed escrow on chain: ' + optional_amount(balance.get('escrow_onchain_micro_usd') if verified else None),
    ] if include_balances else []
    return '\n'.join([
        'Wallet: ' + str(snapshot.get('selected_wallet') or 'Not selected'),
        'Network: ' + ('Base Sepolia · test USDC' if snapshot.get('chain_id') == 84532 else 'Base Mainnet · USDC'),
        *(['USDC contract: ' + balance['token_address']] if balance.get('token_address') else []),
        *numbers,
        '', 'Use Refresh balance after adding funds. Use USDC on the network shown above.',
        'Unclaimed escrow is not a promise of available tool credit; pending charges may still use it.',
        'Funding moves USDC into escrow only after your separate approval.',
        'New standalone funding includes a separately disclosed 0.000001 USDC charge within the deposit.',
        'The deposit must fit within your unallocated allowance and all existing custody limits.',
        'Minimum new deposit: 5 USDC. Enter 0 for no new deposit; batch payments require existing escrow credit.',
        '', 'Escrow holds USDC for batch payments. Request unused funds back after outstanding charges settle. '
        'If the service cannot cooperate, initiate and finalize an on-chain withdrawal after the channel waiting period. Returns are not automatic.',
    ])


def guided_review_summary(plan, *, include_next_steps=True):
    terms = plan['summary']
    lines = [
        'Wallet: ' + terms['wallet_address'],
        'Network: ' + ('Base Sepolia (test funds)' if terms['chain_id'] == 84532 else 'Base Mainnet (real funds)'),
        'Service: ' + terms['service_origin'],
        'Allowed recipient: ' + terms['payee'],
        '', '1. Spending permission',
        'New total allowance: ' + amount(terms['total_limit_micro_usd']),
        'Already used: ' + amount(terms['used_micro_usd']),
        'Remaining under this allowance: ' + amount(terms['remaining_micro_usd']),
        'Per-payment safety limit: ' + amount(terms['max_payment_micro_usd']) + ' (unchanged)',
        '', '2. Separate escrow funding',
        'Requested deposit: ' + amount(terms['funding_micro_usd']),
        'Withdrawal waiting period: ' + str(terms['withdraw_delay_seconds']) + ' seconds',
    ]
    if terms.get('funding_mode') == 'standalone_funding' and terms['funding_micro_usd']:
        lines += ['Funding charge: 0.000001 USDC, taken from the deposited allocation after confirmed funding.',
                  'Tool spending remains separate. Exact deposit and charge approval follows allowance approval.']
    if terms.get('channel_salt', '0x' + '00' * 32) != '0x' + '00' * 32:
        lines += ['Separate test channel: ' + terms.get('channel_id', terms['channel_salt']),
                  'Existing channels and their pending payments remain preserved.']
    if terms.get('funding_mode') == 'first_paid_tool' and terms['funding_micro_usd']:
        lines += ['Funding accompanies your first paid tool call after separate deposit approval.',
                  'The tool charge uses this allowance and stays within your per-payment limit.']
    if include_next_steps:
        state = plan.get('state', 'draft')
        if state == 'draft':
            lines += ['', 'Review the allowance first. This does not transfer funds.',
                      'If funding is requested, review and approve the exact deposit separately before submission.']
        elif state == 'permissions_pending':
            lines += ['', 'Your allowance decision is recorded. Waiting for verified server acknowledgment; do not approve it again.']
        elif state in {'funding_requested', 'funding_review', 'funding_queued', 'funding_submitting', 'funding_finalizing', 'needs_review'}:
            lines += ['', 'These are the saved terms. Changing an input cannot change this pending request.',
                      'Recover the original request, or cancel only when custody verifies it has not been approved or signed.']
    lines += ['Previous spending and existing payment checks remain in force.']
    return '\n'.join(lines)


def guided_context_actions(record):
    """Only actionable states get decision controls; displaying never approves."""
    if record.get('state') == 'pending':
        return ('approve', 'reject')
    if record.get('state') == 'approved_pending_sync' and record.get('delivery_status') == 'needs_review':
        return ('retry',)
    return ()


class DesktopVisibility:
    """Hide on close; reveal only new pending work, never approve it."""
    def __init__(self, window, clear_private):
        self.window, self.clear_private = window, clear_private
        self.seen = set()

    def hide(self):
        self.clear_private()
        self.window.withdraw()

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def quit(self):
        self.clear_private()
        self.window.destroy()

    def observe(self, spending, escrow):
        pending = {('spending', item['approval_id'], item['revision']) for item in spending if item['state'] == 'pending'}
        pending |= {('escrow', item['identifier'], item['revision']) for item in escrow if item['state'] == 'pending'}
        new = pending - self.seen
        self.seen = pending
        if new:
            self.show()
        return bool(new)


def parse_amount(value):
    try:
        amount = Decimal(value) * 1_000_000
        if not amount.is_finite() or amount < 0 or amount > 1_000_000_000_000 or amount != amount.to_integral_value():
            raise ValueError
        return int(amount)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError('Enter an exact USDC amount with at most six decimal places') from None


def amount(value: int) -> str:
    """Display exact USDC units without a binary-float conversion."""
    if type(value) is not int or value < 0:
        raise ValueError('Invalid amount')
    whole, fraction = divmod(value, 1_000_000)
    return f'{whole}.{fraction:06d}'.rstrip('0').rstrip('.') + ' USDC'


def enrollment_summary(terms):
    lines = [
        'Wallet: ' + terms['wallet_address'],
        'Network: ' + ('Base Sepolia (test funds)' if terms['chain_id'] == 84532 else 'Base Mainnet (real funds)'),
        'Service: ' + terms['service_origin'],
        'Allowed payment recipient: ' + terms['payee'],
        'Maximum per payment: ' + amount(terms['per_payment_micro_usd']),
        'Total lifetime allowance: ' + amount(terms['total_limit_micro_usd']),
        'Previously authorized: ' + amount(terms['usage_micro_usd']),
        'Remaining allowance: ' + amount(max(0, terms['total_limit_micro_usd'] - terms['usage_micro_usd'])),
        'Payment methods: ' + ', '.join(terms.get('payment_schemes', ['exact'])),
    ]
    escrow = terms.get('escrow_limits')
    if escrow:
        lines += [
            'Escrow receiver authorization wallet: ' + escrow['receiver_authorizer'],
            'Escrow withdrawal waiting period: ' + str(escrow['withdraw_delay_seconds']) + ' seconds',
            'Maximum each escrow deposit: ' + amount(escrow['max_deposit_micro_usd']),
            'Cumulative escrow funding limit: ' + amount(escrow['lifetime_deposit_micro_usd']),
            'Maximum channel allowance: ' + amount(escrow['max_channel_micro_usd']),
        ]
    lines += ['', 'The agent may pay automatically within these approved limits.',
        'Trading, escrow deposits and other recipients are not approved by this action.',
        'Every escrow deposit still needs its own exact human approval; no funds move now.',
        'Spending stays disabled until MangroveAI acknowledges this approval.',
    ]
    return '\n'.join(lines)


def escrow_summary(request):
    args = request['arguments']
    message = args['message']
    config = args['channel_config']
    return '\n'.join([
        'Deposit amount: ' + amount(message['value']),
        *(['Funding charge: 0.000001 USDC within this deposit; billed once after confirmed funding.',
           'Tool charge: 0 USDC. Remaining allocation after funding charge: ' + amount(message['value'] - 1),
           'Cumulative payment authorization: ' + amount(request['funding_charge']['cumulative_micro_usdc'])]
          if 'funding_charge' in request else []),
        'From wallet: ' + args['wallet_address'],
        'Network: ' + {84532: 'Base Sepolia (test funds)', 8453: 'Base Mainnet (real funds)'}.get(args['domain']['chainId'], str(args['domain']['chainId'])),
        'Deposit contract: ' + message['to'],
        'Recipient: ' + str(config.get('receiver', 'Unavailable')),
        'Withdrawal waiting period: ' + (str(config['withdrawDelay'] // 3600) + ' hours (' + str(config['withdrawDelay']) + ' seconds)' if type(config.get('withdrawDelay')) is int else 'Unavailable'),
        'Authorization expires (UTC): ' + time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(message['validBefore'])),
        '', 'This is an exact deposit approval, separate from your spending limit.',
        'After approval, the agent may submit this exact deposit. Your spending allowance is unchanged.',
    ])


@dataclass(frozen=True)
class ReviewedEscrow:
    """Keep precisely the bytes reviewed; never reread a mutable source file."""
    request_json: str
    revision: str


class HumanApprovals:
    def __init__(self, policy, spending, wallets=None, max_wallets=16):
        runtime.require()
        if wallets is None:
            from src.services import wallet_manager
            wallets = wallet_manager
        self.policy, self.spending, self.wallets = policy, spending, wallets
        if type(max_wallets) is not int or max_wallets < 1:
            raise ValueError('Invalid protected wallet count limit')
        self.max_wallets = max_wallets
        self.policy.db.execute('''CREATE TABLE IF NOT EXISTS human_action_events (
            id TEXT PRIMARY KEY, action_id TEXT NOT NULL, at INTEGER NOT NULL,
            action TEXT NOT NULL, outcome TEXT NOT NULL, public_details TEXT NOT NULL)''')
        self.policy.db.commit()

    def require_role(self):
        runtime.require()

    def enrollment_review(self, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).review(wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def enrollment_approve(self, review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd):
        runtime.require()
        from src.custody.wallet_enrollment import Enrollment
        return Enrollment(self.policy).approve(review_digest, wallet_address, per_payment_micro_usd, total_limit_micro_usd)

    def _event(self, action_id, action, outcome, details):
        runtime.require()
        self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                               (str(uuid.uuid4()), action_id, int(time.time()), action, outcome, canonical(details)))
        self.policy.db.commit()

    def list_wallets(self):
        runtime.require()
        return self.wallets.list_wallets()

    def create_wallet(self, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_create', 'approved', details)
        result = self.wallets.create_wallet(**details)
        self._event(action_id, 'wallet_create', 'completed', {**details, 'address': result.address})
        return result.address

    def import_wallet(self, secret, network_name):
        runtime.require()
        if len(self.list_wallets()) >= self.max_wallets:
            raise ValueError('Custody wallet creation limit reached')
        network, chain_id = NETWORKS[network_name]
        action_id = str(uuid.uuid4())
        details = {'chain': 'evm', 'network': network, 'chain_id': chain_id}
        self._event(action_id, 'wallet_import', 'approved', details)
        # A one-use token exists only within this custody process. Neither it
        # nor the secret is put into an event, widget diagnostic or API reply.
        token = self.wallets.stash_external_secret(secret)
        result = self.wallets.import_wallet(token, **details)
        self._event(action_id, 'wallet_import', 'completed', {**details, 'address': result.address})
        return result.address

    def backup_secret(self, address):
        runtime.require()
        action_id = str(uuid.uuid4())
        self._event(action_id, 'wallet_backup', 'display_approved', {'address': address})
        return self.wallets.reveal_wallet_secret(address).secret

    def confirm_backup(self, address):
        runtime.require()
        result = self.wallets.confirm_backup(address)
        self._event(str(uuid.uuid4()), 'wallet_backup', 'confirmed', {'address': result.address})
        return True

    def load_escrow(self, path: Path) -> ReviewedEscrow:
        runtime.require()
        with path.open('rb') as stream:
            data = stream.read(MAX_FRAME + 1)
        if len(data) > MAX_FRAME:
            raise ValueError('Escrow request exceeds the size limit')
        request = json.loads(data, object_pairs_hook=_unique_object)
        self._validate_escrow(request)
        return ReviewedEscrow(canonical(request), digest(request))

    @staticmethod
    def _validate_escrow(request):
        from src.custody.batch import validate_escrow_request
        validate_escrow_request(request)

    def approve_escrow(self, reviewed: ReviewedEscrow):
        runtime.require()
        request = json.loads(reviewed.request_json)
        if digest(request) != reviewed.revision:
            raise ValueError('Escrow terms changed')
        self._validate_escrow(request)
        from src.custody.batch import validate_funding_charge
        validate_funding_charge(self.policy, request)
        # Existing signer still checks independent policy, nonce, exact terms,
        # backup, limits and approval age before releasing a deposit signature.
        with self.policy.db:
            self.policy.db.execute('INSERT OR REPLACE INTO approvals VALUES(?,?)',
                                   (digest({'operation': request['operation'], 'arguments': request['arguments']}), int(time.time())))
            self.policy.db.execute('INSERT INTO human_action_events VALUES(?,?,?,?,?,?)',
                                   (str(uuid.uuid4()), str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-escrow:' + reviewed.revision)), int(time.time()), 'escrow_deposit',
                                    'approved', canonical({'request_digest': reviewed.revision, **({'funding_charge': request['funding_charge']} if 'funding_charge' in request else {})})))
        return reviewed.revision


def spending_summary(record):
    request = record['request']
    current = record.get('current_total_limit_micro_usd')
    used = record.get('current_usage_micro_usd', request['usage_micro_usd'])
    lines = [f"Request: {request['approval_id']}", f"State: {record['state']}",
             f"Wallet: {request['wallet_address']}", f"Chain: {request['chain_id']}",
             f"MangroveAI: {request['service_origin']}"]
    if current is not None:
        lines.append('Current total allowance: ' + amount(current))
    lines += ['Proposed total allowance: ' + amount(request['total_limit_micro_usd']),
              'Already authorized: ' + amount(used),
              'Remaining under proposed allowance: ' + amount(max(0, request['total_limit_micro_usd'] - used)),
              'Per-payment limit (unchanged): ' + amount(request['max_payment_micro_usd']),
              'Review/activation deadline (UTC): ' + time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(request['expires_at'])),
              'Previous policy revision: ' + request['previous_revision'],
              'Request revision: ' + record['revision'], '',
              'This changes the total allowance. Previously authorized spending remains counted.',
              'No wallet is created, no escrow is funded, and no budget period is reset.',
              'A higher allowance takes effect only after MangroveAI acknowledges the same approval.',
              'Existing protected wallet/network/recipient rules remain in force.']
    if record.get('delivery_status') == 'needs_review':
        lines += ['', 'Server synchronization needs human review. The previous allowance remains active.',
                  'Use Retry original synchronization after resolving the connection or configuration issue.']
    elif record.get('delivery_status') == 'retry_pending':
        lines += ['', 'Custody is retrying this original approved receipt automatically. The previous allowance remains active.']
    return '\n'.join(lines)


def confirm_review(parent, title, summary, *, details=None, approve_label='Approve'):
    """Bounded human confirmation: scrolling content, always-visible decisions.

    Escape/window-close cancel, and initial keyboard focus is on Cancel. There
    is no default Enter-to-approve shortcut. This function never sends an RPC.
    """
    import tkinter as tk
    from tkinter import ttk

    dialog = tk.Toplevel(parent)
    dialog.withdraw()
    dialog.title(title)
    dialog.transient(parent)
    width = min(720, max(320, parent.winfo_screenwidth() - 80))
    height = min(600, max(280, parent.winfo_screenheight() - 120))
    x = max(0, min(parent.winfo_rootx() + 30, parent.winfo_screenwidth() - width - 20))
    y = max(25, min(parent.winfo_rooty() + 30, parent.winfo_screenheight() - height - 60))
    dialog.geometry(f'{width}x{height}+{x}+{y}')
    dialog.minsize(min(400, width), min(300, height))
    dialog.maxsize(parent.winfo_screenwidth(), max(280, parent.winfo_screenheight() - 80))
    dialog.columnconfigure(0, weight=1)
    dialog.rowconfigure(1, weight=1)
    ttk.Label(dialog, text=title, font=('TkDefaultFont', 15, 'bold'), padding=12).grid(row=0, column=0, sticky='w')
    pages = ttk.Notebook(dialog)
    pages.grid(row=1, column=0, sticky='nsew', padx=12)
    for label, text in [('Summary', summary), *([('Technical details', details)] if details else [])]:
        page = ttk.Frame(pages)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(0, weight=1)
        box = tk.Text(page, wrap='word', width=1, height=1, padx=10, pady=10, exportselection=False)
        scrollbar = ttk.Scrollbar(page, orient='vertical', command=box.yview)
        box.configure(yscrollcommand=scrollbar.set)
        box.insert('1.0', text)
        box.configure(state='disabled')
        box.grid(row=0, column=0, sticky='nsew')
        scrollbar.grid(row=0, column=1, sticky='ns')
        pages.add(page, text=label)
    decision = [False]
    def finish(approved=False):
        decision[0] = approved
        dialog.destroy()
    footer = ttk.Frame(dialog, padding=12)
    footer.grid(row=2, column=0, sticky='ew')
    cancel = ttk.Button(footer, text='Cancel', command=finish)
    cancel.pack(side='left')
    ttk.Button(footer, text=approve_label, style='Primary.TButton', command=lambda: finish(True)).pack(side='right')
    dialog.protocol('WM_DELETE_WINDOW', finish)
    dialog.bind('<Escape>', lambda _event: finish())
    dialog.deiconify()
    dialog.wait_visibility()
    dialog.grab_set()
    cancel.focus_set()
    parent.wait_window(dialog)
    return decision[0]


def open_secret_dialog(root, secret, address, private_closers, *, private_key=False):
    """Human-only reveal/copy surface; no secrets in logs, status or agent APIs."""
    import tkinter as tk
    from tkinter import ttk

    phrase = not private_key and ' ' in secret.strip()
    label = 'Recovery phrase' if phrase else 'Private key'
    dialog = tk.Toplevel(root)
    dialog.title('View ' + label.lower())
    dialog.geometry('620x390')
    dialog.minsize(420, 320)
    dialog.transient(root)
    dialog.grab_set()
    dialog.columnconfigure(0, weight=1)
    dialog.rowconfigure(2, weight=1)
    ttk.Label(dialog, text=label, font=('TkDefaultFont', 16, 'bold'), padding=12).grid(row=0, column=0, sticky='w')
    ttk.Label(dialog, text=address, wraplength=380, padding=(12, 0)).grid(row=1, column=0, sticky='w')
    box = tk.Text(dialog, height=4, width=1, wrap='word', exportselection=False, padx=12, pady=12)
    box.grid(row=2, column=0, sticky='nsew', padx=12, pady=12)
    value = [secret]
    copied = [None]
    revealed = [False]
    closed = [False]
    clipboard_timer = [None]
    info = tk.StringVar(value='Keep this private. Copying exposes it to other clipboard applications.')
    ttk.Label(dialog, textvariable=info, wraplength=380, padding=12).grid(row=3, column=0, sticky='w')
    buttons = ttk.Frame(dialog, padding=12)
    buttons.grid(row=4, column=0, sticky='ew')

    def paint():
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', value[0] if revealed[0] else (' '.join('xxxx' for _ in value[0].split()) if phrase else 'x' * 48))
        box.configure(state='disabled')

    def clear_clipboard():
        if copied[0] is not None:
            try:
                # Do not erase clipboard contents the human replaced elsewhere.
                if root.clipboard_get() == copied[0]:
                    root.clipboard_clear()
            except tk.TclError:
                pass
            copied[0] = None
        clipboard_timer[0] = None

    def copy():
        try:
            root.clipboard_clear()
            root.clipboard_append(value[0])
            copied[0] = value[0]
            if clipboard_timer[0] is not None:
                root.after_cancel(clipboard_timer[0])
            clipboard_timer[0] = root.after(30000, clear_clipboard)
            info.set('Copied. Cleared after 30 seconds or when closed, if unchanged.')
        except tk.TclError:
            info.set('Clipboard unavailable. Nothing was copied.')

    def toggle():
        revealed[0] = not revealed[0]
        reveal.configure(text='Hide' if revealed[0] else 'Show')
        paint()

    def close():
        if closed[0]:
            return
        closed[0] = True
        copy_timer = clipboard_timer[0]
        clear_clipboard()
        for timer in (copy_timer, expiry):
            if timer is not None:
                root.after_cancel(timer)
        value[0] = ''
        box.configure(state='normal')
        box.delete('1.0', 'end')
        if close in private_closers:
            private_closers.remove(close)
        dialog.destroy()

    reveal = ttk.Button(buttons, text='Show', command=toggle)
    reveal.pack(side='left')
    ttk.Button(buttons, text='Copy ' + label.lower(), command=copy).pack(side='left', padx=8)
    ttk.Button(buttons, text='Close', command=close).pack(side='right')
    for event in ('<<Copy>>', '<Control-c>', '<Command-c>'):
        box.bind(event, lambda _event: 'break')
    dialog.bind('<Escape>', lambda _event: close())
    dialog.protocol('WM_DELETE_WINDOW', close)
    private_closers.append(close)
    expiry = root.after(60000, close)
    paint()
    reveal.focus_set()
    return dialog


def open_screen(controller):
    """Open only after OS checks; missing native display fails closed."""
    controller.require_role()
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
        root = tk.Tk()
    except (ImportError, RuntimeError) as error:
        raise RuntimeError('A supported independent native desktop session is required.') from error
    except Exception as error:
        # TclError can contain display paths; callers must not echo internals.
        raise RuntimeError('A supported independent native desktop session is required.') from error
    from src.custody.theme import install
    style = install(root)
    # Tcl timers survive widget destruction unless explicitly cancelled. A
    # later Tk interpreter in the same process can otherwise dispatch stale
    # Python command names. Cancel only this window's interpreter timers.
    def cancel_callbacks(event=None):
        if event is not None and event.widget is not root:
            return
        for identifier in root.tk.splitlist(root.tk.call('after', 'info')):
            root.after_cancel(identifier)
    root.bind('<Destroy>', cancel_callbacks, add='+')
    root.title('Mangrove - Wallet approvals')
    root.geometry('1040x680')
    root.minsize(760, 540)
    root.columnconfigure(0, weight=1)
    root.rowconfigure(1, weight=1)

    def note(parent, **kwargs):
        label = ttk.Label(parent, wraplength=680, **kwargs)
        def resize(event):
            if event.widget is root:
                width = max(240, event.width - 96)
                if int(label.cget('wraplength')) != width:
                    label.configure(wraplength=width)
        root.bind('<Configure>', resize, add='+')
        return label

    heading = ttk.Frame(root, padding=(24, 12))
    heading.grid(row=0, column=0, sticky='ew')
    brand = tk.PhotoImage(file=str(Path(__file__).with_name('brand-icon.png')))
    brand = brand.subsample(max(1, brand.width() // 36))
    ttk.Label(heading, image=brand).pack(side='left', padx=(0, 8))
    ttk.Label(heading, text='Mangrove', font=('TkDefaultFont', 18, 'bold')).pack(side='left')
    network_badge = tk.StringVar(value='Network not loaded')
    ttk.Label(heading, textvariable=network_badge, style='Muted.TLabel', padding=(12, 0)).pack(side='left')
    status = tk.StringVar(value='Protected custody · Approval required for changes.')
    note(root, textvariable=status, padding=12).grid(row=2, column=0, sticky='ew')
    style.layout('WalletShell.TNotebook.Tab', [])
    tabs = ttk.Notebook(root, style='WalletShell.TNotebook')
    tabs.grid(row=1, column=0, sticky='nsew', padx=24, pady=(8, 16))
    private_closers = []
    private_epoch = [0]
    visibility = None
    audit_menu = None
    previous_wake_handler = None
    if getattr(controller, 'desktop_remote', False):
        def clear_private():
            private_epoch[0] += 1
            for close in list(private_closers):
                close()
        visibility = DesktopVisibility(root, clear_private)
        def wake(_signal, _frame):
            try:
                root.after(0, visibility.show)
            except tk.TclError:
                pass  # The window has already been destroyed; no action is approved.
        previous_wake_handler = signal.signal(signal.SIGUSR1, wake)
        root.protocol('WM_DELETE_WINDOW', visibility.hide)
        menu = tk.Menu(root)
        application_menu = tk.Menu(menu, tearoff=False)
        application_menu.add_command(label='Show approvals', command=visibility.show)
        application_menu.add_command(label='Hide window', command=visibility.hide)
        application_menu.add_separator()
        application_menu.add_command(label='Quit approval notifications', command=visibility.quit)
        menu.add_cascade(label='Wallet approvals', menu=application_menu)
        audit_menu = tk.Menu(menu, tearoff=False)
        audit_menu.add_command(label='Retry approval-history sync', state='disabled',
                              command=lambda: task(controller.audit_retry, lambda _result: None, 'Syncing saved approval history.'))
        menu.add_cascade(label='Activity', menu=audit_menu)
        root.configure(menu=menu)
        import sys
        if sys.platform == 'darwin':
            root.createcommand('::tk::mac::Quit', visibility.quit)
            root.createcommand('::tk::mac::ReopenApplication', visibility.show)

    def perform(action, completed='Action completed.', *, uncertain_wallet=False):
        try:
            result = action()
        except Exception:
            # Neither wallet secrets nor arbitrary network error bodies reach UI/logs.
            status.set('Wallet action did not return a confirmed result. Check the wallet list after it reloads before trying again; it may already have completed. No automatic retry was made.'
                       if uncertain_wallet else 'Action refused or incomplete. Refresh its original request before retrying; no automatic retry was made.')
            messagebox.showerror('Action not completed', status.get(), parent=root)
            return None
        status.set(completed)
        return result

    wallet_results = queue.Queue(maxsize=1)
    def wallet_task(work, completed, *, private=False):
        if wallet_mutation_busy[0] or guide['busy']:
            return
        wallet_mutation_busy[0] = True
        guide['generation'] += 1
        for button in wallet_action_buttons.values():
            button.configure(state='disabled')
        status.set('Waiting for protected custody…')
        epoch = private_epoch[0]
        def run():
            try:
                result = work()
                wallet_results.put((completed, result, False, private, epoch))
            except Exception:
                wallet_results.put((completed, None, True, private, epoch))
        threading.Thread(target=run, daemon=True).start()

    def complete_wallet():
        try:
            completed, result, failed, private, epoch = wallet_results.get_nowait()
        except queue.Empty:
            root.after(50, complete_wallet)
            return
        wallet_mutation_busy[0] = False
        for button in wallet_action_buttons.values():
            button.configure(state='normal')
        if failed:
            status.set('Wallet action did not return a confirmed result. Check the wallet list before trying again; it may already have completed. No automatic retry was made.')
        elif not private or (epoch == private_epoch[0] and root.winfo_viewable()):
            try:
                completed(result)
            except Exception:
                status.set('Wallet result could not be displayed. Check its original state before trying again.')
        else:
            status.set('Private display cancelled because the window was hidden.')
        # In particular, never display a delayed private result after hiding.
        del result
        root.after(50, complete_wallet)
    root.after(50, complete_wallet)

    def wallet_updated(result):
        address, entries = result
        refresh_wallets(entries)
        if address and wallet_list.exists(address):
            wallet_list.selection_set(address)
        status.set('Wallet saved. Spending approval remains separate.')

    def text_panel(parent, row):
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky='nsew', pady=8)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        box = tk.Text(frame, wrap='word', height=1, width=1, padx=12, pady=10, exportselection=False)
        box.grid(row=0, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=box.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        box.configure(state='disabled', yscrollcommand=scrollbar.set)
        return box

    def request_list(parent, row, **kwargs):
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky='nsew', pady=8)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        tree = ttk.Treeview(frame, **kwargs)
        tree.grid(row=0, column=0, sticky='nsew')
        scrollbar = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        def scroll_state(first, last):
            scrollbar.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scrollbar.grid_remove()
            else:
                scrollbar.grid()
        tree.configure(yscrollcommand=scroll_state)
        return tree

    def action_button(frame, index, **kwargs):
        column = index % 2
        frame.columnconfigure(column, weight=1)
        button = ttk.Button(frame, **kwargs)
        button.grid(row=index // 2, column=column, sticky='ew', padx=3, pady=3)
        return button

    compact_views = {}

    def details_dialog(title, value):
        dialog = tk.Toplevel(root)
        dialog.title(title)
        dialog.geometry('680x480')
        dialog.minsize(440, 320)
        dialog.columnconfigure(0, weight=1)
        dialog.rowconfigure(0, weight=1)
        details = text_panel(dialog, 0)
        show_text(details, value)
        ttk.Button(dialog, text='Close', command=dialog.destroy).grid(row=1, column=0, pady=10)
        dialog.bind('<Escape>', lambda _event: dialog.destroy())
        dialog.transient(root)

    def wrap_field(event):
        widget = event.widget
        width = max(120, event.width)
        if int(widget.cget('wraplength')) != width:
            widget.configure(wraplength=width)

    def make_compact(box, kind):
        parent = box.master.master
        row = int(box.master.grid_info()['row'])
        box.master.grid_remove()
        frame = ttk.Frame(parent, padding=(0, 8))
        frame.grid(row=row, column=0, sticky='new')
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        # Scroll compact rows on small screens; actions remain outside this region.
        canvas = tk.Canvas(frame, highlightthickness=0, borderwidth=0,
                           background=style.lookup('TFrame', 'background') or root.cget('background'))
        canvas.grid(row=0, column=0, sticky='nsew')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=canvas.yview)
        scroll.grid(row=0, column=1, sticky='ns')
        def scroll_state(first, last):
            scroll.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                scroll.grid_remove()
            else:
                scroll.grid()
        canvas.configure(yscrollcommand=scroll_state)
        rows = ttk.Frame(canvas, padding=8)
        window = canvas.create_window(0, 0, window=rows, anchor='nw')
        rows.columnconfigure(0, weight=1)
        def fit_rows(_event=None):
            canvas.configure(scrollregion=canvas.bbox('all'))
            # Content determines height on large windows; on small ones reserve
            # room for every form/footer control and scroll only the summary.
            other_height = sum(w.winfo_reqheight() + 12 for w in parent.grid_slaves()
                               if w is not frame and w.winfo_manager() == 'grid'
                               and int(w.grid_info().get('row', -1)) != row)
            available = max(60, parent.winfo_height() - other_height - 80)
            height = min(rows.winfo_reqheight(), available)
            if int(canvas.cget('height')) != height:
                canvas.configure(height=height)
        rows.bind('<Configure>', fit_rows)
        parent.bind('<Configure>', fit_rows, add='+')
        canvas.bind('<Configure>', lambda event: canvas.itemconfigure(window, width=event.width))
        ttk.Button(frame, text='View details', style='Link.TButton', command=lambda: details_dialog('Wallet details', box.get('1.0', 'end-1c'))).grid(row=1, column=0, sticky='w', pady=(8, 0))
        compact_views[box] = (rows, kind)

    def scroll_compact(event):
        widget = event.widget
        while widget is not None:
            if isinstance(widget, tk.Canvas):
                first, last = widget.yview()
                if last - first >= 1:
                    return
                delta = getattr(event, 'delta', 0)
                if getattr(event, 'num', None) in (4, 5):
                    units = -1 if event.num == 4 else 1
                elif delta:
                    units = -int(delta) if root.tk.call('tk', 'windowingsystem') == 'aqua' else -int(delta / 120) or (-1 if delta > 0 else 1)
                else:
                    return
                widget.yview_scroll(units, 'units')
                return 'break'
            widget = getattr(widget, 'master', None)
    root.bind('<MouseWheel>', scroll_compact, add='+')
    root.bind('<Button-4>', scroll_compact, add='+')
    root.bind('<Button-5>', scroll_compact, add='+')

    def update_compact(box, value):
        rows, kind = compact_views[box]
        for child in rows.winfo_children():
            child.destroy()
        from src.custody.presentation import grouped_sections
        warnings, groups = grouped_sections(value, kind)
        position = 0
        for label, text in warnings:
            banner = ttk.Frame(rows, padding=(12, 8), style='Warning.TFrame')
            banner.grid(row=position, column=0, sticky='ew', pady=(0, 10))
            banner.columnconfigure(0, weight=1)
            field = ttk.Label(banner, text=label + ' · ' + text, style='Warning.TLabel', wraplength=600)
            field.grid(sticky='ew')
            field.bind('<Configure>', wrap_field)
            position += 1
        for title, items in groups:
            card = ttk.Frame(rows, padding=(16, 12), style='Card.TFrame')
            card.grid(row=position, column=0, sticky='ew', pady=(0, 12))
            card.columnconfigure(1, weight=1)
            ttk.Label(card, text=title, style='CardTitle.TLabel').grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 8))
            for index, (label, text) in enumerate(items, 1):
                ttk.Label(card, text=label, style='CardMuted.TLabel').grid(row=index, column=0, sticky='nw', padx=(0, 24), pady=5)
                field = ttk.Label(card, text=text, style='Card.TLabel', wraplength=500, justify='left')
                field.grid(row=index, column=1, sticky='ew', pady=5)
                field.bind('<Configure>', wrap_field)
            position += 1

    def show_text(box, value):
        if box.get('1.0', 'end-1c') == value:
            return
        position = box.yview()[0]
        box.configure(state='normal')
        box.delete('1.0', 'end')
        box.insert('1.0', value)
        box.configure(state='disabled')
        box.yview_moveto(position)
        if box in compact_views:
            update_compact(box, value)

    wallet_tab = ttk.Frame(tabs, padding=12)
    tabs.add(wallet_tab, text='Manage wallets')
    wallet_tab.columnconfigure(0, weight=1)
    wallet_tab.rowconfigure(3, weight=1)
    network = tk.StringVar(value='')
    wallet_toolbar = ttk.Frame(wallet_tab)
    wallet_toolbar.grid(row=0, column=0, sticky='ew')
    wallet_toolbar.columnconfigure(0, weight=1)
    ttk.Label(wallet_toolbar, text='Manage wallets', font=('TkDefaultFont', 16, 'bold')).grid(row=0, column=0, sticky='w')
    ttk.Button(wallet_toolbar, text='Back to setup', command=lambda: tabs.select(payments_tab)).grid(row=0, column=1, sticky='e')
    wallet_list = request_list(wallet_tab, 1, columns=('network', 'backup'), show='tree headings', height=4)
    wallet_list.heading('#0', text='Wallet address')
    wallet_list.heading('network', text='Network')
    wallet_list.heading('backup', text='Backup')
    wallet_list.column('#0', width=360, minwidth=160)
    wallet_list.column('network', width=100, minwidth=80)
    wallet_list.column('backup', width=100, minwidth=80)

    wallet_cache = []
    wallets_loaded = [False]
    wallet_empty = ttk.Label(wallet_tab, text="No wallets yet. Create a wallet or import an existing one.", style="Muted.TLabel", padding=16)
    wallet_empty.grid(row=1, column=0, sticky="ew")
    wallet_list.master.grid_remove()
    wallet_refresh_hooks = []
    def refresh_wallets(entries=None):
        if entries is None:
            entries = controller.list_wallets()
        selected = wallet_list.selection()
        wallet_cache[:] = entries
        wallets_loaded[0] = True
        if entries:
            wallet_empty.grid_remove()
            wallet_list.master.grid()
        else:
            wallet_list.master.grid_remove()
            wallet_empty.grid()
        wallet_list.configure(height=max(1, min(3, len(entries))))
        wallet_list.delete(*wallet_list.get_children())
        for item in entries:
            wallet_list.insert('', 'end', iid=item.address, text=item.address,
                               values=(item.network, 'Confirmed' if item.backup_confirmed_at else 'Required'))
        if selected and wallet_list.exists(selected[0]):
            wallet_list.selection_set(selected[0])
        elif len(entries) == 1:
            wallet_list.selection_set(entries[0].address)
        for hook in wallet_refresh_hooks:
            hook()

    def selected_wallet():
        selected = wallet_list.selection()
        if len(selected) != 1:
            raise ValueError('Select one wallet')
        return selected[0]

    def create_wallet():
        target_network = network.get()
        if target_network not in NETWORKS:
            status.set('The configured network is not available. Reconnect custody before creating a wallet.')
            return
        if messagebox.askyesno('Create wallet', f'Create a new wallet on {target_network}?\n\nNo spending or escrow funding is approved.', parent=root):
            def create():
                address = controller.create_wallet(target_network)
                return address, controller.list_wallets()
            wallet_task(create, wallet_updated)

    def import_wallet():
        target_network = network.get()
        if target_network not in NETWORKS:
            status.set('The configured network is not available. Reconnect custody before importing a wallet.')
            return
        dialog = tk.Toplevel(root)
        dialog.title('Import a wallet - private human input')
        dialog.configure(background=style.lookup('TFrame', 'background'))
        dialog.minsize(620, 300)
        dialog.transient(root)
        dialog.grab_set()
        body = ttk.Frame(dialog, padding=24)
        body.pack(fill='both', expand=True)
        ttk.Label(body, text='Import wallet', style='CardTitle.TLabel', background=style.lookup('TFrame', 'background')).pack(anchor='w')
        ttk.Label(body, text=target_network, style='Muted.TLabel').pack(anchor='w', pady=(6, 16))
        ttk.Label(body, text='Recovery phrase or private key').pack(anchor='w')
        secret_row = ttk.Frame(body)
        secret_row.pack(fill='x', pady=(6, 8))
        entry = ttk.Entry(secret_row, show='*', width=48, exportselection=False)
        entry.pack(side='left', fill='x', expand=True)
        def toggle_import():
            hidden = bool(entry.cget('show'))
            entry.configure(show='' if hidden else '*')
            reveal_import.configure(text='Hide' if hidden else 'Show')
        reveal_import = ttk.Button(secret_row, text='Show', width=6, command=toggle_import)
        reveal_import.pack(side='right', padx=(8, 0))
        ttk.Label(body, text='Enter it here only. Never paste it into chat.', style='Muted.TLabel').pack(anchor='w')
        backed_up = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text='I have saved a secure backup outside the agent.', variable=backed_up).pack(anchor='w', pady=(18, 16))
        def close_import():
            entry.delete(0, 'end')
            dialog.destroy()
            private_closers.remove(close_import)
        private_closers.append(close_import)
        dialog.protocol('WM_DELETE_WINDOW', close_import)
        dialog.bind('<Escape>', lambda _event: close_import())
        actions = ttk.Frame(body)
        actions.pack(fill='x', pady=(8, 0))

        def submit():
            if not backed_up.get() or not messagebox.askyesno('Approve import', 'Import this wallet on ' + target_network + '?\nNo spending permission is granted.', parent=dialog):
                return
            secret = entry.get()
            close_import()
            def import_secret(value=secret):
                address = controller.import_wallet(value, target_network)
                return address, controller.list_wallets()
            wallet_task(import_secret, wallet_updated)
            del secret
        import_button = ttk.Button(actions, text='Import wallet', style='Primary.TButton', command=submit, state='disabled')
        import_button.pack(side='right')
        ttk.Button(actions, text='Cancel', command=close_import).pack(side='right', padx=(0, 8))
        def import_ready(*_):
            import_button.configure(state='normal' if backed_up.get() and entry.get().strip() else 'disabled')
        backed_up.trace_add('write', import_ready)
        entry.bind('<KeyRelease>', import_ready)
        entry.focus_set()

    def backup_wallet():
        address = perform(selected_wallet, 'Select a wallet to review its backup.')
        if not address:
            return
        title = 'View recovery phrase'
        if not messagebox.askyesno(title, 'Access the private backup for:\n' + address
                + '\n\nAnyone with this information can control the wallet.', parent=root):
            return
        def read_backup():
            secret = controller.backup_secret(address)
            return secret
        def show_backup(secret):
            open_secret_dialog(root, secret, address, private_closers)
            status.set('Private backup opened in the human window.')
        wallet_task(read_backup, show_backup, private=True)

    def confirm_backup():
        address = perform(selected_wallet, 'Backup confirmation is separate from displaying it.')
        if address and messagebox.askyesno('Confirm independent backup', 'Have you securely saved the backup for:\n' + address + '\n\noutside the agent?', parent=root):
            def confirm():
                controller.confirm_backup(address)
                return address, controller.list_wallets()
            wallet_task(confirm, wallet_updated)

    wallet_actions = ttk.Frame(wallet_tab)
    wallet_actions.grid(row=2, column=0, sticky='ew')
    wallet_actions.columnconfigure(0, weight=1, uniform='wallet_actions')
    wallet_actions.columnconfigure(1, weight=1, uniform='wallet_actions')
    add_wallet_group = ttk.Frame(wallet_actions, padding=(0, 10))
    ttk.Label(add_wallet_group, text='Add a wallet', style='Muted.TLabel').grid(row=0, column=0, sticky='w', pady=(0, 6))
    add_wallet_group.grid(row=0, column=0, sticky='new', padx=(0, 8))
    backup_group = ttk.Frame(wallet_actions, padding=(0, 10))
    ttk.Label(backup_group, text='Backup & recovery', style='Muted.TLabel').grid(row=0, column=0, sticky='w', pady=(0, 6))
    backup_group.grid(row=0, column=1, sticky='new', padx=(8, 0))
    wallet_mutation_busy = [False]
    wallet_action_buttons = {}
    for index, (label, action) in enumerate([('Create wallet', create_wallet), ('Import wallet', import_wallet),
                          ('View recovery phrase', backup_wallet), ('Confirm backup', confirm_backup)]):
        mutation = label in {'Create wallet', 'Import wallet'}
        command = action
        target = add_wallet_group if mutation else backup_group
        target.columnconfigure(0, weight=1)
        button = ttk.Button(target, text=label, style='Action.TButton', command=command)
        button.grid(row=index + 1 if mutation else index - 1, column=0, sticky='ew', pady=3)
        wallet_action_buttons[label] = button
    def contextual_wallet_actions(_event=None):
        selected = wallet_list.selection()
        wallet = next((item for item in wallet_cache if selected and item.address == selected[0]), None)
        if wallet is None:
            backup_group.grid_remove()
        else:
            backup_group.grid()
        for label, visible in [('View recovery phrase', wallet is not None),
                               ('Confirm backup', wallet is not None and not wallet.backup_confirmed_at)]:
            if visible:
                wallet_action_buttons[label].grid()
            else:
                wallet_action_buttons[label].grid_remove()
    wallet_list.bind('<<TreeviewSelect>>', contextual_wallet_actions)
    wallet_refresh_hooks.append(contextual_wallet_actions)
    contextual_wallet_actions()

    payments_tab = ttk.Frame(tabs)
    tabs.add(payments_tab, text='Payments')
    payments_tab.columnconfigure(0, weight=1)
    payments_tab.rowconfigure(1, weight=1)
    setup_toolbar = ttk.Frame(payments_tab, padding=(16, 8))
    setup_toolbar.grid(row=0, column=0, sticky='ew')
    step_buttons = {}
    for key, label in [('wallet', '1 Wallet'), ('allowance', '2 Spending limit'), ('funding', '3 Funding'), ('review', '4 Review')]:
        button = ttk.Button(setup_toolbar, text=label, style='Nav.TButton', command=lambda target=key: set_stage(target))
        button.pack(side='left', padx=(0, 3))
        step_buttons[key] = button
    ttk.Button(setup_toolbar, text='Manage wallets', command=lambda: tabs.select(wallet_tab)).pack(side='right')
    tabs.select(payments_tab)
    steps = ttk.Notebook(payments_tab, style='WalletShell.TNotebook')
    steps.grid(row=1, column=0, sticky='nsew')
    step_pages = {}
    for key, label in [('wallet', '1  Wallet'), ('allowance', '2  Spending limit'),
                       ('funding', '3  Funding'), ('review', '4  Review')]:
        page = ttk.Frame(steps)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(0, weight=1)
        steps.add(page, text=label)
        step_pages[key] = page
    content = ttk.Frame(payments_tab, padding=(12, 8, 12, 8))
    content.columnconfigure(0, weight=1)
    content.rowconfigure(6, weight=1)
    step_title = tk.StringVar(value='Choose a wallet')
    note(content, textvariable=step_title, style='Title.TLabel').grid(row=0, column=0, sticky='ew', pady=(0, 8))
    metrics = ttk.Frame(content)
    metrics.grid(row=1, column=0, sticky='ew', pady=(0, 12))
    metric_values, metric_labels = [], []
    for index in range(3):
        metrics.columnconfigure(index, weight=1, uniform='metric')
        card = ttk.Frame(metrics, padding=8, style='Card.TFrame')
        card.grid(row=0, column=index, sticky='nsew', padx=(0, 8) if index < 2 else 0)
        label, value = tk.StringVar(), tk.StringVar()
        ttk.Label(card, textvariable=label, style='CardMuted.TLabel').pack(anchor='w')
        ttk.Label(card, textvariable=value, style='Metric.TLabel').pack(anchor='w', pady=(6, 0))
        metric_labels.append(label)
        metric_values.append(value)
    form = ttk.Frame(content)
    form.grid(row=2, column=0, sticky='ew')
    form.columnconfigure(1, weight=1)
    wallet_choice = tk.StringVar()
    total_choice = tk.StringVar(value='10')
    funding_choice = tk.StringVar(value='0')
    from src.custody.wallet_picker import WalletPicker
    wallet_picker = WalletPicker(form, textvariable=wallet_choice, width=48)
    input_label = ttk.Label(form)
    amount_entry = ttk.Entry(form, width=18)
    limit_hint = ttk.Label(form, text='Permission to spend. No money moves.', wraplength=700)
    manage_button = ttk.Button(form, text='Manage wallets', command=lambda: tabs.select(wallet_tab))
    funding_mode = tk.StringVar(value='existing')
    funding_options = ttk.Frame(form)
    def choose_funding_mode():
        if funding_mode.get() == 'existing':
            funding_choice.set('0')
        elif funding_choice.get() in {'', '0'}:
            funding_choice.set('5')
        render_guide()
    ttk.Radiobutton(funding_options, text='Use existing escrow', variable=funding_mode,
                    value='existing', command=choose_funding_mode).pack(side='left', padx=(0, 20))
    ttk.Radiobutton(funding_options, text='Add funds', variable=funding_mode,
                    value='deposit', command=choose_funding_mode).pack(side='left')
    balance_refresh_button = ttk.Button(content, text='Refresh balance',
        command=lambda: task(controller.guided_balance, apply_snapshot, 'Checking wallet and escrow balances.'))
    guide_details = text_panel(content, 3)
    guide_details.configure(font=('TkDefaultFont', 12), borderwidth=0, highlightthickness=0,
                            background=style.lookup('TFrame', 'background') or root.cget('background'),
                            foreground=style.lookup('TLabel', 'foreground') or 'black')
    make_compact(guide_details, 'setup')
    notice = ttk.Frame(content)
    notice.grid(row=4, column=0, sticky='ew')
    notice.columnconfigure(0, weight=1)
    notice_text = tk.StringVar()
    note(notice, textvariable=notice_text).grid(row=0, column=0, sticky='ew')
    footer = ttk.Frame(content, padding=(0, 8, 0, 0))
    footer.grid(row=5, column=0, sticky='ew')
    footer.columnconfigure(1, weight=1)
    back_button = ttk.Button(footer, style='Link.TButton')
    primary_button = ttk.Button(footer, style='Primary.TButton')
    alternate_button = ttk.Button(footer)
    back_button.grid(row=0, column=0, sticky='w', pady=3)
    primary_button.grid(row=0, column=2, sticky='e', pady=3)
    alternate_button.grid(row=0, column=1, sticky='e', padx=8, pady=3)
    pending_button = ttk.Button(notice, text='Review pending request')
    guide = {'stage': 'wallet', 'snapshot': None, 'pending': None, 'busy': False,
             'generation': 0, 'pending_spending': [], 'pending_escrow': []}
    progress_indicator = ttk.Progressbar(footer, mode='indeterminate', length=70)
    jobs = queue.Queue()
    guided_available = callable(getattr(controller, 'guided_status', None))

    def tooltip(widget, text):
        popup = [None]
        def close(_event=None):
            if popup[0] is not None:
                popup[0].destroy()
                popup[0] = None
        def show(_event=None):
            close()
            window = tk.Toplevel(root)
            popup[0] = window
            window.wm_overrideredirect(True)
            window.geometry('+%d+%d' % (widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height()))
            ttk.Label(window, text=text, wraplength=300, padding=10, relief='solid').pack()
        widget.bind('<Enter>', show)
        widget.bind('<Leave>', close)
        widget.bind('<FocusIn>', show)
        widget.bind('<FocusOut>', close)
        widget.configure(command=show)
        private_closers.append(close)

    field_help = ttk.Button(form, text='ⓘ', width=2, style='Link.TButton')
    field_help.grid(row=0, column=2, padx=8)
    tooltip(field_help, 'Allowance is a lifetime spending cap, including prior usage. A deposit moves funds separately. '
            'Maximum per payment is enforced by protected custody policy; this screen cannot change that policy.')

    def open_history():
        existing = history_window[0]
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        window = tk.Toplevel(root)
        history_window[0] = window
        window.title('Mangrove - Approval history')
        window.geometry('760x500')
        window.minsize(580, 360)
        window.transient(root)
        window.columnconfigure(0, weight=1)
        window.rowconfigure(1, weight=1)
        bar = ttk.Frame(window, padding=12)
        bar.grid(row=0, column=0, sticky='ew')
        ttk.Label(bar, text='Approval history', font=('TkDefaultFont', 16, 'bold')).pack(side='left')
        def close():
            window.grab_release()
            window.destroy()
            history_window[0] = None
        ttk.Button(bar, text='Close ×', command=close).pack(side='right')
        if hasattr(controller, 'audit_retry'):
            ttk.Button(bar, text='Retry sync', command=lambda: task(controller.audit_retry, lambda _result: None, 'Syncing saved approval history.')).pack(side='right', padx=8)
        window.protocol('WM_DELETE_WINDOW', close)
        window.bind('<Escape>', lambda _event: close())
        window.grab_set()
        tree = request_list(window, 1, columns=('kind', 'amount', 'state'), show='headings')
        for key, title in [('kind', 'Action'), ('amount', 'Amount (USDC)'), ('state', 'Status')]:
            tree.heading(key, text=title)
            tree.column(key, width=170, stretch=True)
        detail = tk.StringVar(value='Loading saved approvals…')
        ttk.Label(window, textvariable=detail, wraplength=690, padding=12).grid(row=2, column=0, sticky='ew')
        records = {}
        selected = (guide['snapshot'] or {}).get('selected_wallet', '')
        def loaded(result):
            if not window.winfo_exists():
                return
            spending, escrow = result
            for kind, entries in [('Allowance', spending), ('Funding', escrow)]:
                for entry in entries:
                    terms = entry.get('request') or {}
                    args = terms if kind == 'Allowance' else terms.get('arguments', {})
                    if str(args.get('wallet_address', '')).lower() != str(selected).lower():
                        continue
                    value = terms.get('total_limit_micro_usd') if kind == 'Allowance' else (args.get('message') or {}).get('value')
                    identifier = entry.get('approval_id') or entry.get('identifier')
                    state = entry.get('state', 'Unknown').replace('_', ' ')
                    plan = (guide['snapshot'] or {}).get('plan') or {}
                    transaction = None
                    if kind == 'Funding':
                        if state == 'approved':
                            state = 'Approved · confirmation not verified'
                        if plan.get('deposit_id') == identifier:
                            transaction = plan.get('transaction')
                            if plan.get('state') == 'ready' and transaction:
                                state = 'Confirmed on chain'
                            elif plan.get('state') == 'funding_finalizing':
                                state = 'Included on chain · finalizing'
                            elif plan.get('state') == 'funding_submitting':
                                state = 'Submission / confirmation pending'
                    key = tree.insert('', 'end', values=(kind, optional_amount(value), state))
                    records[key] = (identifier, state, transaction)
            detail.set('Latest 100 records per category for this wallet. Funding approval alone does not confirm a deposit.' if records else 'No saved approval records for this wallet.')
        def selected_record(_event):
            if tree.selection():
                identifier, state, transaction = records[tree.selection()[0]]
                detail.set('Request: ' + str(identifier) + '\nStatus: ' + state
                           + ('\nTransaction: ' + str(transaction) if transaction else ''))
        tree.bind('<<TreeviewSelect>>', selected_record)
        task(lambda: (controller.spending.list_requests(), controller.list_escrow_requests()), loaded, 'Loading approval history…')

    history_window = [None]
    ttk.Button(heading, text='History', style='Nav.TButton', command=open_history).pack(side='right')
    dashboard = ttk.Frame(tabs, padding=16)
    tabs.add(dashboard, text='Wallet overview')
    dashboard.columnconfigure(0, weight=1)
    dashboard.rowconfigure(3, weight=1)
    dash_bar = ttk.Frame(dashboard)
    dash_bar.grid(row=0, column=0, sticky='ew')
    ttk.Label(dash_bar, text='Wallet overview', font=('TkDefaultFont', 18, 'bold')).pack(side='left')
    def manage_settings():
        tabs.select(payments_tab)
        overview_button.configure(style='Nav.TButton')
        settings_button.configure(style='Selected.Nav.TButton')
        plan = (guide['snapshot'] or {}).get('plan') or {}
        set_stage('review' if plan.get('state') not in {None, 'draft', 'ready'} else 'wallet')
    settings_button = ttk.Button(heading, text='Wallet & limits', style='Selected.Nav.TButton', command=manage_settings)
    settings_button.pack(side='right', padx=4)
    dashboard_settings = ttk.Button(dash_bar, text='Manage wallet & limits', command=manage_settings)
    dashboard_settings.pack(side='right')
    channel_window = [None]
    def choose_channel():
        snapshot = guide['snapshot'] or {}
        if guide['busy'] or request_locked(snapshot.get('plan')):
            return
        if channel_window[0] is not None and channel_window[0].winfo_exists():
            channel_window[0].lift()
            return
        inventory = snapshot.get('channel_inventory') or {}
        if inventory.get('state') != 'verified':
            task(controller.guided_balance, lambda result: (apply_snapshot(result),
                 choose_channel() if (result.get('channel_inventory') or {}).get('state') == 'verified'
                 else status.set('Could not verify escrow channels. Refresh balance to retry.')),
                 'Verifying existing escrow channels…')
            return
        window = tk.Toplevel(root)
        channel_window[0] = window
        window.title('Choose escrow channel')
        window.geometry('760x380')
        window.transient(root)
        frame = ttk.Frame(window, padding=16)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(frame, text='Select existing escrow. No money moves.').grid(row=0, column=0, sticky='w', pady=(0, 12))
        tree = ttk.Treeview(frame, columns=('channel', 'credit', 'state'), show='headings', selectmode='browse', height=8)
        for name, title, width in [('channel', 'Channel', 300), ('credit', 'Unspent USDC', 140), ('state', 'Status', 140)]:
            tree.heading(name, text=title)
            tree.column(name, width=width, minwidth=80)
        tree.grid(row=1, column=0, sticky='nsew')
        scroll = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        scroll.grid(row=1, column=1, sticky='ns')
        tree.configure(yscrollcommand=scroll.set)
        records = {c['channel_id']: c for c in inventory.get('channels', [])}
        for key, item in records.items():
            tree.insert('', 'end', iid=key, values=(key[:12] + '…' + key[-8:],
                amount(item['available_micro_usd']), 'Ready' if item['can_select'] else str(item['state']).replace('_', ' ').title()))
        def select_existing():
            if not tree.selection():
                return
            key = tree.selection()[0]
            item = records[key]
            if not item['can_select']:
                return
            token = (snapshot.get('wallet_selection') or {}).get('token')
            details = ('Wallet: ' + snapshot['selected_wallet'] + '\nChannel: ' + key
                       + '\nAvailable: ' + amount(item['available_micro_usd'])
                       + '\nNo deposit or spending-limit change. Existing holds remain reserved.')
            if not confirm_review(window, 'Use existing escrow', details, approve_label='Use this channel'):
                return
            window.destroy()
            channel_window[0] = None
            task(lambda: controller.guided_select_channel(str(uuid.uuid4()), key, token), apply_snapshot,
                 'Switching escrow channel. Waiting for agent confirmation…')
        select_button = ttk.Button(frame, text='Use this channel', command=select_existing, state='disabled')
        select_button.grid(row=2, column=0, sticky='e', pady=(12, 0))
        tree.bind('<<TreeviewSelect>>', lambda _: select_button.configure(state='normal'
                  if tree.selection() and records[tree.selection()[0]]['can_select'] else 'disabled'))
    channel_button = ttk.Button(dash_bar, text='Escrow channels', command=choose_channel)
    dash_identity = ttk.Frame(dashboard)
    dash_identity.grid(row=1, column=0, sticky='ew', pady=8)
    dash_identity.columnconfigure(0, weight=1)
    wallet_identity = tk.StringVar()
    wallet_progress = tk.StringVar()
    overview_picker = WalletPicker(dash_identity, textvariable=wallet_choice, width=48)
    overview_picker.grid(row=0, column=0, sticky='ew')
    wallet_status_box = ttk.Frame(dash_identity, style='Card.TFrame', padding=12)
    wallet_status_box.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(8, 0))
    ttk.Label(wallet_status_box, textvariable=wallet_progress, style='CardMuted.TLabel', wraplength=760).pack(anchor='w')
    dashboard_refresh = ttk.Button(dash_identity, text='Refresh balance', command=lambda: task(controller.guided_balance, apply_snapshot, 'Checking balances…'))
    dashboard_refresh.grid(row=0, column=1, sticky='e', padx=(12, 0))
    dash_metrics = ttk.Frame(dashboard)
    dash_metrics.grid(row=2, column=0, sticky='ew', pady=8)
    dash_values = []
    dash_titles = []
    dash_notes = []
    for index, (title, explanation) in enumerate([
            ('Wallet balance', 'USDC in the selected wallet. Refresh manually after a transfer.'),
            ('Funds in escrow', 'On-chain unclaimed balance for the current channel. Tool credit is checked before each request; this is not a spendable-credit guarantee.'),
            ('Unallocated permission', 'Permission not already spent, allocated or held. This is not a wallet balance.')]):
        dash_metrics.columnconfigure(index, weight=1, uniform='dash')
        card = ttk.Frame(dash_metrics, padding=16, style='Card.TFrame')
        card.grid(row=0, column=index, sticky='nsew', padx=4)
        row = ttk.Frame(card, style='Surface.TFrame')
        row.pack(fill='x')
        card_title = tk.StringVar(value=title)
        dash_titles.append(card_title)
        ttk.Label(row, textvariable=card_title, style='CardMuted.TLabel').pack(side='left')
        help_button = ttk.Button(row, text='ⓘ', width=2, style='CardHelp.TButton')
        help_button.pack(side='right')
        tooltip(help_button, explanation)
        value = tk.StringVar(value='Not checked')
        dash_values.append(value)
        ttk.Label(card, textvariable=value, style='Metric.TLabel').pack(anchor='w', pady=(6, 0))
        note = tk.StringVar(value=['Outside escrow', 'Tool credit checked per request', 'Permission, not wallet funds'][index])
        dash_notes.append(note)
        ttk.Label(card, textvariable=note, style='CardMuted.TLabel').pack(anchor='w', pady=(6, 0))
    dashboard_details = text_panel(dashboard, 3)
    dashboard_details.configure(font=('TkDefaultFont', 12), borderwidth=0, highlightthickness=0,
                                background=style.lookup('TFrame', 'background') or root.cget('background'))
    make_compact(dashboard_details, 'overview')
    dashboard_summary = compact_views[dashboard_details][0].master.master
    empty_overview = ttk.Frame(dashboard)
    empty_overview.grid(row=1, column=0, rowspan=3, sticky='nsew')
    empty_overview.columnconfigure(0, weight=1)
    empty_overview.rowconfigure(0, weight=1)
    empty_overview.rowconfigure(4, weight=1)
    empty_title = tk.StringVar(value='Loading wallets…')
    empty_description = tk.StringVar(value='')
    ttk.Label(empty_overview, textvariable=empty_title, style='Title.TLabel').grid(row=1, column=0, pady=(0, 10))
    ttk.Label(empty_overview, textvariable=empty_description, style='Muted.TLabel').grid(row=2, column=0, pady=(0, 18))
    empty_manage = ttk.Button(empty_overview, text='Manage wallets', style='Primary.TButton', command=lambda: tabs.select(wallet_tab))
    empty_manage.grid(row=3, column=0)
    claude_button = None
    selection_retry_button = None
    launch_status = tk.StringVar()
    def render_dashboard():
        snapshot = guide['snapshot'] or {}
        can_launch, launch_message = wallet_launch_status(snapshot)
        if guide.get('connection_failed'):
            can_launch, launch_message = False, 'Waiting for custody connection'
        launch_status.set(launch_message)
        if claude_button is not None:
            claude_button.configure(state='normal' if can_launch and not guide['busy'] else 'disabled')
        if selection_retry_button is not None:
            if (snapshot.get('wallet_selection') or {}).get('state') == 'sync_failed':
                selection_retry_button.pack(side='right', padx=8)
                selection_retry_button.configure(state='disabled' if guide['busy'] else 'normal')
            else:
                selection_retry_button.pack_forget()
        limits, balance = snapshot.get('limits') or {}, snapshot.get('balance') or {}
        plan = snapshot.get('plan') or {}
        has_wallet = bool(snapshot.get('selected_wallet'))
        if has_wallet and callable(getattr(controller, 'guided_select_channel', None)):
            channel_button.pack(side='right', padx=8)
            channel_button.configure(state='disabled' if guide['busy'] or request_locked(snapshot.get('plan')) else 'normal')
        else:
            channel_button.pack_forget()
        for widget in (dash_metrics, dashboard_summary):
            widget.grid() if has_wallet else widget.grid_remove()
        dash_identity.grid() if has_wallet or wallet_cache else dash_identity.grid_remove()
        wallet_status_box.grid() if has_wallet else wallet_status_box.grid_remove()
        dashboard_refresh.configure(state='normal' if has_wallet and not guide['busy'] else 'disabled')
        if not has_wallet:
            dashboard_settings.pack_forget()
            empty_overview.grid(row=2, rowspan=2) if wallet_cache else empty_overview.grid(row=1, rowspan=3)
            empty_title.set('Loading wallets…' if not wallets_loaded[0] else 'No wallets yet' if not wallet_cache else 'Choose your payment wallet')
            empty_description.set('' if not wallets_loaded[0] else 'Create a wallet or import one to get started.' if not wallet_cache else 'Select a wallet above to see its balances and limits.')
            empty_manage.configure(state='normal' if wallets_loaded[0] else 'disabled',
                                   text='Manage wallets' if not wallet_cache else 'Select wallet',
                                   command=(lambda: tabs.select(wallet_tab)) if not wallet_cache else manage_settings)
            return
        empty_overview.grid_remove()
        dashboard_settings.pack(side='right')
        verified = balance.get('state') == 'verified'
        wallet = snapshot.get('selected_wallet') or 'No wallet selected'
        wallet_identity.set('Wallet · ' + wallet)
        wallet_progress.set(wallet_setup_status(snapshot))
        entry = next((item for item in wallet_cache if item.address.lower() == wallet.lower()), None)
        dash_values[0].set(balance_card_value(balance, 'wallet_micro_usd'))
        allocation = snapshot.get('allocation') or {}
        dash_titles[1].set('Funds in escrow')
        dash_values[1].set(balance_card_value(balance, 'escrow_onchain_micro_usd'))
        dash_notes[0].set('Outside escrow' if verified else 'Select Refresh balance to check')
        dash_notes[1].set('Tool credit checked per request' if verified else 'Select Refresh balance to check')
        dash_values[2].set(optional_amount(allocation.get('unallocated_micro_usd')))
        lines = ['Wallet: ' + wallet,
                 'Network: ' + ('Base Sepolia · test funds' if snapshot.get('chain_id') == 84532 else 'Base Mainnet'),
                 'Service: ' + str(snapshot.get('service_origin') or 'Unavailable'),
                 'Backup: ' + ('Confirmed' if entry and entry.backup_confirmed_at else 'Needs confirmation'), '',
                 'Available tool credit: checked by MangroveAI before paid requests', '',
                 allocation_summary(snapshot), '',
                 'Previously authorized signing exposure: ' + optional_amount(limits.get('used_micro_usd')),
                 'Maximum per payment: ' + optional_amount(limits.get('max_payment_micro_usd')), '',
                 'Setup: ' + str(plan.get('state') or 'Not completed').replace('_', ' ')]
        if plan.get('state') == 'ready':
            lines.append('Funding skipped — batch payments still need existing escrow credit.' if plan['summary']['funding_micro_usd'] == 0
                         else 'The approved deposit was confirmed on chain. Refresh to check current balances.')
        if plan.get('transaction'):
            lines.append('Deposit transaction: ' + str(plan['transaction']))
        if balance.get('checked_at'):
            lines.append('Balances checked: ' + time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(balance['checked_at'])))
        lines += ['', 'Unused escrow can be returned through a cooperative refund after outstanding charges settle. '
                  'Alternatively, initiate and finalize a withdrawal after the channel waiting period. Returns are not automatic.']
        show_text(dashboard_details, '\n'.join(lines))
    def show_dashboard():
        render_dashboard()
        tabs.select(dashboard)
        overview_button.configure(style='Selected.Nav.TButton')
        settings_button.configure(style='Nav.TButton')

    overview_button = ttk.Button(heading, text='Wallet overview', style='Nav.TButton', command=show_dashboard)
    overview_button.pack(side='right', padx=(0, 4))

    def open_claude():
        snapshot = guide['snapshot'] or {}
        if guide['busy'] or guide.get('connection_failed') or not wallet_launch_status(snapshot)[0]:
            return
        selection = snapshot['wallet_selection']
        def opened(_):
            render_guide()
            status.set('Continue in Terminal. Enter the restricted account password; sign in to Claude if prompted.')
        task(lambda: controller.open_claude(selection['token'], selection['wallet']), opened,
             'Opening Claude with the selected wallet…')

    if callable(getattr(controller, 'open_claude', None)):
        launch_row = ttk.Frame(dashboard)
        launch_row.grid(row=4, column=0, sticky='ew', pady=8)
        ttk.Label(launch_row, textvariable=launch_status, style='Muted.TLabel', wraplength=500).pack(side='left', fill='x', expand=True)
        claude_button = ttk.Button(launch_row, text='Open Claude', command=open_claude, state='disabled')
        claude_button.pack(side='right')
        if callable(getattr(controller, 'guided_selection_retry', None)):
            def retry_selection():
                token = ((guide['snapshot'] or {}).get('wallet_selection') or {}).get('token')
                task(lambda: controller.guided_selection_retry(token), apply_snapshot, 'Retrying wallet synchronization…')
            selection_retry_button = ttk.Button(launch_row, text='Retry wallet sync', command=retry_selection)

    def wallet_options():
        chain = (guide['snapshot'] or {}).get('chain_id')
        labels = [item.address + ' - ' + item.network + (' - backup required' if not item.backup_confirmed_at else '')
                  for item in wallet_cache if getattr(item, 'chain', 'evm') == 'evm'
                  and (chain is None or getattr(item, 'chain_id', chain) == chain)]
        enabled = bool(labels) and not guide['busy'] and not request_locked((guide['snapshot'] or {}).get('plan'))
        for picker in (wallet_picker, overview_picker):
            picker.configure(values=labels, state='normal' if enabled else 'disabled')
        selected = (guide['snapshot'] or {}).get('selected_wallet')
        match = next((label for label in labels if label.split(' - ', 1)[0].lower() == str(selected).lower()), None)
        wallet_choice.set(match or ('Select a wallet' if labels else 'No wallets yet — create or import one'))
    wallet_refresh_hooks.append(wallet_options)

    def action(label, callback, enabled=True):
        primary_button.configure(text=('Approving…' if 'Approv' in label else 'Working…') if guide['busy'] else label, command=callback, state='normal' if enabled and not guide['busy'] else 'disabled')
        primary_button.grid()

    def back(label, callback):
        if request_locked((guide['snapshot'] or {}).get('plan')):
            back_button.grid_remove()
            return
        else:
            label = 'Back'
        back_button.configure(text=label, command=callback, state='disabled' if guide['busy'] else 'normal')
        back_button.grid()

    def set_stage(stage):
        if request_locked((guide['snapshot'] or {}).get('plan')):
            stage = 'review'
        if stage != guide['stage']:
            guide_details.yview_moveto(0)
        guide['stage'] = stage
        guide['pending'] = None
        render_guide()

    def task(function, completed, label):
        if guide['busy'] or wallet_mutation_busy[0]:
            return
        guide['busy'] = True
        guide['generation'] += 1
        wallet_options()
        status.set(label)
        render_dashboard()
        render_guide()
        progress_indicator.grid(row=0, column=1, sticky='w', padx=8)
        progress_indicator.start(12)
        def run():
            try:
                jobs.put((completed, function(), None))
            except Exception as error:
                from src.custody.plan_errors import display
                public = display(error)
                # Never reflect secret-bearing exceptions or provider payloads.
                jobs.put((completed, None, public or 'The action did not return a confirmed result. Its original request is preserved; check the updated status before trying again.'))
        threading.Thread(target=run, daemon=True).start()

    def apply_snapshot(snapshot, stage=None):
        completed = setup_just_completed(guide['snapshot'], snapshot)
        previous_state = ((guide['snapshot'] or {}).get('plan') or {}).get('state')
        old_wallet = (guide['snapshot'] or {}).get('selected_wallet')
        first = guide['snapshot'] is None
        guide['snapshot'] = snapshot
        network.set(next((name for name, (_, chain) in NETWORKS.items() if chain == snapshot.get('chain_id')), ''))
        network_badge.set({84532: 'Base Sepolia · testnet', 8453: 'Base · mainnet'}.get(snapshot.get('chain_id'), 'Network not verified'))
        selected = snapshot.get('selected_wallet')
        if first or selected != old_wallet:
            current = (snapshot.get('limits') or {}).get('total_micro_usd')
            total_choice.set(amount(current).split(' ')[0] if type(current) is int and current > 0 else '10')
            funding_choice.set('0')
        wallet_options()
        plan = snapshot.get('plan')
        if request_locked(plan):
            # Never leave an editable-looking amount different from durable terms.
            total_choice.set(amount(plan['summary']['total_limit_micro_usd']).split(' ')[0])
            funding_choice.set(amount(plan['summary']['funding_micro_usd']).split(' ')[0])
        if stage:
            if stage != guide['stage']:
                guide_details.yview_moveto(0)
            guide['stage'] = stage
            guide['pending'] = None
        elif guide['pending'] is None and plan and (first or guide['stage'] in {'review', 'ready'}):
            guide['stage'] = 'ready' if plan['state'] == 'ready' else 'review'
        render_dashboard()
        render_guide()
        state = (plan or {}).get('state')
        background_started = state in {'permissions_pending', 'funding_submitting', 'funding_finalizing', 'funding_queued'} and state != previous_state
        if (completed or background_started) and guide['pending'] is None:
            show_dashboard()

    def choose_wallet():
        address = wallet_choice.get().split(' - ', 1)[0]
        item = next((item for item in wallet_cache if item.address.lower() == address.lower()), None)
        if not item:
            status.set('Choose a wallet, or create/import one first.')
            return
        if not item.backup_confirmed_at:
            status.set('Save and confirm this wallet backup before enabling payments.')
            wallet_list.selection_set(item.address)
            tabs.select(wallet_tab)
            return
        task(lambda: controller.guided_select(address), lambda result: apply_snapshot(result, 'allowance'),
             'Selecting this wallet for the payment guide. No payment is authorized.')

    def wallet_selected(_event):
        address = wallet_choice.get().split(' - ', 1)[0]
        snapshot = guide['snapshot'] or {}
        if guide['busy'] or request_locked(snapshot.get('plan')):
            wallet_options()
            return
        if str(snapshot.get('selected_wallet')).lower() == address.lower():
            return
        if not any(item.address.lower() == address.lower() for item in wallet_cache):
            wallet_options()
            return
        # Both screens use custody's durable selection. Existing permission is
        # never transferred to a different wallet and balance is invalidated.
        task(lambda: controller.guided_select(address), lambda result: apply_snapshot(result, 'wallet'),
             'Selecting wallet. No spending or deposit is approved.')

    def choose_allowance(add_funds=False):
        try:
            proposed = parse_amount(total_choice.get())
            error = spending_limit_error(guide['snapshot'] or {}, proposed)
        except ValueError:
            error = 'Enter a total spending limit in USDC, with up to six decimal places.'
        if error:
            limit_hint.configure(text=error)
            status.set(error)
            amount_entry.focus_set()
            return
        if not add_funds:
            funding_mode.set('existing')
            funding_choice.set('0')
            prepare_review()
            return
        funding_mode.set('deposit')
        if funding_choice.get() in {'', '0'}:
            funding_choice.set('5')
        task(controller.guided_balance, lambda result: apply_snapshot(result, 'funding'),
             'Checking balances. No money moves.')

    def prepare_review():
        existing = (guide['snapshot'] or {}).get('plan') or {}
        if request_locked(existing):
            set_stage('review')
            status.set('The saved ' + amount(existing['summary']['funding_micro_usd'])
                       + ' request is still in progress. No edited amount has been saved.')
            return
        try:
            total, funding = parse_amount(total_choice.get()), parse_amount(funding_choice.get())
        except ValueError:
            status.set('Enter exact nonnegative USDC amounts with at most six decimal places.')
            return
        balance = ((guide['snapshot'] or {}).get('balance') or {})
        if funding and funding < 5_000_000:
            status.set('Enter at least 5 USDC to fund escrow, or 0 to skip funding.')
            return
        if funding and (balance.get('state') != 'verified' or type(balance.get('wallet_micro_usd')) is not int):
            status.set('Wallet balance is unavailable. Use Refresh balance to check it again, or enter 0 to skip funding.')
            return
        if funding > (balance.get('wallet_micro_usd') or 0):
            status.set('The deposit exceeds this wallet balance. Enter a smaller amount, or 0 to skip funding.')
            return
        task(lambda: controller.guided_plan(total, funding), lambda result: apply_snapshot(result, 'review'),
             'Preparing your review. This does not approve spending or transfer funds.')

    def approve_plan():
        plan = (guide['snapshot'] or {}).get('plan')
        if not plan or plan['state'] != 'draft':
            return
        current = ((guide['snapshot'] or {}).get('limits') or {}).get('total_micro_usd')
        unchanged = current == plan['summary']['total_limit_micro_usd']
        if unchanged and plan['summary']['funding_micro_usd'] == 0:
            identifier, revision = plan['id'], plan['review_digest']
            task(lambda: controller.guided_approve(identifier, revision), apply_snapshot, 'Setup complete. No new funding requested.')
            return
        title = 'Review deposit' if unchanged else 'Approve spending permission'
        explanation = ('The allowance is unchanged. Continue to prepare funding for separate review?\n\n' if unchanged else '') + guided_review_summary(plan)
        if confirm_review(root, title, explanation, approve_label='Continue' if unchanged else 'Approve spending limit'):
            identifier, revision = plan['id'], plan['review_digest']
            task(lambda: controller.guided_approve(identifier, revision), apply_snapshot,
                 'Recording your spending approval. Any deposit still needs its own separate approval.')

    def skip_funding():
        funding_mode.set('existing')
        funding_choice.set('0')
        prepare_review()

    def approve_plan_funding():
        plan = (guide['snapshot'] or {}).get('plan')
        request = plan.get('funding_request') if plan else None
        if not request or request['state'] != 'pending':
            return
        exact = escrow_summary(request['request'])
        if plan['summary'].get('funding_mode') == 'first_paid_tool':
            exact += ('\n\nThis deposit will accompany the first paid tool call. '
                      'The tool price must fit your existing payment limits. '
                      'This approval does not run a tool or move funds immediately.')
        identifier, revision = request['identifier'], request['revision']
        if confirm_review(root, 'Approve this exact deposit', exact,
                          details=json.dumps(request['request'], indent=2, sort_keys=True, ensure_ascii=True),
                          approve_label='Approve ' + amount(request['request']['arguments']['message']['value'])):
            def approve_and_status():
                controller.approve_escrow_request(identifier, revision)
                return controller.guided_status()
            task(approve_and_status, apply_snapshot,
                 'Exact funding approval recorded. The original request and spending limits remain in force.')

    def decline_plan_funding():
        plan = (guide['snapshot'] or {}).get('plan')
        request = plan.get('funding_request') if plan else None
        if not request or request['state'] != 'pending':
            return
        if messagebox.askyesno('Decline funding', 'Decline this exact deposit? No funds will be submitted through this request.', parent=root):
            identifier, revision = request['identifier'], request['revision']
            def decline_and_status():
                controller.reject_escrow_request(identifier, revision)
                return controller.guided_status()
            task(decline_and_status, apply_snapshot, 'Recording the funding decision. The allowance approval remains separate.')

    def show_pending(kind, record):
        guide['pending'] = (kind, record)
        guide['stage'] = 'request'
        tabs.select(payments_tab)
        if kind == 'spending':
            task(lambda: controller.spending.review(record['approval_id']),
                 lambda full: finish_pending(kind, full), 'Loading the exact spending request for your review.')
        else:
            render_guide()

    def finish_pending(kind, record):
        guide['pending'] = (kind, record)
        guide['stage'] = 'request'
        render_guide()

    def review_next():
        spending = guide['pending_spending']
        escrow = guide['pending_escrow']
        if spending:
            show_pending('spending', spending[0])
        elif escrow:
            show_pending('escrow', escrow[0])

    pending_button.configure(command=review_next)

    def decide_pending(approved):
        current = guide['pending']
        if not current:
            return
        kind, record = current
        if record['state'] != 'pending':
            return
        summary = spending_summary(record) if kind == 'spending' else escrow_summary(record['request'])
        verb = 'Approve' if approved else 'Decline'
        if not confirm_review(root, verb + ' exact request', summary,
                              details=json.dumps(record['request'], indent=2, sort_keys=True, ensure_ascii=True),
                              approve_label=(verb + ' ' + amount(record['request']['arguments']['message']['value'])) if kind == 'escrow' else verb + ' allowance'):
            return
        if kind == 'spending':
            operation = controller.spending.approve if approved else controller.spending.reject
            identifier = record['approval_id']
        else:
            operation = controller.approve_escrow_request if approved else controller.reject_escrow_request
            identifier = record['identifier']
        task(lambda: operation(identifier, record['revision']), lambda result: finish_pending(kind, result),
             'Recording this exact decision. No unrelated approval is included.')

    def retry_pending():
        current = guide['pending']
        if current and current[0] == 'spending' and current[1].get('delivery_status') == 'needs_review':
            identifier = current[1]['approval_id']
            task(lambda: controller.spending.sync(identifier), lambda result: finish_pending('spending', result),
                 'Retrying the original approved receipt; previous spending is preserved.')

    def retry_plan():
        snapshot = guide['snapshot'] or {}
        identifier = (snapshot.get('plan') or {}).get('id')
        if identifier:
            def recovered(result):
                apply_snapshot(result)
                status.set(recovery_feedback(result))
            task(lambda: controller.guided_retry(identifier), recovered,
                 'Resuming the original setup with its existing approval and deposit identities.')

    def cancel_plan():
        plan = (guide['snapshot'] or {}).get('plan') or {}
        if not plan.get('can_cancel') or not hasattr(controller, 'guided_cancel'):
            return
        if not messagebox.askyesno('Cancel original request',
                'Cancel the saved ' + amount(plan['summary']['funding_micro_usd'])
                + ' funding request? Custody will refuse if approval or signing has started. '
                'Any replacement amount needs a fresh review.', parent=root):
            return
        def cancelled(result):
            current = (result.get('limits') or {}).get('total_micro_usd')
            total_choice.set(amount(current).split(' ')[0] if type(current) is int else '')
            funding_choice.set('0')
            apply_snapshot(result, 'wallet')
            show_dashboard()
        task(lambda: controller.guided_cancel(plan['id'], plan['review_digest']), cancelled,
             'Original unapproved request cancelled. Existing permission and funds are unchanged.')

    def render_guide():
        stage, snapshot = guide['stage'], guide['snapshot'] or {}
        active = stage if stage in step_pages else 'review'
        page = step_pages[active]
        if str(content.grid_info().get('in', '')) != str(page):
            content.grid(in_=page, row=0, column=0, sticky='nsew')
            content.lift()
        order = list(step_pages)
        plan = snapshot.get('plan') or {}
        locked = request_locked(plan)
        for key, tab in step_pages.items():
            enabled = key == active or (not guide['busy'] and not locked and order.index(key) <= order.index(active))
            steps.tab(tab, state='normal' if enabled else 'disabled')
            step_buttons[key].configure(state='normal' if enabled else 'disabled', style='Selected.Nav.TButton' if key == active else 'Nav.TButton')
        if steps.select() != str(page):
            steps.select(page)
        metrics.grid_remove()
        if stage in {'allowance', 'funding'}:
            if stage == 'funding':
                metrics.grid()
            if stage == 'allowance':
                limits = snapshot.get('limits') or {}
                labels = ['Active allowance', 'Signing exposure', 'Remaining signing limit']
                values = [optional_amount(limits.get(key)) for key in ('total_micro_usd', 'used_micro_usd', 'remaining_micro_usd')]
                try:
                    values[2] = optional_amount(parse_amount(total_choice.get()) - limits.get('used_micro_usd', 0))
                except (ValueError, TypeError):
                    values[2] = 'Enter a valid allowance'
            else:
                balance = snapshot.get('balance') or {}
                verified = balance.get('state') == 'verified'
                labels = ['Wallet USDC', 'Unclaimed escrow', 'Balance checked']
                checked = balance.get('checked_at')
                values = [optional_amount(balance.get(key) if verified else None) for key in ('wallet_micro_usd', 'escrow_onchain_micro_usd')]
                values.append(time.strftime('%H:%M:%S', time.localtime(checked)) if verified and type(checked) is int else 'Unavailable')
            for label, value, name, number in zip(metric_labels, metric_values, labels, values, strict=True):
                label.set(name)
                value.set(number)
        for widget in (wallet_picker, input_label, manage_button, balance_refresh_button, funding_options, limit_hint):
            widget.grid_remove()
        # Keep an active entry mapped during status refreshes. Unmapping it
        # makes macOS drop keyboard focus even when the same page is restored.
        entry_visible = not guide['pending'] and (stage == 'allowance' or
                         (stage == 'funding' and funding_mode.get() == 'deposit'))
        if not entry_visible:
            amount_entry.grid_remove()
        for button in (back_button, primary_button, alternate_button):
            button.grid_remove()
        pending = guide['pending']
        if pending:
            kind, record = pending
            step_title.set('Review a requested change' if kind == 'spending' else 'Review exact escrow funding')
            show_text(guide_details, spending_summary(record) if kind == 'spending' else escrow_summary(record['request']))
            back('Back to payment guide', lambda: set_stage('wallet'))
            actions = guided_context_actions(record)
            if 'approve' in actions:
                action('Approve exact change' if kind == 'spending' else 'Approve exact deposit', lambda: decide_pending(True))
                alternate_button.configure(text='Decline request', command=lambda: decide_pending(False),
                                           state='disabled' if guide['busy'] else 'normal')
                alternate_button.grid()
            elif 'retry' in actions:
                action('Retry original approval', retry_pending)
            elif record['state'] in {'active', 'approved', 'rejected', 'expired', 'superseded'}:
                action('Return to payment guide', lambda: set_stage('wallet'))
            return
        if stage == 'wallet':
            step_title.set('Choose your payment wallet')
            input_label.configure(text='Wallet')
            input_label.grid(row=0, column=0, sticky='w', padx=(0, 8))
            wallet_picker.grid(row=0, column=1, sticky='ew', pady=4)
            # Wallet management is available in the persistent setup toolbar.
            address = wallet_choice.get().split(' - ', 1)[0]
            item = next((item for item in wallet_cache if item.address == address), None)
            show_text(guide_details, ('Wallet address: ' + address + '\nNetwork: '
                      + ('Base Sepolia · test USDC' if snapshot.get('chain_id') == 84532 else 'Base Mainnet · USDC')
                      + '\nBackup: ' + ('Confirmed' if item and item.backup_confirmed_at else 'Needs confirmation')
                      + '\nKey storage: protected custody on this device'
                      + '\nService: ' + str(snapshot.get('service_origin') or 'Unavailable')) if item
                      else 'Getting started: Create or import a wallet in Manage wallets.')
            action('Continue to allowance', choose_wallet, enabled=guided_available and item is not None)
        elif stage == 'allowance':
            step_title.set('Set your spending limit')
            input_label.configure(text='Total spending limit (USDC)')
            input_label.grid(row=0, column=0, sticky='w', padx=(0, 8))
            if str(amount_entry.cget('textvariable')) != str(total_choice):
                amount_entry.configure(textvariable=total_choice)
            amount_entry.grid(row=0, column=1, sticky='w', pady=4)
            show_text(guide_details, allowance_summary(snapshot, include_balances=True))
            back('Back to wallet', lambda: set_stage('wallet'))
            limit_hint.configure(text='Replaces your current limit; it does not add money. Includes existing spending and commitments.')
            limit_hint.grid(row=1, column=0, columnspan=2, sticky='w', pady=(4, 12))
            action('Review spending limit', choose_allowance)
            alternate_button.configure(text='Add funds to escrow', command=lambda: choose_allowance(True),
                                       state='disabled' if guide['busy'] else 'normal')
            alternate_button.grid()
        elif stage == 'funding':
            step_title.set('Move funds to escrow')
            balance_refresh_button.configure(state='disabled' if guide['busy'] else 'normal')
            balance_refresh_button.grid(row=0, column=0, sticky='e', pady=(0, 10))
            funding_options.grid(row=0, column=0, columnspan=2, sticky='w', pady=(4, 12))
            if funding_choice.get() not in {'0', ''}:
                funding_mode.set('deposit')
            input_label.configure(text='Deposit amount (USDC)')
            if str(amount_entry.cget('textvariable')) != str(funding_choice):
                amount_entry.configure(textvariable=funding_choice)
            if funding_mode.get() == 'deposit':
                input_label.grid(row=1, column=0, sticky='w', padx=(0, 8))
                amount_entry.grid(row=1, column=1, sticky='w', pady=4)
            show_text(guide_details, funding_summary(snapshot, include_balances=False))
            back('Back to allowance', lambda: set_stage('allowance'))
            action('Review setup', prepare_review)
            alternate_button.configure(text='Skip funding', command=skip_funding,
                                       state='disabled' if guide['busy'] else 'normal')
            alternate_button.grid()
        elif stage in {'review', 'ready'}:
            plan = snapshot.get('plan')
            if not plan:
                guide['stage'] = 'wallet'
                render_guide()
                return
            state = plan['state']
            skipped = plan['summary']['funding_micro_usd'] == 0
            step_title.set(('Permissions ready · funding skipped' if skipped else 'Funding confirmed')
                           if state == 'ready' else 'Setup needs attention' if state == 'needs_review' else 'Review your changes')
            lines = guided_review_summary(plan)
            if state == 'draft':
                show_text(guide_details, lines)
                back('Back to spending limit' if skipped else 'Back to funding', lambda: set_stage('allowance' if skipped else 'funding'))
                current = (snapshot.get('limits') or {}).get('total_micro_usd')
                from src.custody.presentation import review_action_label
                label = review_action_label(current, plan['summary']['total_limit_micro_usd'], plan['summary']['funding_micro_usd'])
                if plan.get('can_cancel') and hasattr(controller, 'guided_cancel'):
                    alternate_button.configure(text='Cancel', command=cancel_plan, state='disabled' if guide['busy'] else 'normal')
                    alternate_button.grid()
                action(label, approve_plan)
            elif state == 'funding_review' and plan.get('funding_request'):
                show_text(guide_details, 'Spending permission is active. Funding still needs your separate approval.\n\n'
                          + escrow_summary(plan['funding_request']['request']))
                if plan['funding_request']['state'] == 'pending':
                    action('Approve deposit', approve_plan_funding)
                    alternate_button.configure(text='Decline funding', command=decline_plan_funding,
                                               state='disabled' if guide['busy'] else 'normal')
                    alternate_button.grid()
                back('Back to payment guide', lambda: set_stage('wallet'))
            elif state == 'funding_queued':
                show_text(guide_details, 'Your exact deposit is approved for the first paid tool call.\n'
                          'Approval alone does not move funds or charge a tool. Funding status is checked at most once a minute. The tool price must fit your '
                          'existing allowance and per-payment limit.\n'
                          'If the deposit approval expires before use, review the original request again.\n\n'
                          + guided_review_summary(plan, include_next_steps=False)
                          + '\n\n' + allocation_summary(snapshot))
                if callable(getattr(controller, 'open_claude', None)):
                    action('Continue in Claude', open_claude, enabled=wallet_launch_status(snapshot)[0] and not guide.get('connection_failed', False))
                    if not wallet_launch_status(snapshot)[0]:
                        status.set(wallet_launch_status(snapshot)[1])
                else:
                    action('Go to wallet overview', show_dashboard)
                back('Back to payment guide', lambda: set_stage('wallet'))
            elif state == 'ready':
                text = ('Your spending permission is active. You chose not to add escrow funds.\n'
                        'Paid tools still require sufficient wallet or available escrow funds; this screen does not promise available tool credit.'
                        if skipped else 'The exact approved deposit has been independently confirmed on chain.\n'
                        'Paid tools remain subject to the approved allowance and server payment checks.')
                show_text(guide_details, text + '\n\n' + guided_review_summary(plan, include_next_steps=False)
                          + '\n\nYou can change wallets or request a new allowance later.')
                if callable(getattr(controller, 'open_claude', None)):
                    action('Continue in Claude', open_claude, enabled=wallet_launch_status(snapshot)[0] and not guide.get('connection_failed', False))
                    if not wallet_launch_status(snapshot)[0]:
                        status.set(wallet_launch_status(snapshot)[1])
                else:
                    action('Go to wallet overview', show_dashboard)
                back('Manage payment settings', lambda: set_stage('wallet'))
            elif state == 'needs_review':
                reason = {
                    'SETUP_POLICY_UNAVAILABLE': 'The restricted agent could not verify or apply this saved wallet, service and allowance configuration. Check the approved allowance and service connection; retry keeps the original terms.',
                    'DEPOSIT_REVIEW_UNAVAILABLE': 'A deposit was prepared, but custody could not link its exact review. The agent retains the original deposit. Check verified accounting and unallocated allowance below; retry recovers the same request.',
                    'PREPARATION_UNAVAILABLE': 'Funding preparation could not complete. Check that MangroveAI is running and the wallet policy is ready, then resume this original setup. No replacement deposit was created.',
                    'SUBMISSION_UNCERTAIN': 'The deposit outcome is not confirmed. Resume the original setup to recover its status; do not create another deposit.',
                    'CHAIN_UNAVAILABLE': 'Chain verification is unavailable. The original deposit remains preserved.',
                    'PERMISSION_REVIEW_REQUIRED': 'Recover approval history, then review your spending limit.',
                    'FUNDING_REVIEW_REQUIRED': 'The exact funding request needs review before setup can continue.',
                }.get(plan.get('error_code'), 'This setup needs attention. The original request is preserved.')
                reason = review_failure_text(plan.get('error_code')) or reason
                show_text(guide_details, reason + '\n\n'
                          + ('Restricted agent: connected' if snapshot.get('agent_connected') else 'Restricted agent: disconnected')
                          + '\nSaved request: ' + str(plan.get('id'))
                          + '\nEditing stays locked until the original request is safely resolved.'
                          + '\n\n' + lines + '\n\n' + allocation_summary(snapshot))
                back('Back to payment guide', lambda: set_stage('wallet'))
                action('Recover approval history' if plan.get('error_code') == 'PERMISSION_REVIEW_REQUIRED' else 'Resume original setup', retry_plan)
            else:
                progress = {'permissions_pending': 'Your spending approval is waiting for a verified server acknowledgment.',
                            'funding_requested': 'The agent is preparing this funding request. No deposit is approved yet.',
                            'funding_finalizing': wallet_setup_status(snapshot),
                            'funding_submitting': 'Your exact funding approval is being submitted or confirmed. Do not create a replacement deposit.'}
                show_text(guide_details, progress.get(state, 'Checking the original payment setup.') + '\n\n' + lines)
                if not snapshot.get('agent_connected', False) and state in {'funding_requested', 'funding_submitting'}:
                    status.set('Waiting for the restricted agent to connect. This original setup will continue when it returns.')
                back('Back to payment guide', lambda: set_stage('wallet'))
        if locked and plan.get('can_cancel') and hasattr(controller, 'guided_cancel'):
            alternate_button.configure(text='Cancel unapproved request', command=cancel_plan,
                                       state='disabled' if guide['busy'] else 'normal')
            alternate_button.grid()
        if guide['busy'] or locked:
            for widget in (wallet_picker, overview_picker, amount_entry):
                widget.configure(state='disabled')
        else:
            wallet_picker.configure(state='readonly' if wallet_picker.cget('values') else 'disabled')
            overview_picker.configure(state='normal' if overview_picker.cget('values') else 'disabled')
            amount_entry.configure(state='normal')

    def allowance_edited(*_args):
        if guide['stage'] == 'allowance' and guide['snapshot'] is not None:
            # Text edits update derived values, not the form's geometry/focus.
            try:
                used = (guide['snapshot'].get('limits') or {}).get('used_micro_usd', 0)
                metric_values[2].set(optional_amount(parse_amount(total_choice.get()) - used))
            except (ValueError, TypeError):
                metric_values[2].set('Enter a valid allowance')
    total_choice.trace_add('write', allowance_edited)

    wallet_picker.bind('<<WalletSelected>>', wallet_selected)
    overview_picker.bind('<<WalletSelected>>', wallet_selected)
    def change_step(_event):
        selected = steps.select()
        target = next((key for key, page in step_pages.items() if str(page) == selected), None)
        current = guide['stage'] if guide['stage'] in step_pages else 'review'
        if target is not None and target != current:
            if guide['busy']:
                render_guide()
            else:
                set_stage(target)
    steps.bind('<<NotebookTabChanged>>', change_step)
    # Installed desktop reads are provided by the background poller. Never
    # block first paint on a custody socket round trip.
    if not getattr(controller, 'desktop_remote', False):
        perform(refresh_wallets)
    render_guide()
    show_dashboard()
    wallet_refresh_hooks.append(render_dashboard)
    if not guided_available:
        status.set('Guided payments require the updated installed desktop connection. Wallet backup controls remain available.')
    poll_outcomes = queue.Queue(maxsize=1)
    poll_running = [False]
    last_wallet_snapshot = [None]
    selection_poll = {'token': None, 'attempts': 0}

    audit_gate = threading.Lock()
    audit_outcomes = queue.Queue(maxsize=1)
    def audit_worker():
        try:
            result = controller.audit_poll()
            try:
                audit_outcomes.put_nowait(result)
            except queue.Full:
                pass
        except Exception:
            pass  # History failures never invalidate wallet or approval state.
        finally:
            audit_gate.release()

    def complete_audit():
        try:
            result = audit_outcomes.get_nowait()
            needs_review = bool(result.get('counts', {}).get('needs_review', 0))
            if audit_menu is not None:
                audit_menu.entryconfigure(0, state='normal' if needs_review else 'disabled')
            if needs_review and not guide['busy'] and not wallet_mutation_busy[0]:
                status.set('History saved locally · Sync needs attention. Open History to retry.')
        except queue.Empty:
            pass
        root.after(200, complete_audit)
    root.after(200, complete_audit)

    balance_poll = {'wallet': None, 'after': 0.0}

    def poll_worker(generation, current_pending):
        try:
            snapshot = controller.guided_status() if guided_available else None
            if (snapshot and snapshot.get('selected_wallet')
                    and callable(getattr(controller, 'guided_select_channel', None))
                    and not guide['busy'] and not wallet_mutation_busy[0]):
                wallet = (snapshot['selected_wallet'], snapshot.get('chain_id'), snapshot.get('service_origin'))
                now = time.monotonic()
                if wallet != balance_poll['wallet'] or now >= balance_poll['after']:
                    balance_poll.update(wallet=wallet, after=now + 60)
                    snapshot = controller.guided_balance()
            wallets = controller.list_wallets()
            spending = snapshot.get('pending_requests', []) if snapshot is not None else controller.spending.list_requests()
            if current_pending and current_pending[0] == 'spending':
                identifier = current_pending[1]['approval_id']
                if not any(item['approval_id'] == identifier for item in spending):
                    # A verified receipt leaves the pending queue. Refresh the
                    # displayed original request so it does not look stuck.
                    spending = [*spending, controller.spending.review(identifier)]
            try:
                escrow = controller.list_escrow_requests() if getattr(controller, 'desktop_remote', False) else []
            except Exception:
                escrow = None
            poll_outcomes.put((generation, snapshot, wallets, spending, escrow, None, False))
            # Optional history status can never delay publishing wallet state.
            if getattr(controller, 'desktop_remote', False) and audit_gate.acquire(blocking=False):
                threading.Thread(target=audit_worker, daemon=True).start()
        except Exception:
            poll_outcomes.put((generation, None, None, [], [], None, True))

    def poll():
        if not poll_running[0]:
            poll_running[0] = True
            threading.Thread(target=poll_worker, args=(guide['generation'], guide['pending']), daemon=True).start()
        try:
            generation, snapshot, wallets, spending, escrow, audit, failed = poll_outcomes.get_nowait()
        except queue.Empty:
            root.after(200, poll)
            return
        poll_running[0] = False
        if failed:
            guide['connection_failed'] = True
            render_dashboard()
            status.set('Custody connection unavailable. Existing approvals remain unchanged; reconnecting automatically.')
        elif generation == guide['generation'] and not guide['busy'] and not wallet_mutation_busy[0]:
            guide['connection_failed'] = False
            render_dashboard()
            wallet_state = [(item.address, item.backup_confirmed_at, item.network) for item in wallets]
            if wallet_state != last_wallet_snapshot[0]:
                refresh_wallets(wallets)
                last_wallet_snapshot[0] = wallet_state
            if snapshot is not None and snapshot != guide['snapshot']:
                apply_snapshot(snapshot)
            guide['pending_spending'] = [item for item in spending if guided_context_actions(item)]
            if escrow is not None:
                guide['pending_escrow'] = [item for item in escrow if item['state'] == 'pending']
            else:
                escrow = guide['pending_escrow']
            count = len(guide['pending_spending']) + len(guide['pending_escrow'])
            notice_text.set(str(count) + ' request(s) need your review.' if count else '')
            if count:
                pending_button.grid(row=1, column=0, sticky='w', pady=3)
            else:
                pending_button.grid_remove()
            current = guide['pending']
            if current:
                kind, record = current
                entries = spending if kind == 'spending' else escrow
                key = 'approval_id' if kind == 'spending' else 'identifier'
                latest = next((entry for entry in entries if entry[key] == record[key]), None)
                if latest and (latest['state'], latest.get('delivery_status')) != (record['state'], record.get('delivery_status')):
                    finish_pending(kind, latest)
            if visibility:
                newly_pending = visibility.observe(spending, escrow)
                if newly_pending and guide['stage'] in {'wallet', 'ready'}:
                    review_next()
        selection = (guide['snapshot'] or {}).get('wallet_selection') or {}
        if selection.get('token') != selection_poll['token']:
            selection_poll.update(token=selection.get('token'), attempts=0)
        fast = selection.get('state') in {'switching', 'waiting_for_agent'} and selection_poll['attempts'] < 15
        selection_poll['attempts'] += 1
        root.after(1000 if fast else 5000, poll)

    def complete_jobs():
        try:
            completed, result, error = jobs.get_nowait()
        except queue.Empty:
            root.after(100, complete_jobs)
            return
        guide['busy'] = False
        render_dashboard()
        progress_indicator.stop()
        progress_indicator.grid_remove()
        if error:
            status.set(error)
            render_guide()
            messagebox.showerror('Action not completed', error, parent=root)
        else:
            try:
                status.set('')
                completed(result)
            except Exception:
                status.set('The latest response could not be displayed. The original request is preserved; reconnecting will reload its status.')
                render_guide()
        root.after(100, complete_jobs)
    root.after(100, complete_jobs)
    if getattr(controller, 'desktop_remote', False):
        root.after(200, poll)
    try:
        root.mainloop()
    finally:
        cancel_callbacks()
        if previous_wake_handler is not None:
            signal.signal(signal.SIGUSR1, previous_wake_handler)


def launch(settings):
    runtime.require()
    from src.custody.policy import Policy
    from src.custody.spending_approvals import SpendingApprovals
    policy = Policy(settings.get('policy', {}), Path(settings['state_dir']))
    try:
        open_screen(HumanApprovals(policy, SpendingApprovals(policy), max_wallets=settings.get('max_wallets', 16)))
    finally:
        policy.db.close()
