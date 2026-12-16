"""Human-only recovery of the server revision; never restores spending authority."""
from __future__ import annotations

import json
import re
import secrets
import time

from src.custody import receipt_transport, runtime
from src.custody.policy import canonical, digest

DOMAIN = 'Mangrove approval head v1\n'
FIELDS = {'version', 'wallet_address', 'chain_id', 'service_origin', 'challenge', 'revision', 'checked_at'}


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS spending_recovery_heads (
        scope TEXT PRIMARY KEY, base_revision TEXT NOT NULL,
        local_revision TEXT NOT NULL, snapshot TEXT NOT NULL)''')


def previous_revision(store, wallet, chain, local_revision):
    """Only select a previously verified ordering anchor, not a limit/permission."""
    row = store.db.execute('SELECT base_revision,local_revision,snapshot FROM spending_recovery_heads WHERE scope=?',
                           (store._scope(wallet, chain),)).fetchone()
    if not row or row[0] != digest(store.policy.approval_base_settings) or row[1] != local_revision:
        return local_revision
    body = json.loads(row[2])
    if body['service_origin'] != store._destination()[0] or body['wallet_address'] != wallet or body['chain_id'] != chain:
        return local_revision
    return body['revision'] if body['revision'] is not None else local_revision


def recover(store, identifier):
    runtime.require()
    record = store._get(identifier)
    if record['state'] != 'superseded':
        raise ValueError('Only a verified approval conflict can recover server history')
    if store.db.execute("SELECT 1 FROM spending_requests WHERE state='approved_pending_sync' "
                        "OR (state='pending' AND json_extract(request,'$.expires_at')>?) LIMIT 1",
                        (int(time.time()),)).fetchone():
        raise ValueError('Resolve the original pending approval before recovering history')
    request = record['request']
    wallet, chain = request['wallet_address'], request['chain_id']
    store._terms(wallet, chain)  # Existing independent wallet/network policy is still required.
    if store._destination()[0] != request['service_origin']:
        raise ValueError('Approval destination changed; review protected configuration')
    return _recover_head(store, wallet, chain)


def recover_for_enrollment(store, wallet, chain):
    """Read ordering metadata before first local approval, never old consent."""
    runtime.require()
    wallet = wallet.lower()
    store._terms(wallet, chain)
    if store._active(wallet, chain):
        return None
    if store.db.execute("SELECT 1 FROM spending_requests WHERE state='approved_pending_sync' "
                        "OR (state='pending' AND json_extract(request,'$.expires_at')>?) LIMIT 1",
                        (int(time.time()),)).fetchone():
        raise ValueError('Resolve the original approval before recovering enrollment history')
    return _recover_head(store, wallet, chain, allow_absent=True)


def _recover_head(store, wallet, chain, *, allow_absent=False):
    origin, endpoint = store._destination()
    active = store._active(wallet, chain)
    local_revision = active['revision'] if active else digest(store.policy.approval_base_settings)
    base_revision = digest(store.policy.approval_base_settings)
    challenge = secrets.token_hex(32)
    try:
        response = receipt_transport.post_json(endpoint.rsplit('/', 1)[0] + '/head', {
            'wallet_address': wallet, 'chain_id': chain, 'service_origin': origin, 'challenge': challenge,
        }, timeout_seconds=10)
        if response.status_code != 200:
            raise ValueError('Unavailable approval history')
        envelope = response.json()
        if not isinstance(envelope, dict) or set(envelope) != FIELDS | {'signature'}:
            raise ValueError('Invalid approval history fields')
        body = {k: envelope[k] for k in FIELDS}
        if (type(body['version']) is not int or body['version'] != 1
                or body['wallet_address'] != wallet or type(body['chain_id']) is not int or body['chain_id'] != chain
                or body['service_origin'] != origin or body['challenge'] != challenge
                or type(body['checked_at']) is not int or not -30 <= int(time.time()) - body['checked_at'] <= 120
                or not ((allow_absent and body['revision'] is None)
                        or (isinstance(body['revision'], str) and re.fullmatch(r'[0-9a-f]{64}', body['revision'])))
                or not isinstance(envelope['signature'], str) or not re.fullmatch(r'[0-9a-f]{128}', envelope['signature'])):
            raise ValueError('Invalid or absent approval history')
        store._receipt_key().verify(bytes.fromhex(envelope['signature']), (DOMAIN + canonical(body)).encode('ascii'))
    except Exception:
        # Do not expose server or cryptography exceptions; old approval and holds remain intact.
        raise ValueError('Server approval history could not be verified. Keep the original setup and retry recovery after checking the server.') from None
    # The daemon serializes human dispatch. Retain a second check for callers and future changes.
    latest = store._active(wallet, chain)
    if (digest(store.policy.approval_base_settings) != base_revision
            or (latest['revision'] if latest else base_revision) != local_revision):
        raise ValueError('Protected policy changed while recovering history; review again')
    with store.db:
        store.db.execute('INSERT INTO spending_recovery_heads VALUES(?,?,?,?) ON CONFLICT(scope) '
                         'DO UPDATE SET base_revision=excluded.base_revision,local_revision=excluded.local_revision,snapshot=excluded.snapshot',
                         (store._scope(wallet, chain), base_revision, local_revision, canonical(body)))
    return body
