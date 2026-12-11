"""Ownership evidence for the retained, installation-wide monetary journals.

Never infer an owner from the selected wallet. Unknown historical exposure is
retained against every allowance until exact custody-owned evidence identifies it.
The usage/signature/slot journals are not rewritten by this additive migration.
"""
from __future__ import annotations

import json
import re


def identity(wallet, chain):
    if not isinstance(wallet, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet):
        raise ValueError('Invalid allocation wallet')
    if type(chain) is not int or chain <= 0:
        raise ValueError('Invalid allocation chain')
    return wallet.lower(), chain


def selected(policy, wallet=None, chain=None):
    rules = [policy.settings[k] for k in ('x402', 'x402_batch') if policy.settings.get(k)]
    if wallet is None:
        scopes = {identity(r['wallet_address'], r['chain_id']) for r in rules}
        if len(scopes) > 1:
            raise ValueError('Payment policies disagree on allocation scope')
        return next(iter(scopes), None)
    if chain is None:
        chains = {r['chain_id'] for r in rules}
        if len(chains) != 1:
            raise ValueError('An explicit chain is required for allocation accounting')
        chain = chains.pop()
    return identity(wallet, chain)


def bind_channel(db, channel, config, chain):
    from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
    from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id
    owner = identity(config['payer'], chain)
    channel = channel.lower()
    if compute_channel_id(ChannelConfig.from_dict(config), chain).lower() != channel:
        raise ValueError('Allocation channel differs from ownership evidence')
    old = db.execute('SELECT wallet,chain FROM allowance_channel_owners WHERE channel_id=?', (channel,)).fetchone()
    if old and tuple(old) != owner:
        raise ValueError('Conflicting allocation channel ownership')
    db.execute('INSERT OR IGNORE INTO allowance_channel_owners VALUES(?,?,?)', (channel, *owner))


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS allowance_channel_owners ('
               'channel_id TEXT PRIMARY KEY, wallet TEXT NOT NULL, chain INTEGER NOT NULL)')
    # Original proposals remain durable even after a wallet/channel switch.
    from src.custody.allocation import deposit_identity
    for replay, channel, raw in db.execute('SELECT replay_key,channel_id,request FROM allowance_deposits').fetchall():
        args = json.loads(raw)
        key, computed, _amount = deposit_identity(args, historical=True)
        if key != replay or computed != channel or args['wallet_address'].lower() != args['channel_config']['payer'].lower():
            raise ValueError('Historical allocation ownership is inconsistent')
        bind_channel(db, channel, args['channel_config'], args['domain']['chainId'])
    # This body was verified before custody persisted it. It can establish
    # ownership after expiry, but cannot establish current balances or credit.
    row = db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    if row and row[0]:
        body = json.loads(row[0])
        chain = int(body['network'].removeprefix('eip155:'))
        for item in body['channels']:
            if item['channelConfig']['payer'].lower() != body['wallet_address']:
                raise ValueError('Historical accounting ownership is inconsistent')
            bind_channel(db, item['channelId'], item['channelConfig'], chain)


def owner(db, replay_key):
    match = re.fullmatch(r'(?:x402|batch-deposit):(0x[0-9a-f]{40}):([1-9][0-9]*):(0x)?[0-9a-f]{64}', replay_key)
    if match:
        return identity(match[1], int(match[2]))
    if replay_key.startswith('batch-voucher:'):
        row = db.execute('SELECT wallet,chain FROM allowance_channel_owners WHERE channel_id=?',
                         (replay_key.removeprefix('batch-voucher:').lower(),)).fetchone()
        return tuple(row) if row else None
    return None


def channel_owner(db, channel):
    return owner(db, 'batch-voucher:' + channel)


def usage(policy, scope, target):
    """Return selected and unassignable exposure without forgiving any residue."""
    row = policy.db.execute('SELECT amount FROM usage WHERE scope=?', (scope,)).fetchone()
    gross = int(row[0]) if row else 0
    rows = policy.db.execute('SELECT replay_key,reserved FROM slot_claims WHERE scope=?', (scope,)).fetchall()
    recorded = sum(int(amount) for _, amount in rows)
    if gross < recorded or any(int(amount) < 0 for _, amount in rows):
        raise ValueError('Allocation signing journal is inconsistent')
    unknown, own = gross - recorded, 0
    for key, amount in rows:
        who = owner(policy.db, key)
        if who is None:
            unknown += int(amount)
        elif who == target:
            own += int(amount)
    return own, unknown


def budget_usage(policy, scope, target):
    own, unknown = usage(policy, scope, target)
    value = own + unknown
    if scope == 'x402_deposits':
        # Validate the same global expiry invariant before applying a scoped
        # credit; expiry proves a nonce unused, never forgives a signed deposit.
        policy._global_budget_usage(scope)
        for key, reserved in policy.db.execute(
                "SELECT d.replay_key,s.reserved FROM allowance_deposits d JOIN slot_claims s ON s.replay_key=d.replay_key "
                "WHERE d.state='expired_unused' AND s.scope='x402_deposits'"):
            if owner(policy.db, key) in (None, target):
                value -= int(reserved)
    if value < 0:
        raise ValueError('Scoped allocation credit exceeds exposure')
    return value
