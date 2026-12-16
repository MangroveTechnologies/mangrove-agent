"""Existing escrow selection and recovery using fresh custody-verified accounting.

Never discovers funds from unsigned agent input or changes a financial ledger.
"""
import json
import re
import time
import uuid

from src.custody import runtime
from src.custody.policy import canonical, digest


def inventory(guide, value):
    wallet = value.get('selected_wallet')
    if not wallet:
        return {'state': 'not_checked', 'channels': []}
    chain, origin = guide._context()
    row = guide.db.execute('SELECT body FROM allowance_accounting WHERE id=1').fetchone()
    body = json.loads(row[0]) if row and row[0] else None
    if (not body or body.get('wallet_address') != wallet.lower()
            or body.get('network') != f'eip155:{chain}' or body.get('service_origin') != origin
            or type(body.get('expires_at')) is not int or body['expires_at'] <= int(time.time())):
        return {'state': 'not_checked', 'channels': []}
    from src.custody.guided_setup import chain_context
    from src.custody.service_authority import terms
    service = terms(guide.policy)
    channels = []
    for item in body['channels']:
        config = item['channelConfig']
        salt = config.get('salt')
        if not isinstance(salt, str) or not re.fullmatch(r'0x[0-9a-f]{64}', salt):
            continue
        # Rebind every immutable field to today's protected service policy,
        # including authorizers and withdrawal delay, not just the payer.
        _, token, key = chain_context(wallet, {**service, 'channel_salt': salt})
        expected = dict(payer=wallet, payerAuthorizer=wallet, receiver=service['pay_to'],
                        receiverAuthorizer=service['receiver_authorizer'], token=token,
                        withdrawDelay=service['withdraw_delay_seconds'], salt=salt)
        if (item['channelId'].lower() != key.lower()
                or set(config) != set(expected)
                or any((str(config[k]).lower() != str(expected[k]).lower()) for k in expected)):
            continue
        if item.get('state') == 'unavailable':
            channels.append({'channel_id': key.lower(), 'salt': salt, 'state': 'unavailable',
                             'can_select': False, 'available_micro_usd': None})
            continue
        available = int(item['balance']) - int(item['chargedCumulativeAmount']) - int(item['reservedAmount'])
        ready = (item.get('state') == 'ready' and item.get('canAuthorize') is True
                 and item.get('withdrawRequestedAt') == 0 and available > 0)
        channels.append({'channel_id': key.lower(), 'salt': salt,
                         'state': item.get('state'), 'can_select': ready,
                         'available_micro_usd': max(0, available)})
    return {'state': 'verified', 'expires_at': body['expires_at'], 'channels': channels}


def select_existing(guide, identifier, channel_id, expected_token):
    runtime.require()
    identifier = str(uuid.UUID(identifier))
    value = guide._load()
    wallet = guide._wallet(value.get('selected_wallet'), backup=True).address.lower()
    chain, origin = guide._context()
    scope = digest({'wallet': wallet, 'chain': chain, 'origin': origin})
    selected = guide._selection(value, wallet)
    existing = guide.db.execute('SELECT selection FROM guided_channel_selections WHERE identifier=?', (identifier,)).fetchone()
    if existing:
        receipt = json.loads(existing[0])
        if (selected != receipt or receipt.get('source') != 'verified_accounting'
                or receipt.get('channel_id') != channel_id or receipt.get('wallet') != wallet
                or receipt.get('chain') != chain or receipt.get('origin') != origin
                or receipt.get('expected_token') != expected_token):
            raise ValueError('The original channel selection is no longer current')
        return guide.status()
    from src.custody.wallet_selection import current
    if (current(guide.policy) or {}).get('token') != expected_token:
        raise ValueError('Wallet selection changed; review again')
    old = value.get('plan')
    if old and old['state'] not in {'draft', 'ready'}:
        raise ValueError('Resolve the original setup before changing channels')
    if guide.db.execute("SELECT 1 FROM spending_requests WHERE state IN ('pending','approved_pending_sync') LIMIT 1").fetchone():
        raise ValueError('Resolve the pending spending approval before changing channels')
    candidates = inventory(guide, value)
    target = next((item for item in candidates['channels'] if item['channel_id'] == channel_id and item['can_select']), None)
    if not target:
        raise ValueError('Refresh balances and select a verified ready channel')
    selection = {'identifier': identifier, 'wallet': wallet, 'chain': chain, 'origin': origin,
                 'salt': target['salt'], 'previous_salt': selected['salt'] if selected else '0x' + '00' * 32,
                 'channel_id': channel_id, 'source': 'verified_accounting', 'expected_token': expected_token}
    value.setdefault('channel_selections', {})[scope] = selection
    value.update(plan=None, balance=None, accounting_refresh=None, selection_version=str(uuid.uuid4()))
    with guide.db:
        guide.db.execute('INSERT INTO guided_channel_selections VALUES(?,?,?,?)',
                         (identifier, canonical(selection), canonical(old) if old else None, int(time.time())))
        guide.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?) ON CONFLICT(id) DO UPDATE SET value=excluded.value',
                         (canonical(value),))
    return guide.status()


def recover_automatically(guide):
    """Reuse verified credit without creating funding or spending authority.

    Keep a usable selection stable. When recovery is needed, use the largest
    available channel, with its ID as a deterministic tie breaker. Pending setup
    and approval identities retain precedence over channel recovery.
    """
    runtime.require()
    value = guide._load()
    if not value.get('selected_wallet'):
        return False
    old = value.get('plan')
    if old and old['state'] != 'ready':
        return False
    if guide.db.execute("SELECT 1 FROM spending_requests WHERE state IN ('pending','approved_pending_sync') LIMIT 1").fetchone():
        return False
    candidates = inventory(guide, value)
    ready = [item for item in candidates['channels'] if item['can_select']]
    if not ready:
        return False
    selected = guide._selection(value, value['selected_wallet'])
    salt = selected['salt'] if selected else '0x' + '00' * 32
    if any(item['salt'] == salt for item in ready):
        return False
    from src.custody.wallet_selection import current
    token = (current(guide.policy) or {}).get('token')
    if not token:
        return False
    # A wallet without confirmed backup is never made usable by recovery.
    try:
        guide._wallet(value['selected_wallet'], backup=True)
    except ValueError:
        return False
    target = sorted(ready, key=lambda item: (-item['available_micro_usd'], item['channel_id']))[0]
    select_existing(guide, str(uuid.uuid4()), target['channel_id'], token)
    return True
