"""Durable human setup intent; the agent may prepare/report, never approve.

All calls are serialized by the custody daemon lock. On-chain reads use protected
routing and bounded subprocess transport. Public agent reports cannot manufacture
human consent or a confirmed deposit.
"""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid

from src.custody import receipt_transport, runtime
from src.custody.action_requests import ActionRequests
from src.custody.allocation import Allocation
from src.custody.plan_errors import PlanRefused
from src.custody.policy import canonical, digest, integer
from src.custody.review_errors import REVIEW_FAILURES, ReviewRefused
from src.custody.spending_approvals import MAX_LIMIT, SpendingApprovals
from src.custody.wallet_enrollment import Enrollment

DEFAULT_PAYMENT = 1_000_000
DEFAULT_CHANNEL_SALT = '0x' + '00' * 32
RPC_DEFAULTS = {84532: 'https://sepolia.base.org', 8453: 'https://mainnet.base.org'}
ERRORS = {'AGENT_UNAVAILABLE', 'PREPARATION_UNAVAILABLE', 'SUBMISSION_UNCERTAIN', 'CHAIN_UNAVAILABLE',
          'PERMISSION_REVIEW_REQUIRED', 'FUNDING_REVIEW_REQUIRED', 'SETUP_POLICY_UNAVAILABLE', 'DEPOSIT_REVIEW_UNAVAILABLE'} | REVIEW_FAILURES.keys()


class PublicChain:
    """Read-only, absolute eight-second budget; no environment credentials."""
    def __init__(self, chain):
        from src.config import app_config
        urls = getattr(app_config, 'X402_RECONCILIATION_RPC_URLS', None) or {}
        if isinstance(urls, str):
            urls = json.loads(urls)
        if not isinstance(urls, dict):
            raise ValueError('Invalid protected chain configuration')
        self.url = urls.get(f'eip155:{chain}') or RPC_DEFAULTS[chain]
        self.deadline = time.monotonic() + 8
        self.receipt_block = None

    def __call__(self, method, params):
        if method not in {'eth_chainId', 'eth_getBlockByNumber', 'eth_call', 'eth_getTransactionReceipt'}:
            raise ValueError('Only public chain reads are available')
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError('Chain read deadline exceeded')
        response = receipt_transport.post_json(self.url, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params},
                                               timeout_seconds=min(remaining, 4))
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get('jsonrpc') != '2.0' or body.get('id') != 1 or 'error' in body or 'result' not in body:
            raise ValueError('Chain read did not return a verified result')
        result = body['result']
        if method == 'eth_getTransactionReceipt' and isinstance(result, dict) and re.fullmatch(r'0x[0-9a-fA-F]+', result.get('blockNumber', '')):
            self.receipt_block = int(result['blockNumber'], 16)
        return result

    def close(self):
        pass  # Each bounded transport child closes and reaps its own connection.


def chain_context(wallet, service_terms=None):
    from eth_utils import to_checksum_address
    from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
    from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

    from src.config import app_config
    from src.services.x402_inspection import TOKENS
    network = str(app_config.X402_NETWORK)
    if network not in {'eip155:84532', 'eip155:8453'}:
        raise ValueError('Unsupported protected network')
    chain = int(network.split(':')[1])
    selected = service_terms or {'pay_to': app_config.X402_PAY_TO,
        'receiver_authorizer': app_config.X402_BATCH_RECEIVER_AUTHORIZER,
        'withdraw_delay_seconds': app_config.X402_BATCH_WITHDRAW_DELAY}
    payee = to_checksum_address(selected['pay_to'])
    authorizer = to_checksum_address(selected['receiver_authorizer'])
    token = TOKENS[network]
    config = dict(payer=to_checksum_address(wallet), payerAuthorizer=to_checksum_address(wallet), receiver=payee,
                  receiverAuthorizer=authorizer, token=to_checksum_address(token),
                  withdrawDelay=int(selected['withdraw_delay_seconds']), salt=selected.get('channel_salt', DEFAULT_CHANNEL_SALT))
    channel = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    return chain, token, channel


def read_balances(wallet, service_terms=None, finalized=False):
    from eth_abi import decode
    from eth_utils import keccak
    from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS
    chain, token, channel = chain_context(wallet, service_terms)
    rpc = PublicChain(chain)
    if int(rpc('eth_chainId', []), 16) != chain:
        raise ValueError('Chain identity differs from the selected network')
    block = rpc('eth_getBlockByNumber', ['finalized' if finalized else 'latest', False])
    if not isinstance(block, dict) or not re.fullmatch(r'0x[0-9a-fA-F]+', block.get('number', '')):
        raise ValueError('Chain block is unavailable')
    def call(to, data):
        result = rpc('eth_call', [{'to': to, 'data': data}, block['number']])
        if not isinstance(result, str) or not re.fullmatch(r'0x[0-9a-fA-F]+', result):
            raise ValueError('Token balance is unavailable')
        return bytes.fromhex(result[2:])
    balance, = decode(['uint256'], call(token, '0x70a08231' + wallet[2:].lower().rjust(64, '0')))
    deposited, claimed = decode(['uint128', 'uint128'], call(BATCH_SETTLEMENT_ADDRESS,
        '0x' + keccak(text='channels(bytes32)')[:4].hex() + channel[2:]))
    if claimed > deposited:
        raise ValueError('Escrow chain state is inconsistent')
    extra = {}
    if finalized:
        _amount, withdrawal = decode(['uint128', 'uint40'], call(BATCH_SETTLEMENT_ADDRESS,
            '0x' + keccak(text='pendingWithdrawals(bytes32)')[:4].hex() + channel[2:]))
        extra = {'escrow_deposited_micro_usd': deposited, 'escrow_claimed_micro_usd': claimed,
                 'withdraw_requested_at': withdrawal}
    return {**extra, 'state': 'verified', 'wallet_micro_usd': balance, 'escrow_onchain_micro_usd': deposited - claimed,
            'checked_at': int(time.time()), 'token_address': token, 'block_number': int(block['number'], 16)}


class GuidedSetup:
    def __init__(self, policy):
        self.policy, self.db = policy, policy.db
        self.spending = SpendingApprovals(policy)
        self.db.execute('CREATE TABLE IF NOT EXISTS guided_wallet_setup (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS guided_channel_selections '
                        '(identifier TEXT PRIMARY KEY, selection TEXT NOT NULL, previous_plan TEXT, created_at INTEGER NOT NULL)')
        self.db.commit()

    def _load(self):
        row = self.db.execute('SELECT value FROM guided_wallet_setup WHERE id=1').fetchone()
        return json.loads(row[0]) if row else {'selected_wallet': None, 'plan': None, 'balance': None, 'heartbeat': 0}

    def _save(self, value):
        with self.db:
            self.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (canonical(value),))

    def _balances(self, wallet):
        from src.custody.service_authority import terms
        selection = self._selection(self._load(), wallet)
        row = self.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
        if selection or (row and json.loads(row[0]).get('service_metadata')):
            service = dict(terms(self.policy))
            service['channel_salt'] = selection['salt'] if selection else DEFAULT_CHANNEL_SALT
            return read_balances(wallet, service_terms=service)
        return read_balances(wallet)

    def _balance_scope(self, value):
        chain, origin = self._context()
        selected = self._selection(value, value['selected_wallet'])
        return [value['selected_wallet'], chain, origin, (selected or {}).get('salt', DEFAULT_CHANNEL_SALT)]

    def _display_balance(self, value):
        from src.custody.balance_refresh import failed_balance
        scope = self._balance_scope(value)
        previous = value.get('balance') or {}
        try:
            result = self._balances(value['selected_wallet'])
        except Exception:  # noqa: BLE001 -- raw RPC errors are not display data
            result = failed_balance(previous if previous.get('scope') == scope else None)
        return {**result, 'scope': scope}

    def _selection(self, value, wallet):
        chain, origin = self._context()
        scope = digest({'wallet': wallet.lower() if wallet else None, 'chain': chain, 'origin': origin})
        selected = (value.get('channel_selections') or {}).get(scope)
        if selected and (selected.get('wallet') != wallet.lower() or selected.get('chain') != chain
                         or selected.get('origin') != origin
                         or not re.fullmatch(r'0x[0-9a-f]{64}', selected.get('salt', ''))):
            raise ValueError('Selected channel metadata is invalid')
        return selected

    def new_channel(self, identifier, expected_wallet, expected_channel_salt, expected_service_origin):
        """Human-only metadata selection; never funds, signs, or releases old state."""
        runtime.require()
        identifier = str(uuid.UUID(identifier))
        value = self._load()
        wallet = self._wallet(value['selected_wallet'], backup=True).address.lower()
        chain, origin = self._context()
        if (chain != 84532 or not isinstance(expected_wallet, str) or expected_wallet.lower() != wallet
                or expected_service_origin != origin):
            raise ValueError('Review the current Base Sepolia wallet before selecting a test channel')
        scope = digest({'wallet': wallet, 'chain': chain, 'origin': origin})
        selected = self._selection(value, wallet)
        previous_salt = selected['salt'] if selected else DEFAULT_CHANNEL_SALT
        existing = self.db.execute('SELECT selection FROM guided_channel_selections WHERE identifier=?', (identifier,)).fetchone()
        if existing:
            receipt = json.loads(existing[0])
            if (receipt.get('wallet') != wallet or receipt.get('chain') != chain or receipt.get('origin') != origin
                    or expected_channel_salt not in {receipt.get('previous_salt'), receipt.get('salt')} or selected != receipt):
                raise ValueError('The original channel selection is no longer current; review again')
            return self.status()
        if previous_salt != expected_channel_salt:
            raise ValueError('The selected channel changed; review again')
        old = value.get('plan')
        if old and old['state'] not in {'draft', 'ready'}:
            raise ValueError('Resolve the pending setup before selecting a separate channel')
        if any(r['state'] in {'pending', 'approved_pending_sync'} for r in self.spending.list_requests()):
            raise ValueError('Resolve the pending allowance request before selecting a separate channel')
        from src.custody.service_authority import terms
        service = terms(self.policy)
        chain_context(wallet, {**service, 'channel_salt': previous_salt})
        salt = '0x' + secrets.token_hex(32)
        if salt in {DEFAULT_CHANNEL_SALT, previous_salt}:
            raise ValueError('A distinct test channel could not be generated')
        if self.db.execute("SELECT 1 FROM guided_channel_selections WHERE json_extract(selection,'$.salt')=? LIMIT 1", (salt,)).fetchone():
            raise ValueError('A distinct test channel could not be generated')
        selection = {'identifier': identifier, 'wallet': wallet, 'chain': chain, 'origin': origin,
                     'salt': salt, 'previous_salt': previous_salt}
        value.setdefault('channel_selections', {})[scope] = selection
        value.update(plan=None, balance=None)
        with self.db:
            self.db.execute('INSERT INTO guided_channel_selections VALUES(?,?,?,?)',
                            (identifier, canonical(selection), canonical(old) if old else None, int(time.time())))
            self.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (canonical(value),))
        return self.status()

    def select_channel(self, identifier, channel_id, expected_token):
        from src.custody.channel_recovery import select_existing
        return select_existing(self, identifier, channel_id, expected_token)

    def _context(self):
        from src.config import app_config
        network = str(app_config.X402_NETWORK)
        if network not in {'eip155:8453', 'eip155:84532'}:
            raise ValueError('Unsupported protected network')
        return int(network.split(':')[1]), self.spending._destination()[0]

    def _wallet(self, address, *, backup=False):
        from src.services import wallet_manager
        if not isinstance(address, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
            raise ValueError('Select a wallet first')
        chain, _ = self._context()
        wallet = next((item for item in wallet_manager.list_wallets() if item.chain == 'evm' and item.chain_id == chain
                       and item.address.lower() == address.lower()), None)
        if wallet is None or (backup and not wallet.backup_confirmed_at):
            raise ValueError('Select a backed-up custody wallet before continuing')
        return wallet

    def _limits(self, wallet):
        chain, _ = self._context()
        rule = self.policy.settings.get('x402', {})
        matching = wallet and rule.get('wallet_address', '').lower() == wallet.lower() and rule.get('chain_id') == chain
        used = self.spending._used(wallet, chain)
        cap = integer(rule.get('lifetime_micro_usd', 0)) if matching else 0
        maximum = integer(rule.get('max_payment_micro_usd', DEFAULT_PAYMENT)) if matching else DEFAULT_PAYMENT
        return {'total_micro_usd': cap, 'used_micro_usd': used, 'remaining_micro_usd': max(0, cap-used),
                'max_payment_micro_usd': maximum}

    def _advance(self, value):
        plan = value.get('plan')
        if not plan or plan['state'] != 'permissions_pending':
            return
        identifier = plan.get('approval_id')
        if identifier:
            try:
                record = self.spending._get(identifier)
            except ValueError:
                plan.update(state='needs_review', error_code='PERMISSION_REVIEW_REQUIRED')
                return
            if record['state'] in {'expired', 'superseded', 'rejected'}:
                plan.update(state='needs_review', error_code='PERMISSION_REVIEW_REQUIRED')
                return
            if record['state'] != 'active':
                return
        terms = plan['summary']
        limits = self._limits(terms['wallet_address'])
        if limits['total_micro_usd'] != terms['total_limit_micro_usd'] or limits['max_payment_micro_usd'] != terms['max_payment_micro_usd']:
            plan.update(state='needs_review', error_code='PERMISSION_REVIEW_REQUIRED')
            return
        plan['state'] = 'funding_requested' if terms['funding_micro_usd'] else 'ready'

    def reconcile_funding(self, channel_id, transactions, expected_token):
        from src.custody.funding_provenance import reconcile
        return reconcile(self, channel_id, transactions, expected_token)

    def status(self, *, agent=False):
        value = self._load()
        chain, origin = self._context()
        pending = [self.spending.review(r['approval_id']) for r in self.spending.list_requests()
                   if r['state'] in {'pending', 'approved_pending_sync'}]
        if value['selected_wallet'] is None:
            selected = self.policy.settings.get('x402', {}).get('wallet_address')
            if not selected and pending:
                selected = pending[0]['request']['wallet_address']
            if selected:
                self._wallet(selected)
                value['selected_wallet'] = selected.lower()
        if agent:
            value['heartbeat'] = int(time.time())
        self._advance(value)
        plan = value.get('plan')
        if plan and plan.get('deposit_id'):
            request = ActionRequests(self.policy).get_escrow(plan['deposit_id'])
            plan['funding_request'] = request
            if (request['state'] == 'approved' and plan['state'] == 'funding_review'
                    and plan['summary'].get('funding_mode') == 'first_paid_tool'):
                plan.update(state='funding_queued', error_code=None)
            if request['state'] in {'rejected', 'expired', 'cancelled'} and plan['state'] in {'funding_review', 'funding_queued'}:
                plan.update(state='needs_review', error_code='FUNDING_REVIEW_REQUIRED')
        if plan:
            plan['can_cancel'] = self._can_cancel(plan)
        allocation = Allocation(self.policy)
        challenge = allocation.challenge() if value['selected_wallet'] else None
        self._save(value)
        balance = value.get('balance') or {}
        if balance.get('scope') != self._balance_scope(value):
            balance = {'state': 'not_checked', 'wallet_micro_usd': None,
                       'escrow_onchain_micro_usd': None, 'checked_at': None}
        selected_channel = self._selection(value, value['selected_wallet'])
        selected_salt = selected_channel['salt'] if selected_channel else DEFAULT_CHANNEL_SALT
        from src.custody.service_authority import terms
        channel_id = None
        if value['selected_wallet']:
            try:
                channel_id = chain_context(value['selected_wallet'], {**terms(self.policy), 'channel_salt': selected_salt})[2]
            except (ValueError, TypeError, KeyError, AttributeError):
                pass  # Optional display metadata cannot disable wallet setup.
        from src.custody.channel_recovery import inventory
        from src.custody.wallet_selection import describe
        channels = inventory(self, value)
        result = {'protocol_version': 1, 'selected_wallet': value['selected_wallet'], 'chain_id': chain, 'service_origin': origin,
                'wallet_selection': describe(self.policy, value, chain, origin),
                'channel_salt': selected_salt, 'channel_id': channel_id,
                'channel_selection_source': (selected_channel or {}).get('source'), 'channel_inventory': channels,
                'limits': self._limits(value['selected_wallet']), 'balance': balance, 'plan': plan,
                'allocation': allocation.snapshot(value['selected_wallet'], chain), 'accounting_challenge': challenge,
                'accounting_refresh': value.get('accounting_refresh'),
                'pending_requests': pending, 'agent_connected': value['heartbeat'] > int(time.time()) - 90}
        from src.custody.financial_summary import summarize
        result['financial_summary'] = summarize(self.policy, result)
        return result

    def select_checked(self, wallet_address, expected_token):
        runtime.require()
        if self.status()['wallet_selection']['token'] != expected_token:
            raise ValueError('Wallet selection changed; refresh before selecting')
        return self.select(wallet_address)

    def select(self, wallet_address):
        runtime.require()
        wallet = self._wallet(wallet_address)
        value = self._load()
        if value['selected_wallet'] == wallet.address.lower():
            return self.status()
        if value.get('plan') and value['plan']['state'] not in {'draft', 'ready'}:
            raise ValueError('Finish the existing setup before switching wallets')
        if any(r['state'] in {'pending', 'approved_pending_sync'} for r in self.spending.list_requests()):
            raise ValueError('Resolve the pending allowance request before switching wallets')
        value.update(selected_wallet=wallet.address.lower(), plan=None, balance=None, accounting_refresh=None,
                     selection_version=str(uuid.uuid4()))
        from src.custody.wallet_enrollment import activate_retained
        chain, origin = self._context()
        with self.db:
            activate_retained(self.policy, wallet.address, chain, origin)
            self.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                            (canonical(value),))
        return self.status()

    def retry_selection(self, token):
        runtime.require()
        from src.custody.wallet_selection import current
        selected = current(self.policy)
        if not selected or selected['token'] != token:
            raise ValueError('Selection changed; refresh before retrying')
        value = self._load()
        value['selection_version'] = str(uuid.uuid4())
        self._save(value)
        return self.status()

    def balance(self):
        runtime.require()
        value = self._load()
        wallet = self._wallet(value['selected_wallet'])
        value['balance'] = self._display_balance(value)
        try:
            Allocation(self.policy).reconcile_returns(value['selected_wallet'])
        except Exception:  # noqa: BLE001 -- a return scan cannot invalidate a successful wallet read
            pass  # Existing allocations remain held until independent return proof succeeds.
        try:
            from src.custody.accounting_refresh import refresh_accounting
            state = refresh_accounting(self.policy, wallet.address, self._context()[0])
            value['accounting_refresh'] = {'state': state, 'checked_at': int(time.time())}
        except Exception as error:  # noqa: BLE001 -- only allowlisted diagnostic codes leave custody
            from src.custody.accounting_refresh import failure_code
            value['accounting_refresh'] = {'state': 'unavailable', 'checked_at': int(time.time()),
                                         'error_code': failure_code(error)}
        self._save(value)
        from src.custody.channel_recovery import recover_automatically
        if recover_automatically(self):
            # Never display the previous channel's balance under the recovered ID.
            refreshed = self._load()
            refreshed['accounting_refresh'] = value['accounting_refresh']
            refreshed['balance'] = self._display_balance(refreshed)
            self._save(refreshed)
        return self.status()

    def _budget_terms(self, wallet, remaining):
        """Translate a funds-backed remaining budget without resetting exposure."""
        remaining = integer(remaining, minimum=1)
        chain, _ = self._context()
        allocation = Allocation(self.policy).snapshot(wallet, chain)
        if (allocation['accounting_state'] != 'current'
                or allocation['actual_spent_micro_usd'] is None
                or allocation['escrow_allocation_micro_usd'] is None
                or allocation['pending_deposit_micro_usd']
                or allocation['exposure_hold_micro_usd']):
            raise ValueError('Refresh accounting and resolve existing holds before changing the budget')
        status = self.status()
        financial = status['financial_summary']
        if (status['selected_wallet'] != wallet or financial['accounting_state'] != 'current'
                or financial['restricted_escrow_micro_usd'] != 0):
            raise ValueError('Escrow needs review; existing funds remain reserved')
        if status['wallet_selection']['state'] not in {'ready', 'setup_required'}:
            raise ValueError('Wait for the wallet selection acknowledgement')
        if any(item.get('channel_id') == status['channel_id'] and item.get('state') in {'review', 'withdrawing', 'pending'}
               for item in status['channel_inventory'].get('channels', [])):
            raise ValueError('Resolve the original channel review before changing funding')
        balance = self._balances(wallet)
        if balance.get('state') != 'verified':
            raise ValueError('Wallet balance could not be verified')
        latest = Allocation(self.policy).snapshot(wallet, chain)
        bound_fields = ('accounting_state', 'actual_spent_micro_usd', 'escrow_allocation_micro_usd',
                        'pending_deposit_micro_usd', 'exposure_hold_micro_usd', 'committed_micro_usd')
        if any(latest[field] != allocation[field] for field in bound_fields):
            raise ValueError('Accounting changed while checking funds; refresh and review again')
        cash = integer(balance['wallet_micro_usd'])
        spent = allocation['actual_spent_micro_usd']
        escrow = allocation['escrow_allocation_micro_usd']
        minimum = max(0, allocation['committed_micro_usd'] - spent,
                      self._limits(wallet)['used_micro_usd'] - spent)
        if remaining < minimum:
            raise ValueError('Budget must include the funds already reserved in escrow')
        if remaining > cash + escrow:
            raise ValueError('Budget cannot exceed verified wallet funds plus existing escrow')
        return {'remaining_budget_micro_usd': remaining, 'actual_spent_micro_usd': spent,
                'wallet_micro_usd': cash, 'escrow_micro_usd': escrow,
                'minimum_budget_micro_usd': minimum}

    def budget_plan(self, remaining_budget_micro_usd, funding_micro_usd):
        runtime.require()
        return self.plan(None, funding_micro_usd,
                         remaining_budget_micro_usd=integer(remaining_budget_micro_usd, minimum=1))

    def _summary(self, wallet, total, funding, remaining_budget=None):
        from src.config import app_config
        self._wallet(wallet, backup=True)
        budget = self._budget_terms(wallet, remaining_budget) if remaining_budget is not None else None
        if total is None and budget is not None:
            total = budget['actual_spent_micro_usd'] + budget['remaining_budget_micro_usd']
        total, funding = integer(total, minimum=1), integer(funding)
        limits = self._limits(wallet)
        chain, origin = self._context()
        if total > MAX_LIMIT or total < max(limits['used_micro_usd'], Allocation(self.policy).components(wallet, chain)['committed']) or funding > MAX_LIMIT or (funding and funding < 5_000_000):
            raise PlanRefused('PLAN_ALLOWANCE_LIMIT')
        per_payment = limits['max_payment_micro_usd'] or DEFAULT_PAYMENT
        rule = self.policy.approval_base_settings.get('x402', {})
        existing = rule.get('wallet_address', '').lower() == wallet.lower() and rule.get('chain_id') == chain
        enrollment = None if existing else Enrollment(self.policy).review(wallet, min(per_payment, total), total)
        if enrollment:
            per_payment = enrollment['per_payment_micro_usd']
        if funding:
            if funding + Allocation(self.policy).components(wallet, chain)['committed'] > total:
                raise PlanRefused('PLAN_UNALLOCATED_LIMIT')
            try:
                balance = {'wallet_micro_usd': budget['wallet_micro_usd']} if budget is not None else self._balances(wallet)
            except Exception:
                raise PlanRefused('PLAN_BALANCE_UNAVAILABLE') from None
            if balance['wallet_micro_usd'] < funding:
                raise PlanRefused('PLAN_INSUFFICIENT_BALANCE')
            batch = self.policy.settings.get('x402_batch', {}) if existing else enrollment['escrow_limits']
            deposited = self.policy._budget_usage('x402_deposits')
            if funding > integer(batch.get('max_deposit_micro_usd', 0)) or funding+deposited > integer(batch.get('lifetime_deposit_micro_usd', 0)):
                raise PlanRefused('PLAN_DEPOSIT_LIMIT', {'requested': funding,
                    'maximum': integer(batch.get('max_deposit_micro_usd', 0)),
                    'lifetime': integer(batch.get('lifetime_deposit_micro_usd', 0)), 'used': deposited})
        from src.custody.service_authority import terms
        try:
            service = terms(self.policy)
        except Exception:
            raise PlanRefused('PLAN_AUTHORITY_UNAVAILABLE') from None
        summary = {'wallet_address': wallet.lower(), 'chain_id': chain, 'service_origin': origin,
                   'channel_salt': (self._selection(self._load(), wallet) or {}).get('salt', DEFAULT_CHANNEL_SALT),
                   'payee': str(app_config.X402_PAY_TO).lower(), 'total_limit_micro_usd': total,
                   'receiver_authorizer': str(service['receiver_authorizer']).lower(),
                   'used_micro_usd': limits['used_micro_usd'], 'remaining_micro_usd': total-limits['used_micro_usd'],
                   'max_payment_micro_usd': per_payment, 'funding_micro_usd': funding,
                   'funding_mode': 'standalone_funding',
                   'funding_charge_micro_usdc': 1 if funding else 0,
                   'withdraw_delay_seconds': int(app_config.X402_BATCH_WITHDRAW_DELAY)}
        if budget is not None:
            if total != budget['actual_spent_micro_usd'] + budget['remaining_budget_micro_usd']:
                raise ValueError('Spending changed; review the budget again')
            if (funding > budget['wallet_micro_usd']
                    or funding + budget['minimum_budget_micro_usd'] > remaining_budget):
                raise ValueError('Deposit exceeds current funds or remaining budget')
            summary['budget_review'] = budget
        summary['permission_revision'] = self.spending.status(wallet, chain)['revision'] if existing else None
        summary['channel_id'] = chain_context(wallet, {**service, 'channel_salt': summary['channel_salt']})[2]
        return summary, enrollment

    def plan(self, total_limit_micro_usd, funding_micro_usd, remaining_budget_micro_usd=None):
        runtime.require()
        value = self._load()
        old = value.get('plan')
        if old and old['state'] == 'needs_review' and old['error_code'] == 'PERMISSION_REVIEW_REQUIRED' and not old.get('deposit_id'):
            record = self.spending._get(old['approval_id']) if old.get('approval_id') else None
            if record and record['state'] in {'expired', 'rejected', 'superseded'}:
                if record['state'] == 'superseded':
                    from src.custody.approval_recovery import recover
                    recover(self.spending, record['approval_id'])
                old = None
        if old and old['state'] not in {'draft', 'ready'}:
            if (old['summary']['total_limit_micro_usd'], old['summary']['funding_micro_usd']) == (total_limit_micro_usd, funding_micro_usd):
                return self.status()
            raise PlanRefused('PLAN_EXISTING_REQUEST')
        if any(r['state'] in {'pending', 'approved_pending_sync'} for r in self.spending.list_requests()):
            raise PlanRefused('PLAN_EXISTING_REQUEST')
        summary, enrollment = self._summary(value['selected_wallet'], total_limit_micro_usd, funding_micro_usd, remaining_budget_micro_usd)
        reviewed = digest({'summary': summary, 'base': self.policy.approval_base_settings, 'enrollment': enrollment})
        if old and old['state'] == 'draft' and old['review_digest'] == reviewed:
            return self.status()
        value['plan'] = {'id': str(uuid.uuid4()), 'state': 'draft', 'review_digest': reviewed, 'summary': summary,
                         'enrollment': enrollment, 'approval_id': None, 'deposit_id': None, 'funding_request': None, 'error_code': None}
        self._save(value)
        return self.status()

    def approve(self, plan_id, review_digest):
        runtime.require()
        value = self._load()
        plan = value.get('plan')
        if not plan or plan['id'] != plan_id or plan['review_digest'] != review_digest:
            raise ValueError('Review the current setup terms')
        if plan['state'] != 'draft':
            return self.status()  # Exact replay never creates a second approval.
        summary, enrollment = self._summary(value['selected_wallet'], plan['summary']['total_limit_micro_usd'], plan['summary']['funding_micro_usd'], (plan['summary'].get('budget_review') or {}).get('remaining_budget_micro_usd'))
        if digest({'summary': summary, 'base': self.policy.approval_base_settings, 'enrollment': enrollment}) != review_digest:
            raise ValueError('Wallet, policy or usage changed; review again')
        if any(r['state'] in {'pending', 'approved_pending_sync'} for r in self.spending.list_requests()):
            raise ValueError('Resolve the existing spending request first')
        limits = self._limits(value['selected_wallet'])
        identifier = None
        if enrollment:
            identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, 'mangrove-enrollment:' + enrollment['review_digest']))
        elif limits['total_micro_usd'] != summary['total_limit_micro_usd']:
            identifier = str(uuid.uuid5(uuid.UUID(plan_id), 'allowance'))
        # Persist exact human consent/identity before signing. An uncertain result
        # must be recovered under the same request, never a replacement.
        plan.update(state='permissions_pending', approval_id=identifier)
        self._save(value)
        if enrollment:
            Enrollment(self.policy).approve(enrollment['review_digest'], summary['wallet_address'],
                                           summary['max_payment_micro_usd'], summary['total_limit_micro_usd'])
        elif identifier:
            record = self.spending.propose(identifier, summary['wallet_address'], summary['chain_id'], summary['total_limit_micro_usd'])
            if record['state'] == 'pending':
                self.spending.approve(identifier, record['revision'])
        return self.status()

    def retry(self, plan_id):
        runtime.require()
        value = self._load()
        plan = value.get('plan')
        if not plan or plan['id'] != plan_id:
            raise ValueError('Retry the original setup')
        if plan.get('approval_id'):
            try:
                record = self.spending._get(plan['approval_id'])
            except ValueError:
                record = None
            if record is None or record['state'] == 'pending':
                summary = plan['summary']
                enrollment = plan.get('enrollment')
                if summary.get('budget_review'):
                    checked, _ = self._summary(summary['wallet_address'], summary['total_limit_micro_usd'],
                                               summary['funding_micro_usd'], summary['budget_review']['remaining_budget_micro_usd'])
                    if checked != summary:
                        raise ValueError('Budget terms changed; a new review is required')
                if enrollment:
                    # Enrollment may already be durable when a process stops
                    # before creating its receipt. Its original review binds
                    # base policy and usage, and retains the original identity.
                    current = Enrollment(self.policy).review(summary['wallet_address'], summary['max_payment_micro_usd'], summary['total_limit_micro_usd'])
                    if current != enrollment:
                        raise ValueError('Terms changed; a new review is required')
                else:
                    current, _ = self._summary(summary['wallet_address'], summary['total_limit_micro_usd'], summary['funding_micro_usd'], (summary.get('budget_review') or {}).get('remaining_budget_micro_usd'))
                    if digest({'summary': current, 'base': self.policy.approval_base_settings, 'enrollment': None}) != plan['review_digest']:
                        raise ValueError('Terms changed; a new review is required')
                if enrollment:
                    Enrollment(self.policy).approve(enrollment['review_digest'], summary['wallet_address'],
                                                   summary['max_payment_micro_usd'], summary['total_limit_micro_usd'])
                else:
                    record = self.spending.propose(plan['approval_id'], summary['wallet_address'], summary['chain_id'], summary['total_limit_micro_usd'])
                    if record['state'] == 'pending':
                        self.spending.approve(record['approval_id'], record['revision'])
                plan.update(state='permissions_pending', error_code=None)
                self._save(value)
            elif record['state'] == 'approved_pending_sync':
                self.spending.sync(record['approval_id'])
                plan.update(state='permissions_pending', error_code=None)
                self._save(value)
            elif record['state'] == 'active' and plan.get('error_code') == 'PERMISSION_REVIEW_REQUIRED':
                # The acknowledgment may have arrived after the failure was saved.
                # Recheck the original terms through _advance; never grant again.
                plan.update(state='permissions_pending', error_code=None)
                self._save(value)
            elif (record['state'] in {'expired', 'rejected', 'superseded'}
                  and not plan.get('deposit_id') and plan['state'] == 'needs_review'):
                # A conflict needs a verified ordering anchor, not another blind retry.
                # Fetching it grants nothing; the next plan requires fresh human consent.
                if record['state'] == 'superseded':
                    from src.custody.approval_recovery import recover
                    recover(self.spending, record['approval_id'])
                value['plan'] = None
                self._save(value)
                return self.status()
        if plan['state'] == 'needs_review' and plan['error_code'] == 'FUNDING_REVIEW_REQUIRED' and plan.get('deposit_id'):
            request = ActionRequests(self.policy).get_escrow(plan['deposit_id'])
            if (plan['summary'].get('funding_mode') == 'first_paid_tool' and request['state'] == 'expired'
                    and request.get('signing_started') is False):
                # Renew only unsigned terms for a new, separate human review.
                # A lost signing response leaves a journal row and cannot enter
                # this branch; the original signed request remains recoverable.
                plan.update(state='funding_requested', error_code=None)
                self._save(value)
                return self.status()
            row = self.db.execute('SELECT state FROM escrow_review_requests WHERE identifier=? AND revision=?',
                                  (plan['deposit_id'], request['revision'])).fetchone()
            if row and row[0] == 'approved':
                plan.update(state='funding_submitting', error_code=None)
                self._save(value)
            elif request['state'] == 'pending':
                plan.update(state='funding_review', error_code=None)
                self._save(value)
            elif request['state'] == 'expired':
                plan.update(state='funding_requested', error_code=None)
                self._save(value)
            elif request['state'] == 'rejected':
                value['plan'] = None
                self._save(value)
                return self.status()
        if plan['state'] == 'needs_review' and plan['error_code'] in ({'AGENT_UNAVAILABLE', 'PREPARATION_UNAVAILABLE', 'SUBMISSION_UNCERTAIN', 'CHAIN_UNAVAILABLE', 'SETUP_POLICY_UNAVAILABLE', 'DEPOSIT_REVIEW_UNAVAILABLE'} | REVIEW_FAILURES.keys()):
            next_state = 'funding_requested'
            if plan.get('deposit_id'):
                request = ActionRequests(self.policy).get_escrow(plan['deposit_id'])
                approved = self.db.execute('SELECT state FROM escrow_review_requests WHERE identifier=? AND revision=?',
                                          (plan['deposit_id'], request['revision'])).fetchone()
                next_state = 'funding_submitting' if approved and approved[0] == 'approved' else 'funding_review'
            plan.update(state=next_state, error_code=None)
            self._save(value)
        return self.status()

    def report(self, plan_id, phase, deposit_id=None, transaction=None, error_code=None):
        value = self._load()
        self._advance(value)
        plan = value.get('plan')
        if not plan or plan['id'] != plan_id or plan['state'] in {'draft', 'permissions_pending'}:
            if phase == 'prepared':
                raise ReviewRefused('DEPOSIT_REVIEW_STATE_CONFLICT', 'The human has not authorized this setup')
            raise ValueError('The human has not authorized this setup')
        if phase == 'error':
            if error_code not in ERRORS or plan['state'] == 'ready':
                raise ValueError('Invalid recovery state')
            plan.update(state='needs_review', error_code=error_code)
        elif phase == 'expired':
            if deposit_id != plan.get('deposit_id') or not deposit_id:
                raise ValueError('Recover the original deposit identity')
            with self.db:
                Allocation(self.policy).expire(deposit_id)
                self.db.execute("UPDATE escrow_review_requests SET state='cancelled' WHERE identifier=?", (deposit_id,))
            value['plan'] = None
        elif phase in {'prepared', 'submitted', 'included', 'confirmed'}:
            deposit_id = str(uuid.UUID(deposit_id))
            if plan['summary']['funding_micro_usd'] <= 0 or (plan.get('deposit_id') and plan['deposit_id'] != deposit_id):
                raise ReviewRefused('DEPOSIT_REVIEW_IDENTITY_CONFLICT', 'Funding identity changed')
            review = ActionRequests(self.policy).get_escrow(deposit_id)
            args = review['request']['arguments']
            config = args['channel_config']
            summary = plan['summary']
            fee = review['request'].get('funding_charge')
            if (summary.get('funding_mode') == 'standalone_funding') != (fee is not None):
                raise ReviewRefused('DEPOSIT_REVIEW_TERMS_INVALID', 'Funding price differs from saved setup')
            try:
                comparisons = [
                    ('WALLET', args['wallet_address'].lower(), summary['wallet_address']),
                    ('NETWORK', args['domain']['chainId'], summary['chain_id']),
                    ('AMOUNT', args['message']['value'], summary['funding_micro_usd']),
                    ('RECIPIENT', config['receiver'].lower(), summary['payee']),
                    ('AUTHORIZER', config['receiverAuthorizer'].lower(), summary['receiver_authorizer']),
                    ('DELAY', config['withdrawDelay'], summary['withdraw_delay_seconds']),
                    ('CHANNEL', config['salt'], summary.get('channel_salt', DEFAULT_CHANNEL_SALT)),
                ]
            except (KeyError, TypeError, AttributeError):
                raise ReviewRefused('DEPOSIT_REVIEW_TERMS_INVALID') from None
            for field, actual, expected in comparisons:
                if actual != expected:
                    raise ReviewRefused('DEPOSIT_REVIEW_' + field + '_MISMATCH', 'Prepared funding differs from human intent')
            if plan['state'] == 'ready':
                if phase == 'confirmed' and transaction == plan.get('transaction'):
                    return self.status()
                raise ValueError('Setup is already complete')
            if phase == 'prepared':
                if plan['state'] not in {'funding_requested', 'funding_review'}:
                    raise ReviewRefused('DEPOSIT_REVIEW_STATE_CONFLICT', 'Funding is already in progress')
                plan.update(state='funding_review', deposit_id=deposit_id, funding_request=review, error_code=None)
            else:
                # Expiry does not erase a previous approval or a signed deposit.
                approved = self.db.execute('SELECT state FROM escrow_review_requests WHERE identifier=? AND revision=?',
                                           (deposit_id, review['revision'])).fetchone()
                if not approved or approved[0] != 'approved' or not plan.get('deposit_id'):
                    raise ValueError('The exact deposit needs human approval')
                if phase in {'included', 'confirmed'} and plan.get('transaction') and transaction != plan['transaction']:
                    raise ValueError('Recover the original deposit transaction')
                if phase == 'submitted' and plan['state'] == 'funding_finalizing':
                    return self.status()
                plan.update(state='funding_submitting', error_code=None)
                if phase in {'included', 'confirmed'}:
                    from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
                    from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

                    from src.services.batch_payment_service import (
                        confirm_deposit_transaction,
                        verify_included_deposit_transaction,
                    )
                    # These immutable terms were validated before exact human
                    # approval. Expiry cannot prevent recovering a mined receipt.
                    chain = args['domain']['chainId']
                    channel = compute_channel_id(ChannelConfig.from_dict(args['channel_config']), chain).lower()
                    rpc = PublicChain(chain)
                    if phase == 'included':
                        verify_included_deposit_transaction(transaction, args, channel, f'eip155:{chain}', rpc=rpc)
                        # Inclusion enables bounded tool admission at the server,
                        # but must never release or finalize custody allocations.
                        plan.update(state='funding_finalizing', transaction=transaction)
                    else:
                        confirm_deposit_transaction(transaction, args, channel, f'eip155:{chain}', rpc=rpc)
                        Allocation(self.policy).confirmed(deposit_id, rpc.receipt_block)
                        plan.update(state='ready', transaction=transaction)
        else:
            raise ValueError('Unsupported setup report')
        self._save(value)
        return self.status()

    def check_funding_approval(self, identifier, revision):
        request = ActionRequests(self.policy).get_escrow(identifier)
        if request['revision'] != revision or request['state'] != 'pending':
            raise ValueError('Review the current exact funding request')
        args = request['request']['arguments']
        from src.custody.batch import validate
        _channel, _config, amount, chain = validate(**args)
        _slot, usages = self.policy._batch(args, replay=True)
        for scope, addition, ceiling in usages:
            if self.policy._budget_usage(scope) + addition > ceiling:
                raise ValueError('Funding exceeds the existing custody deposit ceiling')
        if chain != self._context()[0] or self._balances(args['wallet_address'])['wallet_micro_usd'] < amount:
            raise ValueError('Funding is not available on the selected chain')
        value = self._load()
        plan = value.get('plan')
        if plan and plan.get('deposit_id') == identifier:
            if plan['summary']['funding_micro_usd'] != amount or plan['summary']['wallet_address'] != args['wallet_address'].lower():
                raise ValueError('Funding terms changed')

    def _can_cancel(self, plan):
        if plan['state'] == 'draft':
            return True
        if plan['state'] not in {'funding_review', 'needs_review'} or not plan.get('deposit_id'):
            return False
        if any(r['state'] in {'pending', 'approved_pending_sync'} for r in self.spending.list_requests()):
            return False
        return ActionRequests(self.policy).can_cancel(plan['deposit_id'])

    def cancel(self, plan_id, review_digest):
        runtime.require()
        value = self._load()
        plan = value.get('plan')
        if not plan or plan['id'] != plan_id or plan['review_digest'] != review_digest or not self._can_cancel(plan):
            raise ValueError('Only a provably unapproved request can be cancelled; recover the original operation')
        if plan.get('deposit_id'):
            requests = ActionRequests(self.policy)
            request = requests.get_escrow(plan['deposit_id'])
            requests.cancel(plan['deposit_id'], request['revision'])
        # The deposit tombstone is durable first. A crash here leaves a safely
        # cancelled request the same operation can finish clearing on retry.
        value['plan'] = None
        self._save(value)
        return self.status()

    def report_accounting(self, receipt):
        value = self._load()
        if not value.get('selected_wallet'):
            raise ValueError('Select a custody wallet before accounting reconciliation')
        chain, origin = self._context()
        with self.db:
            Allocation(self.policy).accept_accounting(receipt, value['selected_wallet'], chain, origin)
        from src.custody.channel_recovery import recover_automatically
        recover_automatically(self)
        return self.status()
