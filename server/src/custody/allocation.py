"""Custody-owned wallet allowance; signed evidence never becomes free capacity.

Deposits allocate the allowance. Vouchers consume that allocation rather than
adding its value a second time. Existing gross signature counters remain intact.
Only custody can reserve/cancel; signed server accounting is display evidence,
not permission to release signatures or allocations.
"""
from __future__ import annotations

import json
import re
import secrets
import time

from src.custody.policy import canonical, digest, integer

DOMAIN = 'Mangrove custody accounting v1\n'
RECOVERY_DOMAIN = 'Mangrove custody recovery v2\n'


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS allowance_deposits (
            replay_key TEXT PRIMARY KEY, channel_id TEXT NOT NULL, identifier TEXT,
            amount TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS allowance_deposit_identifier
            ON allowance_deposits(identifier) WHERE identifier IS NOT NULL;
        CREATE TABLE IF NOT EXISTS allowance_accounting (
            id INTEGER PRIMARY KEY CHECK(id=1), challenge TEXT, challenge_at INTEGER,
            body TEXT);
        CREATE TABLE IF NOT EXISTS allowance_charge_watermarks (
            channel_id TEXT PRIMARY KEY, charged TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS allowance_migration_unknown (replay_key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS allowance_funding_watermarks (
            channel_id TEXT PRIMARY KEY, charged TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS allowance_observed_channels (
            channel_id TEXT PRIMARY KEY, amount TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS allowance_confirmations (
            identifier TEXT PRIMARY KEY, block_number INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS allowance_channel_returns (
            channel_id TEXT PRIMARY KEY, returned TEXT NOT NULL, block_number INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS allowance_return_scan (
            scope TEXT PRIMARY KEY, channel_id TEXT NOT NULL);
    ''')
    from src.custody.funding_provenance import initialize as initialize_provenance
    initialize_provenance(db)
    db.commit()


def deposit_identity(args, *, historical=False):
    from src.custody.batch import bytes32, validate
    if historical:
        from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
        from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id
        config, value, chain = args['channel_config'], args['message']['value'], args['domain']['chainId']
        channel = compute_channel_id(ChannelConfig.from_dict(config), chain)
    else:
        channel, config, value, chain = validate(**args)
    key = f"batch-deposit:{config['payer'].lower()}:{chain}:" + bytes32(args['message']['nonce'])
    return key, channel.lower(), value


class Allocation:
    def __init__(self, policy):
        self.policy, self.db = policy, policy.db

    def adopt_existing(self):
        tables = {name for name, in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'escrow_review_requests' not in tables:
            return
        plan = None
        if 'guided_wallet_setup' in tables:
            row = self.db.execute('SELECT value FROM guided_wallet_setup WHERE id=1').fetchone()
            plan = json.loads(row[0]).get('plan') if row else None
        rows = self.db.execute('SELECT identifier,request,state FROM escrow_review_requests WHERE rowid IN '
                               '(SELECT max(rowid) FROM escrow_review_requests GROUP BY identifier)').fetchall()
        with self.db:
            for identifier, raw, decision in rows:
                args = json.loads(raw)['arguments']
                historical = [json.loads(item[0]) for item in self.db.execute('SELECT request FROM escrow_review_requests WHERE identifier=?', (identifier,))]
                args['message']['validBefore'] = max(item['arguments']['message']['validBefore'] for item in historical)
                key, channel, amount = deposit_identity(args, historical=True)
                if self.db.execute('SELECT 1 FROM allowance_deposits WHERE replay_key=? OR identifier=?', (key, identifier)).fetchone():
                    continue
                signatures = {value for value, in self.db.execute('SELECT digest FROM signatures WHERE replay_key=?', (key,))}
                if not signatures <= {digest(item) for item in historical}:
                    self.db.execute('INSERT OR IGNORE INTO allowance_migration_unknown VALUES(?)', (key,))
                signed = self.policy._slot(key).get('x402_deposits', (0, 0))[1]
                state = 'signed' if signed else 'pending'
                if decision in {'rejected', 'cancelled'} and not signed:
                    state = 'cancelled'
                if plan and plan.get('deposit_id') == identifier and plan.get('state') == 'ready' and plan.get('transaction'):
                    state = 'confirmed'
                self.db.execute('INSERT INTO allowance_deposits VALUES(?,?,?,?,?,?)',
                                (key, channel, identifier, str(amount), canonical(args), state))

    def _usage(self, scope):
        row = self.db.execute('SELECT amount FROM usage WHERE scope=?', (scope,)).fetchone()
        return int(row[0]) if row else 0

    def scope(self, wallet=None, chain=None):
        from src.custody.allocation_scope import selected
        return selected(self.policy, wallet, chain)

    def usage(self, wallet=None, chain=None):
        from src.custody.allocation_scope import budget_usage, channel_owner
        target = self.scope(wallet, chain)
        result = budget_usage(self.policy, 'x402', target)
        # Restoring a key does not erase service-earned charges. Retain a
        # per-channel billing floor without fabricating a locally signed slot
        # or double counting a voucher that already covers those same charges.
        for channel, charged in self.db.execute('SELECT channel_id,charged FROM allowance_charge_watermarks'):
            if target is None or channel_owner(self.db, channel) != target:
                continue
            slot = self.policy._slot('batch-voucher:' + channel).get('x402', (0, 0))[1]
            result += max(0, int(charged) - slot)
        return result

    def total(self, wallet=None, chain=None):
        settings = self.policy.settings
        limits = [integer(settings[key]['lifetime_micro_usd']) for key in ('x402', 'x402_batch')
                  if settings.get(key) and 'lifetime_micro_usd' in settings[key]
                  and (settings[key].get('wallet_address', '').lower(), settings[key].get('chain_id')) == self.scope(wallet, chain)]
        return min(limits) if limits else 0

    def components(self, wallet=None, chain=None):
        from src.custody.allocation_scope import channel_owner, owner, usage
        target = self.scope(wallet, chain)
        vouchers = {key.removeprefix('batch-voucher:').lower(): int(amount) for key, amount in self.db.execute(
            "SELECT replay_key,reserved FROM slot_claims WHERE scope='x402' AND replay_key LIKE 'batch-voucher:%'")
                    if owner(self.db, key) == target and target is not None}
        own_usage, unknown_usage = usage(self.policy, 'x402', target)
        direct = max(0, own_usage - sum(vouchers.values()))
        unattributed = unknown_usage
        unknown_vouchers = {key.removeprefix('batch-voucher:').lower(): int(amount)
                            for key, amount in self.db.execute(
                                "SELECT replay_key,reserved FROM slot_claims WHERE scope='x402' AND replay_key LIKE 'batch-voucher:%'")
                            if owner(self.db, key) is None}
        deposits = self.db.execute('SELECT replay_key,channel_id,amount,state FROM allowance_deposits').fetchall()
        known_signed, pending, confirmed = 0, 0, 0
        channels = {}
        known_funded = {}
        for key, channel, amount, state in deposits:
            if owner(self.db, key) != target or target is None:
                continue
            signed = self.policy._slot(key).get('x402_deposits', (0, 0))[1]
            known_signed += signed
            if state in {'cancelled', 'expired_unused'}:
                if signed and state == 'cancelled':
                    raise ValueError('Cancelled allocation has signing exposure; recovery required')
                continue
            value = max(int(amount), signed)
            if signed or state == 'confirmed':
                known_funded[channel] = known_funded.get(channel, 0) + value
            channels[channel] = channels.get(channel, 0) + value
            if state == 'confirmed':
                confirmed += value
            else:
                pending += value
        for channel, returned in self.db.execute('SELECT channel_id,returned FROM allowance_channel_returns'):
            if channel_owner(self.db, channel) != target or target is None:
                continue
            value = int(returned)
            if value > channels.get(channel, 0) or value > confirmed:
                raise ValueError('Returned allocation exceeds recorded deposits')
            channels[channel] -= value
            confirmed -= value
        # Old installations may have signature evidence without exact proposals.
        # Preserve that amount as an explicit hold; never guess a channel match.
        own_deposits, unknown_deposits = usage(self.policy, 'x402_deposits', target)
        legacy = max(0, own_deposits - known_signed)
        unattributed += unknown_deposits
        observed = {}
        for channel, amount in self.db.execute('SELECT channel_id,amount FROM allowance_observed_channels'):
            who = channel_owner(self.db, channel)
            if who is None:
                # The channel ID still proves that this external allocation
                # covers the same voucher, even when its wallet is unknown.
                unattributed += max(0, int(amount) - unknown_vouchers.get(channel, 0))
            elif who == target:
                observed[channel] = int(amount)
        external = sum(observed.values())
        uncovered = sum(max(0, value - channels.get(channel, 0) - observed.get(channel, 0)) for channel, value in vouchers.items())
        return dict(direct=direct, pending=pending, confirmed=confirmed, legacy=legacy, unattributed=unattributed,
                    uncovered=uncovered, external=external, known_funded=known_funded, channels=channels, vouchers=vouchers,
                    committed=direct + pending + confirmed + legacy + uncovered + external + unattributed)

    def require_capacity(self, wallet=None, chain=None):
        # A human-approved decrease reserves its lower ceiling while the ACK is
        # in flight, so new signing cannot make an accepted receipt unactivatable.
        pending = []
        for raw, in self.db.execute("SELECT request FROM spending_requests WHERE state='approved_pending_sync'"):
            request = json.loads(raw)
            if ('wallet_address' not in request or 'chain_id' not in request
                    or (request['wallet_address'].lower(), request['chain_id']) == self.scope(wallet, chain)):
                pending.append(request['total_limit_micro_usd'])
        ceiling = min([self.total(wallet, chain), *pending])
        if self.components(wallet, chain)['committed'] > ceiling:
            from src.custody.refusal_errors import PolicyRefused
            raise PolicyRefused('CUSTODY_ALLOCATION_LIMIT', 'Deposit or payment exceeds the unallocated spending allowance')

    def ensure_not_cancelled(self, args):
        from src.custody.batch import bytes32
        key = f"batch-deposit:{args['wallet_address'].lower()}:{args['domain']['chainId']}:" + bytes32(args['message']['nonce'])
        row = self.db.execute("SELECT state FROM allowance_deposits WHERE replay_key=?", (key,)).fetchone()
        if row and row[0] in {'cancelled', 'expired_unused'}:
            raise ValueError('This deposit was cancelled; prepare a new exact request')

    def reserve_deposit(self, args, identifier=None):
        self.require_accounting_baseline(args['wallet_address'], args['domain']['chainId'], fresh=True)
        key, channel, amount = deposit_identity(args)
        from src.custody.allocation_scope import bind_channel
        bind_channel(self.db, channel, args['channel_config'], args['domain']['chainId'])
        existing = self.db.execute('SELECT channel_id,identifier,amount,request,state FROM allowance_deposits WHERE replay_key=?', (key,)).fetchone()
        if existing:
            if existing[4] in {'cancelled', 'expired_unused'}:
                raise ValueError('This deposit was cancelled; prepare a new exact request')
            old = json.loads(existing[3])
            renewed = json.loads(canonical(args))
            if renewed['message']['validBefore'] < old['message']['validBefore']:
                raise ValueError('Deposit renewal cannot shorten its recorded authorization deadline')
            old['message']['validBefore'] = renewed['message']['validBefore']
            if old != renewed or (identifier and existing[1] not in (None, identifier)):
                raise ValueError('Deposit allocation identity belongs to different terms')
            self.db.execute('UPDATE allowance_deposits SET identifier=coalesce(identifier,?),request=? WHERE replay_key=?',
                            (identifier, canonical(args), key))
        else:
            self.db.execute('INSERT INTO allowance_deposits VALUES(?,?,?,?,?,?)',
                            (key, channel, identifier, str(amount), canonical(args), 'pending'))
        # A request queue without an enrolled policy has no signing authority.
        # Once policy exists even unsigned proposals must fit the shared total.
        if self.policy.settings.get('x402') or self.policy.settings.get('x402_batch'):
            self.require_capacity(args['wallet_address'], args['domain']['chainId'])
        return key

    def require_accounting_baseline(self, wallet, chain, *, fresh=False):
        # Guided enrollment relies on the pinned Mangrove accounting contract.
        # Explicit legacy administrator policies retain their separate workflow.
        if 'enrollment_revision' not in self.policy.approval_base_settings:
            return
        row = self.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
        body = json.loads(row[0]) if row and row[0] else None
        if (not body or body['wallet_address'] != wallet.lower() or body['network'] != f'eip155:{chain}'
                or (fresh and (body['expires_at'] <= int(time.time())
                               or any(c.get('state') == 'unavailable' for c in body['channels'])))):
            raise ValueError('Verified server accounting is required before allocating allowance')

    def before_sign(self, operation, args):
        if operation == 'sign_x402_authorization':
            self.require_accounting_baseline(args['wallet_address'], args['domain']['chainId'], fresh=True)
        if operation == 'sign_batch_payment' and args['primary_type'] == 'ReceiveWithAuthorization':
            return self.reserve_deposit(args)
        return None

    def signed(self, key):
        if key:
            self.db.execute("UPDATE allowance_deposits SET state='signed' WHERE replay_key=? AND state='pending'", (key,))

    def confirmed(self, identifier, block_number=None):
        # Caller must independently verify exact transaction finality first.
        row = self.db.execute('SELECT replay_key FROM allowance_deposits WHERE identifier=?', (identifier,)).fetchone()
        if row is None:
            raise ValueError('Deposit allocation is unavailable; reconcile its original identity')
        self.db.execute("UPDATE allowance_deposits SET state='confirmed' WHERE identifier=? AND state!='cancelled'", (identifier,))
        if type(block_number) is int and block_number > 0:
            self.db.execute('INSERT INTO allowance_confirmations VALUES(?,?) ON CONFLICT(identifier) DO UPDATE SET block_number=excluded.block_number', (identifier, block_number))

    def can_cancel(self, args):
        # validate() rejects expired terms; inspect their stable key without it.
        from src.custody.batch import bytes32
        key = f"batch-deposit:{args['wallet_address'].lower()}:{args['domain']['chainId']}:" + bytes32(args['message']['nonce'])
        if self.db.execute('SELECT 1 FROM signatures WHERE replay_key=?', (key,)).fetchone():
            return False
        return not any(reserved for _released, reserved in self.policy._slot(key).values())

    def cancel(self, args, identifier):
        if not self.can_cancel(args):
            raise ValueError('Signed or uncertain deposit cannot be cancelled')
        from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
        from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

        from src.custody.batch import bytes32
        key = f"batch-deposit:{args['wallet_address'].lower()}:{args['domain']['chainId']}:" + bytes32(args['message']['nonce'])
        channel = compute_channel_id(ChannelConfig.from_dict(args['channel_config']), args['domain']['chainId']).lower()
        self.db.execute('INSERT INTO allowance_deposits VALUES(?,?,?,?,?,?) ON CONFLICT(replay_key) DO UPDATE SET state=excluded.state',
                        (key, channel, identifier, str(args['message']['value']), canonical(args), 'cancelled'))

    def challenge(self, wallet=None, chain=None, origin=None, *, force=False):
        row = self.db.execute('SELECT challenge,challenge_at,body FROM allowance_accounting WHERE id=1').fetchone()
        now = int(time.time())
        if row and row[0] and row[1] > now - 60:
            return row[0]
        if row and row[2]:
            body = json.loads(row[2])
            same_scope = ((wallet is None or body['wallet_address'] == wallet.lower())
                          and (chain is None or body['network'] == f'eip155:{chain}')
                          and (origin is None or body['service_origin'] == origin))
            if not force and same_scope and body['expires_at'] > now + 10:
                return None
        value = secrets.token_hex(32)
        self.db.execute('INSERT INTO allowance_accounting(id,challenge,challenge_at) VALUES(1,?,?) '
                        'ON CONFLICT(id) DO UPDATE SET challenge=excluded.challenge,challenge_at=excluded.challenge_at', (value, now))
        return value

    def accept_accounting(self, receipt, wallet, chain, origin):
        from x402.mechanisms.evm.batch_settlement.constants import BATCH_SETTLEMENT_ADDRESS

        from src.custody.service_authority import terms
        from src.custody.spending_approvals import SpendingApprovals
        from src.services.x402_inspection import TOKENS
        if not isinstance(receipt, dict) or set(receipt) != {'body', 'signature'}:
            raise ValueError('Invalid accounting receipt')
        if len(canonical(receipt)) > 220_000:
            raise ValueError('Accounting receipt exceeds limit')
        body = receipt['body']
        if not isinstance(body, dict) or set(body) != {'version', 'service_origin', 'wallet_address', 'network', 'receiver', 'asset', 'escrow', 'challenge', 'issued_at', 'expires_at', 'channels'}:
            raise ValueError('Invalid accounting fields')
        version = body.get('version')
        domain = RECOVERY_DOMAIN if type(version) is int and version == 2 else DOMAIN
        SpendingApprovals(self.policy)._receipt_key().verify(bytes.fromhex(receipt['signature']), (domain + canonical(body)).encode('ascii'))
        challenge = self.db.execute('SELECT challenge,challenge_at FROM allowance_accounting WHERE id=1').fetchone()
        now = int(time.time())
        if (not challenge or not challenge[0] or body['challenge'] != challenge[0] or challenge[1] < now - 60
                or type(body['issued_at']) is not int or type(body['expires_at']) is not int
                or body['issued_at'] > now + 5 or not now < body['expires_at'] <= body['issued_at'] + 60
                or body['issued_at'] < challenge[1] - 5):
            raise ValueError('Accounting challenge expired or changed')
        service = terms(self.policy)
        if (type(body['version']) is not int or body['version'] not in {1, 2} or body['service_origin'] != origin or body['wallet_address'] != wallet.lower()
                or body['network'] != f'eip155:{chain}' or body['receiver'].lower() != service['pay_to'].lower()
                or body['asset'].lower() != TOKENS[f'eip155:{chain}'].lower()
                or body['escrow'].lower() != BATCH_SETTLEMENT_ADDRESS.lower()
                or not isinstance(body['channels'], list) or len(body['channels']) > 100):
            raise ValueError('Accounting receipt differs from protected wallet and service')
        seen = set()
        for channel in body['channels']:
            key = channel.get('channelId', '').lower()
            if not re.fullmatch(r'0x[0-9a-f]{64}', key) or key in seen or (channel.get('state') == 'unavailable' and version != 2):
                raise ValueError('Invalid or partial accounting channels')
            from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
            from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id
            config = ChannelConfig.from_dict(channel['channelConfig'])
            if (compute_channel_id(config, chain).lower() != key or config.payer.lower() != wallet.lower()
                    or config.receiver.lower() != body['receiver'].lower() or config.token.lower() != body['asset'].lower()
                    or channel.get('escrow', '').lower() != body['escrow'].lower()):
                raise ValueError('Accounting channel differs from its signed scope')
            funding_fields = {'fundingState', 'fundingTransaction', 'fundingObservedAt'}
            present = funding_fields.intersection(channel)
            if present and (present != funding_fields
                            or channel['fundingState'] not in {'included', 'confirmed', 'review'}
                            or not isinstance(channel['fundingTransaction'], str)
                            or not re.fullmatch(r'0x[0-9a-fA-F]{64}', channel['fundingTransaction'])
                            or type(channel['fundingObservedAt']) is not int
                            or not 0 <= channel['fundingObservedAt'] <= body['issued_at']):
                raise ValueError('Invalid accounting funding evidence')
            # Signed accounting describes provisional credit; only independent
            # finalized chain evidence can confirm an allowance deposit.
            seen.add(key)
            unavailable = channel.get('state') == 'unavailable'
            if unavailable and (channel.get('canAuthorize') is not False or 'balance' in channel or 'totalClaimed' in channel):
                raise ValueError('Unavailable accounting channel cannot claim verified balances')
            names = ('chargedCumulativeAmount', 'reservedAmount') if unavailable else ('chargedCumulativeAmount', 'reservedAmount', 'balance', 'totalClaimed')
            if version == 2:
                names += ('signedMaxClaimable',)
            for name in names:
                value = channel.get(name)
                if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]*', value) or len(value) > 39:
                    raise ValueError('Invalid accounting amount')
            charged = int(channel['chargedCumulativeAmount'])
            if version == 2 and int(channel['signedMaxClaimable']) < charged + int(channel['reservedAmount']):
                raise ValueError('Recovery signing ceiling is below outstanding obligations')
            if unavailable:
                old = self.db.execute('SELECT charged FROM allowance_charge_watermarks WHERE channel_id=?', (key,)).fetchone()
                if old and charged < int(old[0]):
                    raise ValueError('Accounting charge watermark moved backwards')
                continue
            fee, tools = charge_parts(channel)
            old_fee = self.db.execute('SELECT charged FROM allowance_funding_watermarks WHERE channel_id=?', (key,)).fetchone()
            old_total = self.db.execute('SELECT charged FROM allowance_charge_watermarks WHERE channel_id=?', (key,)).fetchone()
            previous_fee = int(old_fee[0]) if old_fee else 0
            if fee < previous_fee or (old_total and tools < int(old_total[0]) - previous_fee):
                raise ValueError('Accounting charge category watermark moved backwards')
            old = self.db.execute('SELECT charged FROM allowance_charge_watermarks WHERE channel_id=?', (key,)).fetchone()
            if old and charged < int(old[0]):
                raise ValueError('Accounting charge watermark moved backwards')
        old_body = self.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
        prior_body = json.loads(old_body[0]) if old_body and old_body[0] else None
        old_keys = ({item['channelId'].lower() for item in prior_body['channels']}
                    if prior_body and prior_body['wallet_address'] == wallet.lower() and prior_body['network'] == f'eip155:{chain}' else set())
        if not old_keys <= seen:
            raise ValueError('Accounting snapshot omitted recorded channels')
        known_funded = self.components(wallet, chain)['known_funded']
        for channel in body['channels']:
            identifier = channel['channelId'].lower()
            from src.custody.allocation_scope import bind_channel
            bind_channel(self.db, identifier, channel['channelConfig'], chain)
            old = self.db.execute('SELECT amount FROM allowance_observed_channels WHERE channel_id=?', (identifier,)).fetchone()
            # Freeze unexplained exposure against the funded journal *at this
            # observation*. A future new deposit cannot erase an old external
            # allocation merely by increasing known_funded.
            known = known_funded.get(identifier, 0)
            unexplained = max(0, max(int(channel.get('balance', '0')), int(channel['chargedCumulativeAmount']), int(channel.get('signedMaxClaimable', '0'))) - known)
            observed = max(unexplained, int(old[0]) if old else 0)
            self.db.execute('INSERT INTO allowance_observed_channels VALUES(?,?) ON CONFLICT(channel_id) DO UPDATE SET amount=excluded.amount', (identifier, str(observed)))
            if channel.get('state') == 'unavailable':
                self.db.execute('INSERT INTO allowance_charge_watermarks VALUES(?,?) ON CONFLICT(channel_id) DO UPDATE SET charged=excluded.charged',
                                (identifier, channel['chargedCumulativeAmount']))
                continue
            self.db.execute('INSERT INTO allowance_funding_watermarks VALUES(?,?) ON CONFLICT(channel_id) DO UPDATE SET charged=excluded.charged',
                            (identifier, str(charge_parts(channel)[0])))
            self.db.execute('INSERT INTO allowance_charge_watermarks VALUES(?,?) ON CONFLICT(channel_id) DO UPDATE SET charged=excluded.charged',
                            (channel['channelId'].lower(), channel['chargedCumulativeAmount']))
        self.db.execute('UPDATE allowance_accounting SET challenge=NULL,body=? WHERE id=1', (canonical(body),))

    def reconcile_returns(self, wallet):
        """Reconcile one retained channel per refresh, with a fair durable cursor.

        Channel selection never changes the identity of an old deposit. A slow
        or unavailable channel cannot multiply the existing RPC time budget or
        cause balances from another channel to release its allocation.
        """
        from src.config import app_config
        from src.custody.accounting_chain import chain_context, read_balances
        network = str(app_config.X402_NETWORK)
        if network not in {'eip155:84532', 'eip155:8453'}:
            raise ValueError('Unsupported return reconciliation network')
        chain = int(network.split(':')[1])
        scope = f'{chain}:{wallet.lower()}'
        saved_cursor = self.db.execute('SELECT channel_id FROM allowance_return_scan WHERE scope=?', (scope,)).fetchone()
        cursor = saved_cursor[0] if saved_cursor else ''
        query = ("SELECT channel_id FROM allowance_deposits WHERE state='confirmed' "
                 "AND lower(json_extract(request,'$.wallet_address'))=? "
                 "AND json_extract(request,'$.domain.chainId')=? AND channel_id>? "
                 "GROUP BY channel_id ORDER BY channel_id LIMIT 1")
        selected = self.db.execute(query, (wallet.lower(), chain, cursor)).fetchone()
        if selected is None and cursor:
            selected = self.db.execute(query, (wallet.lower(), chain, '')).fetchone()
        if selected is None:
            return
        channel = selected[0]
        # The caller retains this cursor even when its balance refresh reports
        # unavailable; no monetary state is released by advancing the scan.
        self.db.execute('INSERT INTO allowance_return_scan VALUES(?,?) ON CONFLICT(scope) '
                        'DO UPDATE SET channel_id=excluded.channel_id', (scope, channel))
        records = self.db.execute('SELECT amount,state,request FROM allowance_deposits WHERE channel_id=?', (channel,)).fetchall()
        service = None
        for _amount, _state, raw in records:
            args = json.loads(raw)
            config = args['channel_config']
            if (args['wallet_address'].lower() != wallet.lower() or args['domain']['chainId'] != chain
                    or deposit_identity(args, historical=True)[1] != channel):
                raise ValueError('Return evidence differs from retained deposit identity')
            candidate = dict(pay_to=config['receiver'], receiver_authorizer=config['receiverAuthorizer'],
                             withdraw_delay_seconds=config['withdrawDelay'], channel_salt=config['salt'])
            if service is not None and candidate != service:
                raise ValueError('Retained channel terms disagree')
            service = candidate
        if chain_context(wallet, service)[2] != channel:
            raise ValueError('Return reader differs from retained channel')
        rows = [(amount, state) for amount, state, _request in records]
        if not rows or any(state not in {'confirmed', 'cancelled', 'expired_unused'} for _amount, state in rows):
            return
        confirmations = self.db.execute("SELECT c.block_number FROM allowance_deposits d LEFT JOIN allowance_confirmations c ON c.identifier=d.identifier WHERE d.channel_id=? AND d.state='confirmed'", (channel,)).fetchall()
        if not confirmations or any(block is None for block, in confirmations):
            return  # Legacy confirmation must regain exact finality evidence first.
        gross = sum(int(amount) for amount, state in rows if state == 'confirmed')
        evidence = read_balances(wallet, service, finalized=True)
        # Contract balance includes amounts already claimed, so collection itself
        # cannot be mistaken for a return. Unknown external funding only reduces
        # the provable return; it never creates free capacity.
        if evidence['block_number'] < max(block for block, in confirmations):
            raise ValueError('Finalized return observation predates a confirmed deposit')
        returned = max(0, gross - evidence['escrow_deposited_micro_usd'])
        old = self.db.execute('SELECT returned,block_number FROM allowance_channel_returns WHERE channel_id=?', (channel,)).fetchone()
        if old and (returned < int(old[0]) or evidence['block_number'] < old[1]):
            raise ValueError('Finalized return evidence conflicts with prior reconciliation')
        self.db.execute('INSERT INTO allowance_channel_returns VALUES(?,?,?) ON CONFLICT(channel_id) DO UPDATE '
                        'SET returned=excluded.returned,block_number=excluded.block_number',
                        (channel, str(returned), evidence['block_number']))

    def expire(self, identifier):
        from eth_abi import decode, encode
        from eth_utils import keccak

        from src.custody.accounting_chain import PublicChain
        from src.custody.batch import bytes32
        row = self.db.execute('SELECT request,state FROM allowance_deposits WHERE identifier=?', (identifier,)).fetchone()
        if not row or row[1] == 'confirmed':
            raise ValueError('Deposit cannot be expired without its original unresolved allocation')
        if row[1] == 'expired_unused':
            return
        args = json.loads(row[0])
        replay_key, _channel, _value = deposit_identity(args, historical=True)
        if self.db.execute('SELECT 1 FROM allowance_migration_unknown WHERE replay_key=?', (replay_key,)).fetchone():
            raise ValueError('Historical signed deposit terms are incomplete; preserve the allocation')
        rpc = PublicChain(args['domain']['chainId'])
        if int(rpc('eth_chainId', []), 16) != args['domain']['chainId']:
            raise ValueError('Wrong chain for deposit expiry')
        block = rpc('eth_getBlockByNumber', ['finalized', False])
        if not block or int(block['timestamp'], 16) <= args['message']['validBefore']:
            raise ValueError('Deposit has not expired at a finalized block')
        data = '0x' + keccak(text='authorizationState(address,bytes32)')[:4].hex() + encode(
            ['address', 'bytes32'], [args['wallet_address'], bytes.fromhex(bytes32(args['message']['nonce'])[2:])]).hex()
        used = rpc('eth_call', [{'to': args['domain']['verifyingContract'], 'data': data},
                               {'blockHash': block['hash'], 'requireCanonical': True}])
        if decode(['bool'], bytes.fromhex(used.removeprefix('0x')))[0]:
            raise ValueError('Consumed deposit nonce requires original transaction recovery')
        self.db.execute("UPDATE allowance_deposits SET state='expired_unused' WHERE identifier=?", (identifier,))
        self.policy._record('expire_escrow', digest(args), 'finalized_unused')

    def snapshot(self, wallet=None, chain=None):
        from src.custody.allocation_scope import channel_owner
        target = self.scope(wallet, chain)
        parts, total = self.components(wallet, chain), self.total(wallet, chain)
        row = self.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
        body = json.loads(row[0]) if row and row[0] else None
        fresh = body and body['expires_at'] > int(time.time()) and target == (body['wallet_address'], int(body['network'].split(':')[1]))
        accounting_state = ('not_checked' if not body else 'wallet_mismatch'
                            if target != (body['wallet_address'], int(body['network'].split(':')[1]))
                            else 'current' if fresh else 'stale')
        complete = fresh and all(item.get('state') != 'unavailable' for item in body['channels'])
        actual = sum(int(item['chargedCumulativeAmount']) for item in body['channels']) if complete else None
        reserved = sum(int(item['reservedAmount']) for item in body['channels']) if complete else None
        # Initial deposit vouchers can authorize zero before a channel exists.
        # Keep their signing history, but require channel accounting only for
        # positive high-water exposure or a confirmed deposit.
        required_channels = {channel for channel, value in parts['vouchers'].items() if value > 0}
        required_channels |= {channel for channel, in self.db.execute("SELECT DISTINCT channel_id FROM allowance_deposits WHERE state='confirmed'") if target is not None and channel_owner(self.db, channel) == target}
        observed_channels = {item['channelId'].lower() for item in body['channels']} if fresh else set()
        from src.custody.funding_provenance import verified
        external_funding = verified(self, parts, body) if fresh else {}
        verified_external = sum(external_funding.values())
        if parts['direct'] or parts['external'] != verified_external or parts['unattributed'] or not required_channels <= observed_channels:
            actual = None  # Batch evidence does not account for direct payments.
        funding_charges = sum(charge_parts(item)[0] for item in body['channels']) if actual is not None else None
        tool_spent = actual - funding_charges if actual is not None else None
        funded_total = parts['confirmed'] + verified_external
        escrow = max(0, funded_total - actual) if actual is not None and actual <= funded_total else None
        state = 'verified' if escrow is not None else 'accounting_unavailable'
        if parts['committed'] > total:
            state = 'overallocated'
        # Presentation-only subtotals. Never substitute these for the complete
        # accounting above or use them to release authorization exposure.
        verified_channels = []
        if fresh:
            returns = dict(self.db.execute('SELECT channel_id,returned FROM allowance_channel_returns'))
            for item in body['channels']:
                if item.get('state') == 'unavailable':
                    continue
                channel = item['channelId'].lower()
                deposits = self.db.execute("SELECT amount FROM allowance_deposits WHERE channel_id=? AND state='confirmed'", (channel,)).fetchall()
                funded = sum(int(value) for value, in deposits) - int(returns.get(channel, 0)) + external_funding.get(channel, 0)
                charged = int(item['chargedCumulativeAmount'])
                # Admission state is not evidence that signed balances vanished.
                # Reviewed/pending/withdrawing credit remains allocated, while
                # its restriction is shown separately and never grants signing.
                if (not deposits and channel not in external_funding) or funded < charged or item.get('state') not in {'ready', 'review', 'pending', 'withdrawing'}:
                    continue
                fee, tools = charge_parts(item)
                verified_channels.append(dict(channel_id=channel, escrow_micro_usd=funded-charged,
                                              tool_spent_micro_usd=tools, funding_charges_micro_usd=fee,
                                              state=item['state']))
        display = dict(channel_count=len(verified_channels),
                       missing_channel_count=len(required_channels-observed_channels),
                       escrow_micro_usd=sum(c['escrow_micro_usd'] for c in verified_channels),
                       tool_spent_micro_usd=sum(c['tool_spent_micro_usd'] for c in verified_channels),
                       funding_charges_micro_usd=sum(c['funding_charges_micro_usd'] for c in verified_channels),
                       review_channel_count=sum(c['state'] == 'review' for c in verified_channels),
                       restricted_escrow_micro_usd=sum(c['escrow_micro_usd'] for c in verified_channels if c['state'] != 'ready')) if verified_channels else None
        return dict(state=state, total_micro_usd=total, committed_micro_usd=parts['committed'],
                    unallocated_micro_usd=max(0, total-parts['committed']),
                    pending_deposit_micro_usd=parts['pending'], escrow_allocation_micro_usd=escrow,
                    direct_exposure_micro_usd=parts['direct'], actual_spent_micro_usd=actual,
                    exposure_hold_micro_usd=parts['legacy'] + parts['uncovered'] + parts['external'] - verified_external + parts['unattributed'],
                    verified_external_funding_micro_usd=verified_external,
                    unattributed_hold_micro_usd=parts['unattributed'],
                    wallet_address=target[0] if target else None, chain_id=target[1] if target else None,
                    reserved_micro_usd=reserved, gross_charges_micro_usd=actual,
                    tool_spent_micro_usd=tool_spent, funding_charges_micro_usd=funding_charges, refunds_micro_usd=None,
                    accounting_checked_at=body['issued_at'] if body else None,
                    accounting_state=accounting_state,
                    verified_channel_subtotals=display)


def charge_parts(channel):
    """Historical snapshots contain only tool charges; new snapshots bind both categories."""
    total = int(channel['chargedCumulativeAmount'])
    fields = ('fundingChargedCumulativeAmount', 'toolChargedCumulativeAmount')
    if not any(field in channel for field in fields):
        return 0, total
    for field in fields:
        value = channel.get(field)
        if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]*', value) or len(value) > 39:
            raise ValueError('Invalid charge-category accounting')
    fee, tools = (int(channel[field]) for field in fields)
    if fee + tools != total:
        raise ValueError('Funding and tool charges do not match total billing')
    return fee, tools
