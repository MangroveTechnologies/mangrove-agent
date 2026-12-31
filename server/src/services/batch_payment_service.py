"""Client onboarding for server-managed escrow channels.

Only the independent custody administrator authorizes deposits. This service
prepares immutable requests, reuses existing funds and persists proofs before
sending them. It never collects money or decides tool billing.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
import time
import uuid

import httpx
from eth_abi import decode
from eth_utils import keccak, to_checksum_address
from x402.mechanisms.evm.batch_settlement.constants import (
    BATCH_SETTLEMENT_ADDRESS,
    ERC3009_DEPOSIT_COLLECTOR_ADDRESS,
    RECEIVE_AUTHORIZATION_TYPES,
    VOUCHER_TYPES,
)
from x402.mechanisms.evm.batch_settlement.encoding import build_erc3009_deposit_nonce
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id, get_batch_settlement_eip712_domain

from src.config import app_config
from src.custody.batch import bytes32, validate
from src.services import payment_operations, spend_service, wallet_manager
from src.services.batch_channels import ChannelUnavailable, ClientChannelStorage, amount
from src.services.payment_reconciliation_worker import ReadOnlyRPC, configured_urls
from src.shared.clients.mangrove import _payment_destination
from src.shared.errors import ValidationError
from src.shared.x402.config import get_network, get_payer_wallet
from src.shared.x402.siwx import SIWX_HEADER, build_siwx_header

MINIMUM_DEPOSIT = 5_000_000
FUNDING_CHARGE = 1
STANDALONE_FUNDING = 'standalone_funding'
LEGACY_CHANNEL_SALT = '0x' + '00' * 32


def selected_channel_salt(wallet, network, *, expected=None):
    """Read human-selected channel identity, never generate it from a tool call.

    This selection is public metadata owned by custody. All old deposit and
    voucher recovery paths continue using their saved exact channel config.
    """
    from src.custody import client
    salt = LEGACY_CHANNEL_SALT
    verified_selection = False
    if client.configured():
        snapshot = client.call('guided_setup_status', {})
        endpoint = httpx.URL(_endpoint('channel-status'))
        if not isinstance(snapshot, dict):
            raise ChannelUnavailable('Protected channel selection is unavailable.')
        try:
            origin = httpx.URL(snapshot.get('service_origin') or '')
        except (httpx.InvalidURL, TypeError):
            raise ChannelUnavailable('Protected channel selection has an invalid service identity.') from None
        if (str(snapshot.get('selected_wallet', '')).lower() != wallet.lower()
                or f"eip155:{snapshot.get('chain_id')}" != network
                or (origin.scheme, origin.host, origin.port) != (endpoint.scheme, endpoint.host, endpoint.port)):
            raise ChannelUnavailable('Protected channel selection does not match this wallet and service.')
        salt = snapshot.get('channel_salt', LEGACY_CHANNEL_SALT)
        verified_selection = snapshot.get('channel_selection_source') == 'verified_accounting'
    if not isinstance(salt, str) or not re.fullmatch(r'0x[0-9a-f]{64}', salt):
        raise ChannelUnavailable('Protected channel selection is invalid.')
    if salt != LEGACY_CHANNEL_SALT and network != 'eip155:84532' and not verified_selection:
        raise ChannelUnavailable('Separate test channels are restricted to Base Sepolia.')
    if expected is not None and expected != salt:
        raise ChannelUnavailable('Channel selection changed; recover the saved setup without replacing it.')
    return salt


def deposit_amount(value):
    """Parse human USDC without floats, rounding or exponent notation."""
    value = '5' if value is None else value
    if not isinstance(value, str) or not re.fullmatch(r'(0|[1-9][0-9]{0,32})(\.[0-9]{1,6})?', value):
        raise ChannelUnavailable('Enter a USDC amount with at most six decimal places.')
    whole, _, fraction = value.partition('.')
    atomic = int(whole) * 1_000_000 + int(fraction.ljust(6, '0'))
    if not MINIMUM_DEPOSIT <= atomic < 2**128:
        raise ChannelUnavailable('Deposit must be at least 5 USDC and fit the escrow amount limit.')
    return atomic


def enabled():
    return getattr(app_config, 'X402_BATCH_ENABLED', False) is True


def _endpoint(path):
    base = _payment_destination(app_config)['base_url'].rstrip('/')
    url = httpx.URL(base + '/x402/' + path)
    if (url.userinfo or url.query or url.fragment or not url.host
            or (url.scheme != 'https' and not (url.scheme == 'http' and url.host in {'localhost', '127.0.0.1', '::1'}))):
        raise ValidationError('Batch payment service requires the configured HTTPS or loopback MangroveAI endpoint.')
    return str(url)


def request(method, path, *, headers=None, params=None, json_body=None):
    """Bounded request; no redirects, environment credentials or response logging."""
    url = str(httpx.URL(_endpoint(path)).copy_merge_params(params or {}))
    identity = {SIWX_HEADER: build_siwx_header(url)}
    with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
        with client.stream(method, url, headers={**identity, **(headers or {})},
                           **({'json': json_body} if json_body is not None else {})) as response:
            try:
                data = bytearray()
                deadline = time.monotonic() + 15
                for chunk in response.iter_bytes():
                    data.extend(chunk)
                    if len(data) > 1_048_576 or time.monotonic() > deadline:
                        raise ChannelUnavailable('Channel service response exceeded its size or time limit.')
                try:
                    body = json.loads(data)
                except (ValueError, RecursionError):
                    raise ChannelUnavailable('Channel service returned invalid status.') from None
                if not isinstance(body, dict):
                    raise ChannelUnavailable('Channel service returned invalid status.')
                return response.status_code, body
            except ChannelUnavailable as error:
                # Preserve bounded observation only. Callers still receive the
                # same failure, never a success/not-found fallback or raw body.
                error.upstream_status = response.status_code
                error.upstream_body_unreadable = True
                raise


def _identity():
    if not enabled():
        raise ChannelUnavailable('Batch settlement is disabled.')
    wallet = get_payer_wallet()
    if not wallet:
        raise ChannelUnavailable('Select a payment wallet before configuring escrow.')
    network = get_network()
    if network not in {'eip155:8453', 'eip155:84532'}:
        raise ChannelUnavailable('Unsupported batch payment network.')
    return to_checksum_address(wallet), network


def channel_chain_state(channel_id, network):
    """Read finalized escrow state at a single pinned block, with explicit RPC config."""
    urls = configured_urls()
    if network not in urls:
        raise ChannelUnavailable('Configure the test-network reconciliation RPC before using escrow.')
    rpc = ReadOnlyRPC(urls[network])
    try:
        if int(rpc('eth_chainId', []), 16) != int(network.split(':')[1]):
            raise ChannelUnavailable('Escrow RPC returned the wrong chain.')
        block = rpc('eth_getBlockByNumber', ['finalized', False])
        if not isinstance(block, dict) or not block.get('number') or not block.get('hash'):
            raise ChannelUnavailable('Finalized escrow state is unavailable.')
        def call(function, types):
            data = '0x' + keccak(text=function)[:4].hex() + bytes32(channel_id)[2:]
            result = rpc('eth_call', [{'to': BATCH_SETTLEMENT_ADDRESS, 'data': data},
                                     {'blockHash': block['hash'], 'requireCanonical': True}])
            return decode(types, bytes.fromhex(result.removeprefix('0x')))
        balance, claimed = call('channels(bytes32)', ['uint128', 'uint128'])
        _withdraw_amount, withdrawal = call('pendingWithdrawals(bytes32)', ['uint128', 'uint40'])
        return {'balance': str(balance), 'totalClaimed': str(claimed), 'withdrawRequestedAt': withdrawal,
                'observedBlock': block['number'], 'observedTimestamp': int(block['timestamp'], 16),
                'withdrawAmount': str(_withdraw_amount)}
    finally:
        rpc.close()


def confirm_deposit_transaction(transaction, args, channel_id, network, *, rpc=None):
    """Require this nonce and channel deposit in one finalized canonical receipt."""
    return _verify_deposit_transaction(transaction, args, channel_id, network, rpc=rpc, finalized=True)


def verify_included_deposit_transaction(transaction, args, channel_id, network, *, rpc=None):
    """Verify exact successful canonical inclusion without claiming finality."""
    return _verify_deposit_transaction(transaction, args, channel_id, network, rpc=rpc, finalized=False)


def _verify_deposit_transaction(transaction, args, channel_id, network, *, rpc, finalized):
    transaction = bytes32(transaction)
    if rpc is None:
        urls = configured_urls()
        if network not in urls:
            raise ChannelUnavailable('Configure the network reconciliation RPC before using escrow.')
        rpc = ReadOnlyRPC(urls[network])
    try:
        if int(rpc('eth_chainId', []), 16) != args['domain']['chainId']:
            raise ChannelUnavailable('Escrow RPC returned the wrong chain.')
        receipt = rpc('eth_getTransactionReceipt', [transaction])
        final = rpc('eth_getBlockByNumber', ['finalized', False]) if finalized else None
        if (not receipt or receipt.get('transactionHash', '').lower() != transaction or receipt.get('status') != '0x1'
                or finalized and (not final or int(receipt['blockNumber'], 16) > int(final['number'], 16))):
            raise ChannelUnavailable('Deposit is awaiting successful finalized chain confirmation.' if finalized
                                     else 'Exact successful deposit inclusion is unavailable.')
        canonical = rpc('eth_getBlockByNumber', [receipt['blockNumber'], False])
        if not canonical or canonical['hash'].lower() != receipt['blockHash'].lower():
            raise ChannelUnavailable('Deposit receipt is not on the canonical chain.')
        authorization_topic = '0x' + keccak(text='AuthorizationUsed(address,bytes32)').hex()
        deposit_topic = '0x' + keccak(text='Deposited(bytes32,address,uint128,uint128)').hex()
        authorizer_topic = '0x' + args['wallet_address'][2:].lower().rjust(64, '0')
        authorization_found = deposit_found = False
        for log in receipt.get('logs', []):
            if log.get('removed') or log.get('transactionHash', '').lower() != transaction:
                continue
            topics = [t.lower() for t in log.get('topics', [])]
            if (log.get('address', '').lower() == args['domain']['verifyingContract'].lower()
                    and topics == [authorization_topic, authorizer_topic, bytes32(args['message']['nonce'])]):
                authorization_found = True
            if (log.get('address', '').lower() == BATCH_SETTLEMENT_ADDRESS.lower()
                    and len(topics) == 3 and topics[:2] == [deposit_topic, bytes32(channel_id)]):
                deposited, _balance = decode(['uint128', 'uint128'], bytes.fromhex(log['data'].removeprefix('0x')))
                deposit_found = deposited == args['message']['value']
        if not authorization_found or not deposit_found:
            raise ChannelUnavailable('Receipt does not prove this exact authorized escrow deposit.')
        return transaction
    finally:
        rpc.close()


def status(*, accounting=False):
    if not enabled():
        return {'enabled': False, 'state': 'disabled', 'channels': []}
    wallet, network = _identity()
    from src.custody import client
    challenge = None
    recovery = False
    if accounting and client.configured():
        protected = client.call('guided_setup_status', {})
        if (protected.get('selected_wallet', '').lower() != wallet.lower()
                or f"eip155:{protected.get('chain_id')}" != network):
            raise ChannelUnavailable('Wallet changed before payment accounting verification.')
        challenge = protected.get('accounting_challenge')
        recovery = protected.get('recovery_receipt_version') == 2
    if challenge:
        params = {'challenge': challenge}
        if recovery:
            params['recovery'] = '1'
        code, body = request('GET', 'channel-status', params=params)
    else:
        code, body = request('GET', 'channel-status')
    if code != 200 or body.get('network') != network or body.get('escrow', '').lower() != BATCH_SETTLEMENT_ADDRESS.lower():
        raise ChannelUnavailable('Cannot verify existing escrow funds. No new deposit should be requested.')
    channels = body.get('channels')
    if not isinstance(channels, list) or len(channels) > 100:
        raise ChannelUnavailable('Invalid channel inventory.')
    verified_channels = {}
    if challenge:
        receipt = body.get('recovery_receipt' if recovery else 'accounting_receipt')
        if not isinstance(receipt, dict):
            raise ChannelUnavailable('Fresh signed payment accounting is unavailable.')
        # Custody validates identity, challenge, expiry, signature and holds.
        # No local balance or cached UI state can replace this verification.
        client.call('guided_accounting_report', {'receipt': receipt})
        if recovery and receipt.get('body', {}).get('version') == 2:
            verified_channels = {item['channelId'].lower(): item
                                 for item in receipt['body']['channels']}
    for item in channels:
        config = item['channelConfig']
        chain_id = int(network.split(':')[1])
        key = compute_channel_id(ChannelConfig.from_dict(config), network)
        validate(domain=get_batch_settlement_eip712_domain(chain_id), types=VOUCHER_TYPES, primary_type='Voucher',
                 message={'channelId': key, 'maxClaimableAmount': 0}, wallet_address=wallet, channel_config=config)
        if (item.get('channelId', '').lower() != key.lower()
                or config['receiver'].lower() != body['receiver'].lower()
                or config['token'].lower() != body['asset'].lower()):
            raise ChannelUnavailable('Channel inventory identity mismatch.')
        if item.get('state') in {'ready', 'withdrawing'}:
            snapshot = {**item, 'network': network}
            verified = verified_channels.get(key.lower())
            if verified and verified.get('state') != 'unavailable':
                # Only custody-accepted signed evidence can seed a missing
                # client's issued ceiling. No signature is recreated here.
                snapshot['recoveredSignedMaxClaimable'] = verified['signedMaxClaimable']
            ClientChannelStorage().reconcile(network, config, snapshot)
    with spend_service._budget_transaction() as conn:
        pending = conn.execute("SELECT d.id,d.state,d.channel_id,c.config_json,c.network FROM x402_batch_deposits d "
                               "JOIN x402_batch_channels c ON c.channel_id=d.channel_id WHERE d.state NOT IN ('confirmed','expired','cancelled')").fetchall()
    pending = [{'depositId': row['id'], 'state': row['state'], 'channelId': row['channel_id']} for row in pending
               if row['network'] == network and json.loads(row['config_json'])['payer'].lower() == wallet.lower()]
    return {'enabled': True, **body, 'pendingDeposits': pending}


def included_funding_ready(channel_id, snapshot):
    """Admission needs fresh server evidence AND an independently verified deposit.

    Neither a posted signature nor an arbitrary ready channel can unlock a saved
    deposit. No funds are added here: the verified channel balance already includes
    the deposit. Expiry, replacement and signing remain separate guarded paths.
    """
    if not snapshot or snapshot.get('state') != 'ready' or snapshot.get('canAuthorize') is not True:
        return False
    phase = snapshot.get('fundingState')
    observed = snapshot.get('fundingObservedAt')
    with spend_service._budget_transaction() as conn:
        row = conn.execute("SELECT d.id,d.state,e.transaction_hash,e.verified_at,e.quarantined "
            "FROM x402_batch_deposits d LEFT JOIN x402_batch_included_funding e ON e.deposit_id=d.id "
            "WHERE d.channel_id=? AND d.state NOT IN ('confirmed','expired','cancelled')", (channel_id,)).fetchone()
    if row is None or row['state'] not in {'signed', 'submitted'} or row['quarantined']:
        return False
    if phase is None:
        # The backend omits provisional metadata after finality. Reconcile the
        # original receipt before treating that omission as an ordinary channel.
        return observe_deposit(row['id']).get('state') == 'confirmed'
    if (phase not in {'included', 'confirmed'} or type(observed) not in {int, float}
            or not 0 <= time.time() - observed <= 60):
        return False
    tx = snapshot.get('fundingTransaction')
    if row['transaction_hash'] and row['transaction_hash'] != tx:
        return False
    if not row['verified_at'] or not 0 <= time.time() - row['verified_at'] <= 60:
        result = observe_deposit(row['id'])  # GET and chain reads only; never submit.
        if result.get('state') not in {'included', 'confirmed'} or result.get('transaction') != tx:
            return False
        if result.get('state') == 'confirmed':
            return True
    with spend_service._budget_transaction() as conn:
        return included_funding_evidence(conn, row['id'], tx)


def included_funding_evidence(conn, deposit_id, transaction=None):
    row = conn.execute('SELECT * FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
    return bool(row and not row['quarantined'] and 0 <= time.time() - row['verified_at'] <= 60
                and (transaction is None or row['transaction_hash'] == transaction))


def _record_included(deposit_id, row, record, network, transaction):
    # Invalidate prior evidence before checking. RPC failure must not refresh TTL.
    with spend_service._budget_transaction() as conn:
        old = conn.execute('SELECT * FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
        if old and (old['quarantined'] or old['transaction_hash'] != transaction):
            raise ChannelUnavailable('Original deposit evidence changed; reconciliation is required.')
        conn.execute('UPDATE x402_batch_included_funding SET verified_at=0 WHERE deposit_id=?', (deposit_id,))
    verified = verify_included_deposit_transaction(transaction, record['approval']['arguments'], row['channel_id'], network)
    with spend_service._budget_transaction() as conn:
        current = conn.execute('SELECT request,state FROM x402_batch_deposits WHERE id=?', (deposit_id,)).fetchone()
        if (not current or payment_operations.unseal(current['request']) != record
                or current['state'] not in {'signed', 'submitted'}):
            raise ChannelUnavailable('Original funding identity changed during inclusion verification.')
        conn.execute("UPDATE x402_batch_deposits SET state='submitted' WHERE id=? AND state='signed'", (deposit_id,))
        conn.execute('INSERT INTO x402_batch_included_funding(deposit_id,transaction_hash,verified_at) VALUES(?,?,?) '
                     'ON CONFLICT(deposit_id) DO UPDATE SET verified_at=excluded.verified_at',
                     (deposit_id, verified, int(time.time())))
    return verified


def _deposit_terms(wallet, network, endpoint="channel-deposit", *, channel_salt=None):
    # Refunds target the explicit existing channel, even after human selection
    # moves to another channel. The caller checks the complete computed ID.
    salt = (bytes32(channel_salt or LEGACY_CHANNEL_SALT) if endpoint == 'channel-refund' else
            selected_channel_salt(wallet, network, expected=channel_salt))
    code, body = request('GET', endpoint)
    accepts = body.get('accepts')
    if code != 402 or body.get('x402Version') != 2 or not isinstance(accepts, list):
        raise ChannelUnavailable('MangroveAI did not provide official escrow deposit terms.')
    terms = [r for r in accepts if r.get('scheme') == 'batch-settlement' and r.get('network') == network]
    if len(terms) != 1:
        raise ChannelUnavailable('Expected exactly one official channel operation price.')
    terms = terms[0]
    extra = terms.get('extra') or {}
    if endpoint == 'channel-deposit':
        if (terms.get('amount') != str(FUNDING_CHARGE) or extra.get('fundingCharge') != str(FUNDING_CHARGE)
                or extra.get('fundingMode') != STANDALONE_FUNDING):
            raise ChannelUnavailable('Escrow funding requires an explicitly disclosed 0.000001-USDC funding charge.')
    elif terms.get('amount') != '0':
        raise ChannelUnavailable('Refund onboarding must not charge for a tool.')
    if extra.get('voucherManager', 'server') != 'server' or extra.get('assetTransferMethod', 'eip3009') != 'eip3009':
        raise ChannelUnavailable('Unsupported escrow authorization method.')
    config = dict(payer=wallet, payerAuthorizer=wallet, receiver=to_checksum_address(terms['payTo']),
                  receiverAuthorizer=to_checksum_address(extra['receiverAuthorizer']), token=to_checksum_address(terms['asset']),
                  withdrawDelay=extra['withdrawDelay'], salt=salt)
    key = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    validate(domain=get_batch_settlement_eip712_domain(int(network.split(':')[1])), types=VOUCHER_TYPES,
             primary_type='Voucher', message={'channelId': key, 'maxClaimableAmount': 0},
             wallet_address=wallet, channel_config=config)
    return terms, config, key


def deposit_approval_status(identifier):
    from src.custody import client
    from src.custody.policy import digest
    from src.shared.db.sqlite import get_connection
    row = get_connection().execute('SELECT request FROM x402_batch_deposits WHERE id=?', (identifier,)).fetchone()
    if row is None:
        raise ChannelUnavailable('Prepared deposit not found; do not create a replacement after an uncertain result.')
    local = payment_operations.unseal(row['request'])['approval']
    reviewed = client.call('escrow_review_status', {'identifier': identifier})
    if reviewed.get('revision') != digest(local):
        raise ChannelUnavailable('Deposit review does not match the exact prepared request.')
    return {'depositId': identifier, 'state': reviewed['state'], 'signing_started': reviewed.get('signing_started')}


def reconcile_cancelled_deposits(*, channel_id=None):
    """Retire only exact unsigned requests tombstoned by authenticated custody.

    Custody rejects cancellation after approval/signing and blocks the old terms
    permanently. Missing local payload alone is never proof of non-signing.
    """
    from src.custody import client, runtime
    from src.custody.policy import digest
    if not client.configured() or runtime.active():
        return
    with spend_service._budget_transaction() as conn:
        rows = conn.execute("SELECT id,request FROM x402_batch_deposits WHERE state='approval_required' "
                            "AND payload IS NULL AND (? IS NULL OR channel_id=?) LIMIT 100",
                            (channel_id, channel_id)).fetchall()
    for row in rows:
        try:
            reviewed = client.call('escrow_review_status', {'identifier': row['id']})
        except client.CustodyRefused:
            continue  # Older service or undelivered proposal; keep original hold.
        expected = payment_operations.unseal(row['request'])['approval']
        if (reviewed.get('state') != 'cancelled' and reviewed.get('cancellation_proven') is not True
                or reviewed.get('revision') != digest(expected)):
            continue
        with spend_service._budget_transaction() as conn:
            conn.execute("UPDATE x402_batch_deposits SET state='cancelled',updated_at=? "
                         "WHERE id=? AND request=? AND state='approval_required' AND payload IS NULL",
                         (spend_service._now(), row['id'], row['request']))


def recover_prepared_deposit(*, wallet, network, channel_id, amount_micro_usdc, funding_mode):
    """Recover an exact deposit after synchronizing protected cancellation.

    Never infer cancellation from a client clock or missing signature. Custody
    must tombstone unused terms; approved/uncertain expiry retains its identity.
    """
    if channel_id is None:  # Older plans have no explicit channel binding.
        return None
    key = bytes32(channel_id)
    reconcile_cancelled_deposits(channel_id=key)
    from src.shared.db.sqlite import get_connection
    rows = get_connection().execute(
        "SELECT id,state,request FROM x402_batch_deposits WHERE channel_id=? "
        "AND state NOT IN ('confirmed','expired','cancelled')", (key,)).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise ChannelUnavailable('Conflicting retained deposits require review.')
    row = rows[0]
    saved = payment_operations.unseal(row['request'])
    approval = saved['approval']
    args = approval['arguments']
    actual_channel = compute_channel_id(ChannelConfig.from_dict(args['channel_config']), int(network.split(':')[1]))
    if (args['wallet_address'].lower() != wallet.lower()
            or args['domain']['chainId'] != int(network.split(':')[1])
            or actual_channel.lower() != key
            or args['message']['value'] != amount_micro_usdc
            or saved.get('fundingMode') != funding_mode):
        raise ChannelUnavailable('Retained deposit differs from the saved setup; no replacement was prepared.')
    from src.custody import client
    # Exact redelivery is idempotent, including an expired existing review.
    reviewed = client.call('propose_escrow_review', {'identifier': row['id'], 'request': approval})
    return {'depositId': row['id'], 'state': row['state'], 'approval_delivery': reviewed['state']}


def prepare_deposit(*, top_up=False, amount_usdc=None, funding_mode=STANDALONE_FUNDING, channel_salt=None):
    result = _prepare_deposit(top_up=top_up, amount_usdc=amount_usdc, funding_mode=funding_mode,
                              channel_salt=channel_salt)
    if result.get('state') != 'approval_required':
        return result
    from src.custody import client, runtime
    from src.custody.review_errors import public_review_code
    from src.shared.errors import SigningError
    if client.configured() and not runtime.active():
        try:
            queued = client.call('propose_escrow_review', {'identifier': result['depositId'],
                                                         'request': result['approvalRequest']})
            result['approval_delivery'] = queued['state']
        except SigningError as error:
            # The prepared deposit already exists. Retain its identity and
            # distinguish delivery failure from a failed/new deposit.
            result['approval_delivery'] = 'pending_delivery'
            result['approval_delivery_error'] = (public_review_code(error.code) or 'DEPOSIT_REVIEW_DELIVERY_REFUSED'
                if isinstance(error, client.CustodyRefused) else 'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE')
        result['next_step'] = ('Review the exact deposit independently; funding accompanies the first paid tool call.'
            if funding_mode == 'first_paid_tool' else
            'Review the exact deposit in the independent wallet approval window, then submit this same deposit ID.')
    return result


def _prepare_deposit(*, top_up=False, amount_usdc=None, funding_mode=STANDALONE_FUNDING, channel_salt=None):
    if funding_mode not in {None, 'first_paid_tool', STANDALONE_FUNDING}:
        raise ChannelUnavailable('Unsupported funding mode.')
    requested = deposit_amount(amount_usdc)
    wallet, network = _identity()
    reconcile_cancelled_deposits()
    inventory = status()  # Never convert failure or missing server state into zero funds.
    terms, config, key = _deposit_terms(wallet, network, channel_salt=channel_salt)
    matching = next((c for c in inventory['channels'] if c['channelId'].lower() == key), None)
    chain = channel_chain_state(key, network)
    if chain['withdrawRequestedAt']:
        raise ChannelUnavailable('A withdrawal is pending; finish it before depositing.')
    if matching:
        if matching['state'] != 'ready' or amount(matching.get('reservedAmount', '0')):
            raise ChannelUnavailable('Recover the existing channel before depositing.')
        if amount(matching['availableAmount']) > 0 and not top_up:
            return {'state': 'ready', 'channelId': key, 'availableAmount': matching['availableAmount']}
        if (chain['balance'] != matching['balance'] or chain['totalClaimed'] != matching['totalClaimed']):
            raise ChannelUnavailable('Server and finalized escrow state differ. Reconcile before depositing.')
        cumulative = amount(matching['chargedCumulativeAmount'])
    else:
        if amount(chain['balance']) or amount(chain['totalClaimed']):
            raise ChannelUnavailable('Existing on-chain escrow needs server recovery; do not deposit again.')
        cumulative = 0
        ClientChannelStorage().reconcile(network, config, {'channelId': key, 'network': network, 'state': 'ready',
            'balance': '0', 'totalClaimed': '0', 'chargedCumulativeAmount': '0', 'reservedAmount': '0'})
    with spend_service._budget_transaction() as conn:
        channel = conn.execute('SELECT pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
        if channel and channel['pending_operation']:
            raise ChannelUnavailable('Recover the outstanding tool operation before preparing a deposit.')
        if conn.execute("SELECT 1 FROM x402_batch_refunds WHERE channel_id=? AND state NOT IN ('confirmed','cancelled')", (key,)).fetchone():
            raise ChannelUnavailable('Recover the pending refund before depositing.')
        existing = conn.execute("SELECT id,state,request,payload FROM x402_batch_deposits WHERE channel_id=? AND state NOT IN ('confirmed','expired','cancelled')", (key,)).fetchone()
        if existing:
            saved = payment_operations.unseal(existing['request'])
            approval = saved['approval']
            if saved.get('fundingMode') != funding_mode:
                raise ChannelUnavailable('Recover the original deposit in its original funding mode before preparing another.')
            if amount_usdc is not None and approval['arguments']['message']['value'] != requested:
                raise ChannelUnavailable('Recover the pending deposit with its original amount before preparing another.')
            if (existing['state'] == 'approval_required'
                    and approval['arguments']['message']['validBefore'] <= int(time.time())):
                if funding_mode == STANDALONE_FUNDING:
                    raise ChannelUnavailable('The original funding approval expired; reconcile it before preparing another request.')
                if funding_mode == 'first_paid_tool':
                    if (existing['payload'] is not None or saved.get('toolOperationId') is not None
                            or deposit_approval_status(existing['id']).get('signing_started') is not False):
                        raise ChannelUnavailable('The original deposit may have been signed; recover it before renewing approval.')

                # Same nonce and amount, renewed exact human approval. Even if
                # custody signed before a local crash, this cannot fund twice.
                approval['arguments']['message']['validBefore'] = int(time.time()) + 600
                conn.execute('UPDATE x402_batch_deposits SET request=?,updated_at=? WHERE id=?',
                             (payment_operations.seal(saved), spend_service._now(), existing['id']))
            return {'depositId': existing['id'], 'state': existing['state'],
                    'approvalRequest': approval}
        if funding_mode != STANDALONE_FUNDING and terms.get('amount') not in {None, '0'}:
            raise ChannelUnavailable('New funding terms require a separately reviewed funding charge; original approval was not upgraded.')
        minimum = max(MINIMUM_DEPOSIT, amount((terms.get('extra') or {}).get('minDeposit', str(MINIMUM_DEPOSIT))))
        if requested < minimum:
            raise ChannelUnavailable('Chosen deposit is below the server minimum; no deposit was prepared.')
        salt = '0x' + uuid.uuid4().hex + uuid.uuid4().hex
        args = dict(wallet_address=wallet, channel_config=config, deposit_salt=salt,
            domain={'name': 'USD Coin' if network == 'eip155:8453' else 'USDC', 'version': '2',
                    'chainId': int(network.split(':')[1]), 'verifyingContract': config['token']},
            types=RECEIVE_AUTHORIZATION_TYPES, primary_type='ReceiveWithAuthorization',
            message={'from': wallet, 'to': ERC3009_DEPOSIT_COLLECTOR_ADDRESS, 'value': requested,
                     'validAfter': 0, 'validBefore': int(time.time()) + 600,
                     'nonce': build_erc3009_deposit_nonce(key, salt)})
        validate(**args)
        approval = {'operation': 'sign_batch_payment', 'arguments': args}
        if funding_mode == STANDALONE_FUNDING:
            if (terms.get('amount') != str(FUNDING_CHARGE)
                    or (terms.get('extra') or {}).get('fundingCharge') != str(FUNDING_CHARGE)
                    or (terms.get('extra') or {}).get('fundingMode') != STANDALONE_FUNDING):
                raise ChannelUnavailable('Funding charge terms do not match the explicit standalone funding operation.')
            cumulative += FUNDING_CHARGE
            approval['funding_charge'] = {'kind': 'escrow_funding', 'amount_micro_usdc': FUNDING_CHARGE,
                                          'cumulative_micro_usdc': cumulative}
        record = {'approval': approval, 'terms': terms, 'cumulative': cumulative,
                  'recoveryToken': secrets.token_urlsafe(32)}
        if funding_mode is not None:
            record['fundingMode'] = funding_mode
        identifier = str(uuid.uuid4())
        conn.execute('INSERT INTO x402_batch_deposits(id,channel_id,request,state,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                     (identifier, key, payment_operations.seal(record), 'approval_required', spend_service._now(), spend_service._now()))
    return {'depositId': identifier, 'state': 'approval_required', 'approvalRequest': approval}


def funding_for_tool(channel_id, config, requirements, operation_id, current):
    """Select an independently approved, unsigned deposit; never prepare one here."""
    with spend_service._budget_transaction() as conn:
        row = conn.execute("SELECT * FROM x402_batch_deposits WHERE channel_id=? "
                           "AND state NOT IN ('confirmed','expired','cancelled')", (channel_id,)).fetchone()
    if row is None:
        raise ChannelUnavailable('This tool needs escrow funding. Prepare and separately approve an exact deposit first.')
    record = payment_operations.unseal(row['request'])
    if (record.get('fundingMode') != 'first_paid_tool' or row['state'] != 'approval_required'
            or row['payload'] is not None or record.get('toolOperationId') not in (None, operation_id)):
        raise ChannelUnavailable('Recover the original deposit and tool operation before authorizing another.')
    args = record['approval']['arguments']
    if (args['channel_config'] != config or str(requirements.network) != f"eip155:{args['domain']['chainId']}"
            or requirements.asset.lower() != config['token'].lower()
            or requirements.pay_to.lower() != config['receiver'].lower()
            or amount(requirements.amount) <= 0):
        raise ChannelUnavailable('Funding must accompany a real positive-priced tool on the approved channel.')
    if args['message']['validBefore'] <= int(time.time()):
        raise ChannelUnavailable('The original deposit approval expired. Resolve it before requesting another approval.')
    from src.custody import client
    custody = client.call('guided_setup_status', {})
    ceiling = (custody.get('limits') or {}).get('max_payment_micro_usd')
    configured = httpx.URL(_endpoint('channel-status'))
    origin = httpx.URL(custody.get('service_origin') or '')
    if (custody.get('selected_wallet', '').lower() != args['wallet_address'].lower()
            or custody.get('chain_id') != args['domain']['chainId']
            or (origin.scheme, origin.host, origin.port) != (configured.scheme, configured.host, configured.port)
            or type(ceiling) is not int or amount(requirements.amount) > ceiling):
        raise ChannelUnavailable('Tool quote exceeds or does not match the current protected payment policy.')
    if deposit_approval_status(row['id'])['state'] != 'approved':
        raise ChannelUnavailable('The exact escrow deposit still needs independent human approval.')
    chain = channel_chain_state(channel_id, str(requirements.network))
    if chain['withdrawRequestedAt']:
        raise ChannelUnavailable('A withdrawal is pending; no funded tool was authorized.')
    if current is None:
        if amount(chain['balance']) or amount(chain['totalClaimed']):
            raise ChannelUnavailable('Existing on-chain escrow needs server recovery; do not deposit again.')
        ClientChannelStorage().reconcile(str(requirements.network), config,
            {'channelId': channel_id, 'network': str(requirements.network), 'state': 'ready',
             'balance': '0', 'totalClaimed': '0', 'chargedCumulativeAmount': '0', 'reservedAmount': '0'})
    elif (current['state'] != 'ready' or amount(current.get('reservedAmount', '0'))
          or current['balance'] != chain['balance'] or current['totalClaimed'] != chain['totalClaimed']):
        raise ChannelUnavailable('Channel funding or tool accounting needs reconciliation before another deposit.')
    return {'id': row['id'], 'arguments': args, 'saved_request': row['request']}


def funded_payload(config, channel_id, ceiling, voucher_signature, funding, deposit_signature):
    """Use exactly the reviewed authorization, coupled to the real tool voucher."""
    args = funding['arguments']
    return {'type': 'deposit', 'channelConfig': config,
        'voucher': {'channelId': channel_id, 'maxClaimableAmount': str(ceiling),
                    'signature': '0x' + voucher_signature.hex()},
        'deposit': {'amount': str(args['message']['value']), 'authorization': {'erc3009Authorization': {
            'validAfter': str(args['message']['validAfter']), 'validBefore': str(args['message']['validBefore']),
            'salt': args['deposit_salt'], 'signature': '0x' + deposit_signature.hex()}}}}


def save_funded_payload(funding, payload, operation_id):
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT request,payload FROM x402_batch_deposits WHERE id=?', (funding['id'],)).fetchone()
        record = payment_operations.unseal(row['request']) if row else {}
        if record.get('toolOperationId') != operation_id:
            raise ChannelUnavailable('Deposit is not bound to this original tool operation.')
        if row['payload'] is not None and payment_operations.unseal(row['payload']) != payload:
            raise ChannelUnavailable('The original signed funding payload cannot be replaced.')
        conn.execute("UPDATE x402_batch_deposits SET payload=?,state='signed',updated_at=? WHERE id=? "
                     "AND state IN ('approval_required','signed')",
                     (payment_operations.seal(payload), spend_service._now(), funding['id']))


def observe_deposit(deposit_id):
    """Observe the original combined operation; never sign, post, or create a nonce."""
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT * FROM x402_batch_deposits WHERE id=?', (deposit_id,)).fetchone()
    if row is None:
        raise ChannelUnavailable('Original escrow deposit is unavailable.')
    record = payment_operations.unseal(row['request'])
    if record.get('fundingMode') == STANDALONE_FUNDING:
        wallet, network = _identity()
        return _submit_standalone_deposit(deposit_id, dict(row), record, wallet, network, observe_only=True)
    if record.get('fundingMode') != 'first_paid_tool':
        raise ChannelUnavailable('Use original standalone deposit recovery for this historical request.')
    if row['state'] in {'expired', 'cancelled'}:
        return {'depositId': deposit_id, 'state': row['state']}
    wallet, network = _identity()
    args = record['approval']['arguments']
    if wallet.lower() != args['wallet_address'].lower() or network != f"eip155:{args['domain']['chainId']}":
        raise ChannelUnavailable('Select the original deposit wallet and network.')
    operation_id = record.get('toolOperationId')
    if not operation_id:
        return {'depositId': deposit_id, 'state': 'awaiting_tool'}
    identity = payment_operations.identity_headers(operation_id)
    code, result = request('GET', 'operation-status', params={'operation_id': operation_id},
        headers={'X-Payment-Recovery-Token': identity['X-Payment-Recovery-Token']})
    if code == 200 and result.get('state') != 'complete':
        with spend_service._budget_transaction() as conn:
            had_inclusion = conn.execute('SELECT 1 FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
            conn.execute('UPDATE x402_batch_included_funding SET verified_at=0,quarantined=CASE WHEN ? '
                         'THEN 1 ELSE quarantined END WHERE deposit_id=?',
                         (result.get('state') == 'review', deposit_id))
        if had_inclusion or result.get('receipt') or result.get('state') == 'review':
            raise ChannelUnavailable('Original funded tool operation is not complete; existing commitments remain held.')
        return {'depositId': deposit_id, 'state': 'submitted'}
    receipt = result.get('receipt') if code == 200 else None
    if isinstance(receipt, dict) and receipt.get('transaction'):
        if (receipt.get('extra') or {}).get('depositState') == 'included':
            # Only a completed original tool receipt can establish provisional
            # funding; unresolved execution retains its operation lock.
            extra = receipt.get('extra') or {}
            if (result.get('state') != 'complete' or receipt.get('success') is not True
                    or receipt.get('network') != network
                    or str(receipt.get('payer', '')).lower() != wallet.lower()
                    or extra.get('operationId') != operation_id or extra.get('state') != 'complete'
                    or (extra.get('channelState') or {}).get('channelId', '').lower() != row['channel_id']):
                raise ChannelUnavailable('Original funded tool receipt is unavailable or inconsistent.')
            transaction = _record_included(deposit_id, row, record, network, receipt['transaction'])
            return {'depositId': deposit_id, 'state': 'included', 'transaction': transaction}
        args = record['approval']['arguments']
        transaction = confirm_deposit_transaction(receipt['transaction'], args, row['channel_id'],
                                                 f"eip155:{args['domain']['chainId']}")
        with spend_service._budget_transaction() as conn:
            conn.execute("UPDATE x402_batch_deposits SET state='confirmed',updated_at=? WHERE id=?",
                         (spend_service._now(), deposit_id))
        return {'depositId': deposit_id, 'state': 'confirmed', 'transaction': transaction}
    with spend_service._budget_transaction() as conn:
        included = conn.execute('SELECT 1 FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
        if included:
            conn.execute('UPDATE x402_batch_included_funding SET verified_at=0 WHERE deposit_id=?', (deposit_id,))
    if included:
        raise ChannelUnavailable('Previously included deposit evidence is unavailable. Original charges and holds remain reserved.')
    return {'depositId': deposit_id, 'state': 'submitted'}


def _funding_receipt(deposit_id, row, record, network, receipt):
    """A successful transfer and a billed fee are independent required evidence."""
    args = record['approval']['arguments']
    extra = (receipt.get('extra') or {}) if isinstance(receipt, dict) else {}
    if not isinstance(extra, dict) or not isinstance(extra.get('channelState') or {}, dict):
        raise ChannelUnavailable('Funding billing evidence has an invalid shape.')
    if (not isinstance(receipt, dict) or receipt.get('success') is not True
            or receipt.get('network') != network
            or str(receipt.get('payer', '')).lower() != args['wallet_address'].lower()
            or extra.get('operationId') != deposit_id or extra.get('state') != 'complete'
            or extra.get('depositState') not in {'confirmed', 'included'} or extra.get('chargeKind') != 'funding'
            or extra.get('chargedAmount') != str(FUNDING_CHARGE)
            or extra.get('fundingChargedAmount') != str(FUNDING_CHARGE)
            or extra.get('toolChargedAmount') != '0'
            or (extra.get('channelState') or {}).get('channelId', '').lower() != row['channel_id']
            or (extra.get('channelState') or {}).get('chargedCumulativeAmount') != str(record['cumulative'])):
        raise ChannelUnavailable('Funding billing evidence is unavailable or differs from the approved one-unit charge.')
    if extra['depositState'] == 'included':
        if row['state'] == 'confirmed':
            raise ChannelUnavailable('Finalized deposit evidence cannot regress to included.')
        transaction = _record_included(deposit_id, row, record, network, receipt.get('transaction'))
        return {'depositId': deposit_id, 'state': 'included', 'transaction': transaction,
                'fundingChargedAmount': str(FUNDING_CHARGE), 'toolChargedAmount': '0'}
    transaction = confirm_deposit_transaction(receipt.get('transaction'), args, row['channel_id'], network)
    with spend_service._budget_transaction() as conn:
        latest = conn.execute('SELECT request FROM x402_batch_deposits WHERE id=?', (deposit_id,)).fetchone()
        if latest is None or payment_operations.unseal(latest['request']) != record:
            raise ChannelUnavailable('Original funding identity changed during confirmation.')
        conn.execute("UPDATE x402_batch_deposits SET state='confirmed',updated_at=? WHERE id=?",
                     (spend_service._now(), deposit_id))
    return {'depositId': deposit_id, 'state': 'confirmed', 'transaction': transaction,
            'fundingChargedAmount': str(FUNDING_CHARGE), 'toolChargedAmount': '0'}


def _submit_standalone_deposit(deposit_id, row, record, wallet, network, *, observe_only=False):
    """Submit only the separately reviewed fee-bearing funding request, never a tool."""
    args = record['approval']['arguments']
    if args['wallet_address'].lower() != wallet.lower() or network != f"eip155:{args['domain']['chainId']}":
        raise ChannelUnavailable('Select the original wallet and network to recover this funding operation.')
    if row['state'] in {'expired', 'cancelled'}:
        return {'depositId': deposit_id, 'state': row['state']}
    if row['state'] in {'submitted', 'review', 'confirmed'}:
        code, recovered = request('GET', 'operation-status', params={'operation_id': deposit_id},
                                  headers={'X-Payment-Recovery-Token': record['recoveryToken']})
        if code == 200 and recovered.get('state') == 'complete':
            receipt = recovered.get('receipt') or {}
            if (receipt.get('extra') or {}).get('depositState') == 'expired_unused':
                return expire_deposit(deposit_id)
            return _funding_receipt(deposit_id, row, record, network, receipt)
        if code == 200:
            with spend_service._budget_transaction() as conn:
                included = conn.execute('SELECT 1 FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
                conn.execute('UPDATE x402_batch_included_funding SET verified_at=0,quarantined=CASE WHEN ? '
                             'THEN 1 ELSE quarantined END WHERE deposit_id=?',
                             (recovered.get('state') == 'review', deposit_id))
            if included:
                raise ChannelUnavailable('Previously included funding needs reconciliation. Original charges and holds remain reserved.')
            # The backend owns the existing submitted operation and its finality
            # worker. Never sign or POST again while it is known to exist.
            return {'depositId': deposit_id, 'state': 'submitted'}
        if not (code == 404 and recovered.get('state') == 'not_found'):
            raise ChannelUnavailable('Original funding status is unavailable; existing commitments remain held.')
        if row['state'] == 'confirmed':
            raise ChannelUnavailable('Confirmed original funding evidence is unavailable; do not submit another deposit.')
        with spend_service._budget_transaction() as conn:
            previously_included = conn.execute('SELECT 1 FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone()
            if previously_included:
                conn.execute('UPDATE x402_batch_included_funding SET verified_at=0,quarantined=1 WHERE deposit_id=?', (deposit_id,))
        if previously_included:
            raise ChannelUnavailable('Previously included funding is missing upstream. Preserve the original operation for review.')
    if observe_only:
        return {'depositId': deposit_id, 'state': row['state']}
    if args['message']['validBefore'] <= int(time.time()):
        raise ChannelUnavailable('Original funding authorization expired; recover its outcome without renewing it.')
    expected_fee = {'kind': 'escrow_funding', 'amount_micro_usdc': FUNDING_CHARGE,
                    'cumulative_micro_usdc': record['cumulative']}
    terms = record['terms']
    if (record['approval'].get('funding_charge') != expected_fee or terms.get('amount') != str(FUNDING_CHARGE)
            or (terms.get('extra') or {}).get('fundingCharge') != str(FUNDING_CHARGE)
            or (terms.get('extra') or {}).get('fundingMode') != STANDALONE_FUNDING):
        raise ChannelUnavailable('Original funding request lacks exact fee approval terms.')
    if row['payload']:
        payload = payment_operations.unseal(row['payload'])
    else:
        if deposit_approval_status(deposit_id)['state'] != 'approved':
            raise ChannelUnavailable('The exact escrow deposit and funding charge need independent human approval.')
        signature = wallet_manager.sign_batch_payment(**args)
        voucher_args = dict(wallet_address=wallet, channel_config=args['channel_config'], deposit_salt=None,
            domain=get_batch_settlement_eip712_domain(args['domain']['chainId']), types=VOUCHER_TYPES,
            primary_type='Voucher', message={'channelId': row['channel_id'], 'maxClaimableAmount': record['cumulative']})
        voucher_signature = wallet_manager.sign_batch_payment(**voucher_args)
        payload = {'x402Version': 2, 'accepted': terms, 'payload': {
            'type': 'deposit', 'channelConfig': args['channel_config'],
            'voucher': {'channelId': row['channel_id'], 'maxClaimableAmount': str(record['cumulative']),
                        'signature': '0x' + voucher_signature.hex()},
            'deposit': {'amount': str(args['message']['value']), 'authorization': {'erc3009Authorization': {
                'validAfter': str(args['message']['validAfter']), 'validBefore': str(args['message']['validBefore']),
                'salt': args['deposit_salt'], 'signature': '0x' + signature.hex()}}}}}
        # The durable custody signer retains exposure even if this update is
        # interrupted. Retrying uses those exact same request digests/signatures.
        storage = ClientChannelStorage()
        context = storage.get(row['channel_id'])
        if context is None:
            raise ChannelUnavailable('Original funding channel is missing; signature exposure retained.')
        context.signed_max_claimable = str(record['cumulative'])
        context.signature = '0x' + voucher_signature.hex()
        storage.set(row['channel_id'], context)
        with spend_service._budget_transaction() as conn:
            conn.execute("UPDATE x402_batch_deposits SET payload=?,state='signed',updated_at=? WHERE id=?",
                         (payment_operations.seal(payload), spend_service._now(), deposit_id))
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='submitted',updated_at=? WHERE id=?",
                     (spend_service._now(), deposit_id))
    proof = base64.b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode()
    code, result = request('POST', 'channel-deposit', headers={'PAYMENT-SIGNATURE': proof,
        'X-Payment-Operation-Id': deposit_id, 'X-Payment-Recovery-Token': record['recoveryToken']})
    if code == 200 and result.get('state') == 'complete':
        return _funding_receipt(deposit_id, row, record, network, result.get('receipt'))
    if code in {202, 409}:
        return {'depositId': deposit_id, 'state': 'submitted'}
    raise ChannelUnavailable('Funding outcome is unresolved. Recover the original operation; no replacement was created.')


def submit_deposit(deposit_id):
    wallet, network = _identity()
    deposit_id = str(uuid.UUID(deposit_id))
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT * FROM x402_batch_deposits WHERE id=?', (deposit_id,)).fetchone()
        if not row:
            raise ValidationError('Unknown escrow deposit.')
        row = dict(row)
    record = payment_operations.unseal(row['request'])
    if record.get('fundingMode') == 'first_paid_tool':
        return observe_deposit(deposit_id)
    if record.get('fundingMode') == STANDALONE_FUNDING:
        return _submit_standalone_deposit(deposit_id, row, record, wallet, network)
    args = record['approval']['arguments']
    if args['wallet_address'].lower() != wallet.lower() or args['domain']['chainId'] != int(network.split(':')[1]):
        raise ChannelUnavailable('Select the original wallet and network to recover this deposit.')
    if row['state'] in {'expired', 'cancelled'}:
        return {'depositId': deposit_id, 'state': row['state']}
    if row['state'] in {'submitted', 'review', 'confirmed'}:
        code, recovered = request('GET', 'operation-status', params={'operation_id': deposit_id},
                                  headers={'X-Payment-Recovery-Token': record['recoveryToken']})
        if code == 200 and recovered.get('state') == 'complete':
            receipt = recovered.get('receipt') or {}
            if (receipt.get('extra') or {}).get('depositState') == 'expired_unused':
                return expire_deposit(deposit_id)  # Independently prove finalized expiry and unused nonce.
            transaction = confirm_deposit_transaction(receipt.get('transaction'), args, row['channel_id'], network)
            with spend_service._budget_transaction() as conn:
                conn.execute("UPDATE x402_batch_deposits SET state='confirmed',updated_at=? WHERE id=?", (spend_service._now(), deposit_id))
            return {'depositId': deposit_id, 'state': 'confirmed', 'transaction': transaction}
        if row['state'] == 'confirmed':
            raise ChannelUnavailable('Confirmed deposit receipt is temporarily unavailable. Recover the original operation; do not deposit again.')
        if args['message']['validBefore'] <= int(time.time()):
            with spend_service._budget_transaction() as conn:
                conn.execute("UPDATE x402_batch_deposits SET state='review',updated_at=? WHERE id=?", (spend_service._now(), deposit_id))
            raise ChannelUnavailable('Expired deposit outcome needs reconciliation. Preserve the original nonce; do not fund again.')
    if row['payload']:
        payload = payment_operations.unseal(row['payload'])
    else:
        signature = wallet_manager.sign_batch_payment(**args)
        voucher_args = dict(wallet_address=wallet, channel_config=args['channel_config'], deposit_salt=None,
            domain=get_batch_settlement_eip712_domain(args['domain']['chainId']), types=VOUCHER_TYPES,
            primary_type='Voucher', message={'channelId': row['channel_id'], 'maxClaimableAmount': record['cumulative']})
        voucher_signature = wallet_manager.sign_batch_payment(**voucher_args)
        payload = {'x402Version': 2, 'accepted': record['terms'], 'payload': {
            'type': 'deposit', 'channelConfig': args['channel_config'],
            'voucher': {'channelId': row['channel_id'], 'maxClaimableAmount': str(record['cumulative']),
                        'signature': '0x' + voucher_signature.hex()},
            'deposit': {'amount': str(args['message']['value']), 'authorization': {'erc3009Authorization': {
                'validAfter': str(args['message']['validAfter']), 'validBefore': str(args['message']['validBefore']),
                'salt': args['deposit_salt'], 'signature': '0x' + signature.hex()}}}}}
        with spend_service._budget_transaction() as conn:
            conn.execute("UPDATE x402_batch_deposits SET payload=?,state='signed',updated_at=? WHERE id=?",
                         (payment_operations.seal(payload), spend_service._now(), deposit_id))
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='submitted',updated_at=? WHERE id=?", (spend_service._now(), deposit_id))
    proof = base64.b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode()
    code, body = request('POST', 'channel-deposit', headers={'PAYMENT-SIGNATURE': proof,
        'X-Payment-Operation-Id': deposit_id, 'X-Payment-Recovery-Token': record['recoveryToken']})
    if code != 200:
        raise ChannelUnavailable('Deposit outcome is unresolved. Recover this deposit; do not create another.')
    transaction = confirm_deposit_transaction(body.get('transaction'), args, row['channel_id'], network)
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_deposits SET state='confirmed',updated_at=? WHERE id=?", (spend_service._now(), deposit_id))
    # A status read is optional after deposit confirmation; do not turn a proven
    # successful transfer into a reported failure because an ancillary read failed.
    return {'depositId': deposit_id, 'state': 'confirmed', 'transaction': transaction}


def prepare_withdrawal(channel_id, action, requested_amount=None):
    """Prepare a human-only unilateral escape, including when MangroveAI is offline.

    This function never signs, broadcasts, or depends on the server being online.
    Existing channels remain withdrawable while batch admission is disabled.
    """
    from src.custody.batch import validate_withdrawal, withdrawal_data

    key = bytes32(channel_id)
    wallet, network = get_payer_wallet(), str(get_network())
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT network,config_json FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
    if row is None or row['network'] != network:
        raise ChannelUnavailable('This channel is not saved for the selected network.')
    config = json.loads(row['config_json'])
    if config['payer'].lower() != wallet.lower():
        raise ChannelUnavailable('Select the original channel payer before withdrawing.')
    state = channel_chain_state(key, network)
    if action == 'initiate':
        if state['withdrawRequestedAt']:
            raise ChannelUnavailable('A withdrawal already exists. Wait for its delay and finalize it.')
        available = amount(state['balance']) - amount(state['totalClaimed'])
        value = available if requested_amount is None else amount(requested_amount)
        if value <= 0 or value > available:
            raise ChannelUnavailable('Withdrawal amount must fit the remaining on-chain balance.')
    elif action == 'finalize':
        if requested_amount is not None:
            raise ChannelUnavailable('Finalization uses the existing withdrawal amount.')
        if not state['withdrawRequestedAt'] or state['observedTimestamp'] < state['withdrawRequestedAt'] + config['withdrawDelay']:
            raise ChannelUnavailable('The escrow withdrawal delay has not finished at a finalized block.')
        value = 0
    else:
        raise ChannelUnavailable('Choose initiate or finalize.')
    rpc = ReadOnlyRPC(configured_urls()[network])
    try:
        chain = int(network.split(':')[1])
        if int(rpc('eth_chainId', []), 16) != chain:
            raise ChannelUnavailable('Withdrawal RPC returned the wrong chain.')
        data = withdrawal_data(config, action, value)
        call = {'from': wallet, 'to': BATCH_SETTLEMENT_ADDRESS, 'value': '0x0', 'data': data}
        gas = int(rpc('eth_estimateGas', [call]), 16)
        tx = {'chainId': chain, 'nonce': int(rpc('eth_getTransactionCount', [wallet, 'pending']), 16),
              'gas': (gas * 120 + 99) // 100, 'gasPrice': int(rpc('eth_gasPrice', []), 16),
              'to': BATCH_SETTLEMENT_ADDRESS, 'value': 0, 'data': data}
    finally:
        rpc.close()
    args = {'unsigned_tx': tx, 'wallet_address': wallet, 'channel_config': config, 'action': action, 'amount': value}
    validate_withdrawal(**args)
    return {'channelId': key, 'action': action, 'approvalRequest': {'operation': 'sign_batch_withdrawal', 'arguments': args},
            'withdrawDelay': config['withdrawDelay'], 'state': 'human_signature_required'}


def prepare_refund(channel_id, *, expected_amount=None, expected_charged=None, requested_refund_id=None):
    """Reserve a cooperative refund of unused funds, preserving signed history."""
    wallet, network = _identity()
    key = bytes32(channel_id)
    if requested_refund_id is not None and str(uuid.UUID(requested_refund_id)) != requested_refund_id:
        raise ChannelUnavailable('Invalid protected return identity.')
    # Recover the original refund before querying mutable terms or balances.
    with spend_service._budget_transaction() as conn:
        if requested_refund_id and conn.execute('SELECT 1 FROM x402_native_refund_cancellations WHERE id=?', (requested_refund_id,)).fetchone():
            raise ChannelUnavailable('The original native return was cancelled.')
        saved = conn.execute("SELECT r.id,r.state,r.request,c.config_json,c.network FROM x402_batch_refunds r JOIN x402_batch_channels c "
                             "ON c.channel_id=r.channel_id WHERE r.channel_id=? AND r.state NOT IN ('confirmed','cancelled')", (key,)).fetchone()
    if saved:
        if requested_refund_id and saved['id'] != requested_refund_id:
            raise ChannelUnavailable('Recover the pre-existing original refund separately; no replacement created.')
        if saved['network'] != network or json.loads(saved['config_json'])['payer'].lower() != wallet.lower():
            raise ChannelUnavailable('Select the original refund wallet and network.')
        original = payment_operations.unseal(saved['request'])
        return {'refundId': saved['id'], 'state': saved['state'], 'channelId': key,
                'amount': str(original['amount']),
                'charged': str(original['arguments']['message']['maxClaimableAmount'])}
    inventory = status()
    current = next((c for c in inventory['channels'] if c['channelId'].lower() == key), None)
    if not current or current['state'] != 'ready' or amount(current.get('reservedAmount', '0')):
        raise ChannelUnavailable('Resolve outstanding payments before requesting unused funds.')
    unused = amount(current['availableAmount'])
    if unused <= 0:
        raise ChannelUnavailable('No unused escrow funds are available.')
    refund_salt = current['channelConfig']['salt']
    terms, config, expected_key = _deposit_terms(wallet, network, 'channel-refund', channel_salt=refund_salt)
    if expected_key != key:
        raise ChannelUnavailable('Refund terms do not match the existing channel.')
    cumulative = amount(current['chargedCumulativeAmount'])
    if ((expected_amount is not None and str(unused) != expected_amount)
            or (expected_charged is not None and str(cumulative) != expected_charged)):
        raise ChannelUnavailable('Refund amounts changed since human review.')
    args = dict(wallet_address=wallet, channel_config=config, deposit_salt=None,
        domain=get_batch_settlement_eip712_domain(int(network.split(':')[1])), types=VOUCHER_TYPES,
        primary_type='Voucher', message={'channelId': key, 'maxClaimableAmount': cumulative})
    identifier = requested_refund_id or str(uuid.uuid4())
    record = {'arguments': args, 'terms': terms, 'amount': str(unused), 'recoveryToken': secrets.token_urlsafe(32)}
    with spend_service._budget_transaction() as conn:
        if requested_refund_id and conn.execute('SELECT 1 FROM x402_native_refund_cancellations WHERE id=?', (identifier,)).fetchone():
            raise ChannelUnavailable('The original native return was cancelled.')
        row = conn.execute('SELECT pending_operation,context FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
        if not row or row['pending_operation'] or payment_operations.unseal(row['context'])['chargedCumulativeAmount'] != str(cumulative):
            raise ChannelUnavailable('Channel changed while preparing refund; recover or refresh first.')
        if conn.execute("SELECT 1 FROM x402_batch_deposits WHERE channel_id=? AND state NOT IN ('confirmed','expired','cancelled')", (key,)).fetchone():
            raise ChannelUnavailable('Resolve the pending deposit before requesting unused funds.')
        conn.execute('INSERT INTO x402_batch_refunds(id,channel_id,request,state,updated_at) VALUES(?,?,?,?,?)',
                     (identifier, key, payment_operations.seal(record), 'prepared', spend_service._now()))
    return {'refundId': identifier, 'state': 'prepared', 'channelId': key, 'amount': str(unused), 'charged': str(cumulative)}


def cancel_native_refund(refund_id, channel_id):
    """Fence late preparation and retain any unsigned original row as a tombstone.

    Custody must already have fenced prepared acknowledgement for this intent.
    This local evidence never authorizes cancellation after that acknowledgement.
    """
    wallet, network = _identity()
    identifier, key = str(uuid.UUID(refund_id)), bytes32(channel_id)
    with spend_service._budget_transaction() as conn:
        old = conn.execute('SELECT wallet,network,channel_id FROM x402_native_refund_cancellations WHERE id=?', (identifier,)).fetchone()
        if old:
            if tuple(old) != (wallet.lower(), network, key):
                raise ChannelUnavailable('Cancellation identity differs from the original return.')
            return {'state': 'cancelled', 'refundId': identifier}
        row = conn.execute('SELECT * FROM x402_batch_refunds WHERE id=?', (identifier,)).fetchone()
        if row:
            original = payment_operations.unseal(row['request'])
            if (row['channel_id'] != key or original['arguments']['wallet_address'].lower() != wallet.lower()
                    or original['arguments']['domain']['chainId'] != int(network.split(':')[1])):
                raise ChannelUnavailable('Cancellation scope differs from the original return.')
            if row['payload'] is not None or row['state'] != 'prepared':
                return {'state': 'review', 'refundId': identifier}
            conn.execute("UPDATE x402_batch_refunds SET state='cancelled',updated_at=? WHERE id=?",
                         (spend_service._now(), identifier))
        conn.execute('INSERT INTO x402_native_refund_cancellations VALUES(?,?,?,?,?)',
                     (identifier, wallet.lower(), network, key, spend_service._now()))
    return {'state': 'cancelled', 'refundId': identifier}


def confirm_refund_transaction(transaction, record, channel_id, network):
    """Verify canonical finalized escrow refund and USDC transfer to original payer."""
    transaction = bytes32(transaction)
    args = record['arguments']
    config, value = args['channel_config'], amount(record['amount'])
    urls = configured_urls()
    if network not in urls:
        raise ChannelUnavailable('Configure a reconciliation RPC before withdrawing.')
    rpc = ReadOnlyRPC(urls[network])
    try:
        if int(rpc('eth_chainId', []), 16) != int(network.split(':')[1]):
            raise ChannelUnavailable('Refund RPC returned the wrong chain.')
        receipt = rpc('eth_getTransactionReceipt', [transaction])
        final = rpc('eth_getBlockByNumber', ['finalized', False])
        if (not receipt or receipt.get('transactionHash', '').lower() != transaction or receipt.get('status') != '0x1'
                or not final or int(receipt['blockNumber'], 16) > int(final['number'], 16)):
            raise ChannelUnavailable('Refund is awaiting successful finalized chain confirmation.')
        canonical = rpc('eth_getBlockByNumber', [receipt['blockNumber'], False])
        if not canonical or canonical['hash'].lower() != receipt['blockHash'].lower():
            raise ChannelUnavailable('Refund receipt is not on the canonical chain.')
        refund_topic = '0x' + keccak(text='Refunded(bytes32,address,uint128)').hex()
        transfer_topics = ['0x' + keccak(text='Transfer(address,address,uint256)').hex(),
                           '0x' + BATCH_SETTLEMENT_ADDRESS[2:].lower().rjust(64, '0'),
                           '0x' + config['payer'][2:].lower().rjust(64, '0')]
        refunded = transferred = False
        for log in receipt.get('logs', []):
            if log.get('removed') or log.get('transactionHash', '').lower() != transaction:
                continue
            topics = [t.lower() for t in log.get('topics', [])]
            data = bytes.fromhex(log.get('data', '0x').removeprefix('0x'))
            if (log.get('address', '').lower() == BATCH_SETTLEMENT_ADDRESS.lower() and len(topics) == 3
                    and topics[:2] == [refund_topic, channel_id]):
                refunded = refunded or decode(['uint128'], data)[0] == value
            if log.get('address', '').lower() == config['token'].lower() and topics == transfer_topics:
                transferred = transferred or decode(['uint256'], data)[0] == value
        if not refunded or not transferred:
            raise ChannelUnavailable('Receipt does not prove the exact refund to the channel payer.')
        return transaction
    finally:
        rpc.close()


def submit_refund(refund_id):
    wallet, network = _identity()
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT r.*,c.network FROM x402_batch_refunds r JOIN x402_batch_channels c '
                           'ON c.channel_id=r.channel_id WHERE r.id=?', (refund_id,)).fetchone()
    if row is None:
        raise ChannelUnavailable('Unknown refund operation.')
    if row['state'] == 'cancelled':
        raise ChannelUnavailable('The original native return was cancelled.')
    record = payment_operations.unseal(row['request'])
    args = record['arguments']
    if row['network'] != network or args['wallet_address'].lower() != wallet.lower():
        raise ChannelUnavailable('Select the original refund wallet and network.')
    if row['state'] == 'confirmed' and record.get('confirmed_transaction'):
        return {'refundId': refund_id, 'state': 'confirmed', 'transaction': record['confirmed_transaction']}
    if row['payload']:
        payload = payment_operations.unseal(row['payload'])
    else:
        # Fence cancellation before signing, including direct HTTP callers. A
        # signing failure retains this original state for explicit recovery.
        with spend_service._budget_transaction() as conn:
            checked = conn.execute("UPDATE x402_batch_refunds SET state='submitted',updated_at=? "
                "WHERE id=? AND state!='cancelled' RETURNING id", (spend_service._now(), refund_id)).fetchone()
            if checked is None:
                raise ChannelUnavailable('The original native return was cancelled.')
        signature = wallet_manager.sign_batch_payment(**args)
        payload = {'x402Version': 2, 'accepted': record['terms'], 'payload': {'type': 'refund',
            'channelConfig': args['channel_config'], 'amount': record['amount'], 'voucher': {
                'channelId': row['channel_id'], 'maxClaimableAmount': str(args['message']['maxClaimableAmount']),
                'signature': '0x' + signature.hex()}}}
        with spend_service._budget_transaction() as conn:
            conn.execute('UPDATE x402_batch_refunds SET payload=?,updated_at=? WHERE id=?',
                         (payment_operations.seal(payload), spend_service._now(), refund_id))
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_refunds SET state='submitted',updated_at=? WHERE id=?", (spend_service._now(), refund_id))
    # Same immutable proof and private identity on every retry. The server only
    # confirms an already-submitted transfer; it must never repeat that transfer.
    proof = base64.b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode()
    code, body = request('POST', 'channel-refund', headers={'PAYMENT-SIGNATURE': proof,
        'X-Payment-Operation-Id': refund_id, 'X-Payment-Recovery-Token': record['recoveryToken']})
    if code != 200 or body.get('state') != 'complete':
        return {'refundId': refund_id, 'state': 'pending' if code == 202 else 'review', 'channelId': row['channel_id']}
    transaction = confirm_refund_transaction(body.get('transaction'), record, row['channel_id'], network)
    record['confirmed_transaction'] = transaction
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_batch_refunds SET state='confirmed',request=?,updated_at=? WHERE id=?",
                     (payment_operations.seal(record), spend_service._now(), refund_id))
    return {'refundId': refund_id, 'state': 'confirmed', 'transaction': transaction}


def expire_deposit(deposit_id):
    """Release funding admission only when finalized chain proves nonce unusable."""
    from eth_abi import encode
    with spend_service._budget_transaction() as conn:
        if conn.execute('SELECT 1 FROM x402_batch_included_funding WHERE deposit_id=?', (deposit_id,)).fetchone():
            raise ChannelUnavailable('Previously included funding requires reconciliation; its charges and holds cannot expire automatically.')
        row = conn.execute('SELECT d.*,c.network FROM x402_batch_deposits d JOIN x402_batch_channels c '
                           'ON c.channel_id=d.channel_id WHERE d.id=?', (deposit_id,)).fetchone()
    if row is None:
        raise ChannelUnavailable('Unknown deposit operation.')
    record = payment_operations.unseal(row['request'])
    args = record['approval']['arguments']
    wallet, network = get_payer_wallet(), get_network()
    if wallet.lower() != args['wallet_address'].lower() or network != row['network']:
        raise ChannelUnavailable('Select the original deposit wallet and network.')
    if row['state'] in {'confirmed', 'expired', 'cancelled'}:
        return {'depositId': deposit_id, 'state': row['state']}
    urls = configured_urls()
    if network not in urls:
        raise ChannelUnavailable('Configure the network reconciliation RPC before expiring a deposit.')
    rpc = ReadOnlyRPC(urls[network])
    try:
        if int(rpc('eth_chainId', []), 16) != args['domain']['chainId']:
            raise ChannelUnavailable('Deposit RPC returned the wrong chain.')
        block = rpc('eth_getBlockByNumber', ['finalized', False])
        if not block or int(block['timestamp'], 16) <= int(args['message']['validBefore']):
            raise ChannelUnavailable('Deposit authorization has not expired at a finalized block.')
        data = '0x' + keccak(text='authorizationState(address,bytes32)')[:4].hex() + encode(
            ['address', 'bytes32'], [wallet, bytes.fromhex(bytes32(args['message']['nonce'])[2:])]).hex()
        result = rpc('eth_call', [{'to': args['domain']['verifyingContract'], 'data': data},
                                {'blockHash': block['hash'], 'requireCanonical': True}])
        if decode(['bool'], bytes.fromhex(result.removeprefix('0x')))[0]:
            raise ChannelUnavailable('This nonce was consumed; recover its deposit transaction instead.')
    finally:
        rpc.close()
    with spend_service._budget_transaction() as conn:
        # An expired request may have been renewed for fresh human approval while
        # RPC was in flight. Never cancel a different authorization interval.
        latest = conn.execute('SELECT request,state FROM x402_batch_deposits WHERE id=?', (deposit_id,)).fetchone()
        if latest['state'] == 'confirmed':
            return {'depositId': deposit_id, 'state': 'confirmed'}
        if payment_operations.unseal(latest['request']) != record:
            raise ChannelUnavailable('Deposit preparation changed; reconcile the current request.')
        conn.execute("UPDATE x402_batch_deposits SET state='expired',updated_at=? WHERE id=?", (spend_service._now(), deposit_id))
    return {'depositId': deposit_id, 'state': 'expired'}
