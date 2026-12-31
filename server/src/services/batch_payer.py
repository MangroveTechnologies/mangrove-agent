"""Official voucher client with durable admission and guarded custody signing.

Deposits require independent exact approval before a tool can use them. A tool
challenge never prepares or approves funding; unknown outcomes retain exposure.
"""
from __future__ import annotations

from types import SimpleNamespace

import httpx
from x402.mechanisms.evm.batch_settlement.client import BatchSettlementEvmScheme, BatchSettlementEvmSchemeOptions
from x402.mechanisms.evm.batch_settlement.constants import VOUCHER_TYPES
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id

from src.custody.batch import validate
from src.services import batch_payment_service, payment_operations, spend_service, wallet_manager
from src.services.batch_channels import ChannelUnavailable, ClientChannelStorage, amount
from src.shared.errors import X402PaymentUncertain


def is_mangrove_resource(resource):
    if not resource:
        raise ChannelUnavailable('Batch payments require an explicit service resource.')
    configured = httpx.URL(batch_payment_service._endpoint('channel-status'))
    target = httpx.URL(resource)
    return (target.scheme, target.host, target.port) == (configured.scheme, configured.host, configured.port)


class VoucherSigner:
    def __init__(self, parent, config, operation_id, context, requested, requirements, funding=None):
        self.parent, self.config, self.operation_id = parent, config, operation_id
        self.context, self.requested = context, requested
        self.requirements = requirements
        self.funding = funding
        self.deposit_signature = None

    @property
    def address(self):
        return self.parent.address

    def sign_typed_data(self, domain, types, primary_type, message):
        if primary_type != 'Voucher' or types != VOUCHER_TYPES:
            raise ChannelUnavailable('Tool calls cannot authorize escrow deposits or other signatures.')
        args = dict(domain=domain, types=types, primary_type=primary_type, message=message,
                    wallet_address=self.address, channel_config=self.config, deposit_salt=None)
        key, _config, ceiling, _chain = validate(**args)
        base = amount(self.context.charged_cumulative_amount)
        if ceiling != base + self.requested:
            raise ChannelUnavailable('Voucher does not match this operation price.')
        high_water = amount(self.context.signed_max_claimable or '0')
        # Count new irrevocable authority, not the whole cumulative tab again.
        prepared = {'arguments': {**args, 'message': {k: '0x' + v.hex() if isinstance(v, bytes) else v
                                                    for k, v in message.items()}},
                    'accepted': self.requirements.model_dump(by_alias=True, mode='json'),
                    'transport': getattr(self.parent, '_transport_kind', 'http')}
        if self.funding:
            prepared['funding'] = {name: self.funding[name] for name in ('id', 'arguments')}
        encrypted = payment_operations.seal(prepared)

        def record(conn, reservation):
            ClientChannelStorage().acquire_in_transaction(conn, key, self.operation_id, str(self.requested),
                                                         self.context, self.funding)
            conn.execute('INSERT INTO x402_batch_authorizations(operation_id,channel_id,reservation_id,base_cumulative,'
                         'requested_amount,signed_ceiling,prepared,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?)',
                         (self.operation_id, key, reservation, str(base), str(self.requested), str(ceiling),
                          encrypted, 'pending', spend_service._now()))

        reservation = spend_service.reserve(value=max(0, ceiling - high_water), wallet_address=self.address,
            payee=self.config['receiver'], network=f"eip155:{domain['chainId']}", asset=self.config['token'],
            operation_id=self.operation_id, resource=self.parent._resource, on_reserved=record)
        self.parent._reservations.append(reservation)
        # A lost custody response is ambiguous. Keep the reservation until the
        # original operation is recovered; do not guess that nothing was signed.
        from src.custody.client import CustodyRefused
        try:
            if self.funding:
                # Both original requests were journaled before either signature.
                # The deposit signer independently enforces its exact approval.
                self.deposit_signature = wallet_manager.sign_batch_payment(**self.funding['arguments'])
            signature = wallet_manager.sign_batch_payment(**args)
        except CustodyRefused:
            if self.funding:
                # A deposit may already be signed. Keep the linked operation
                # and every hold until authoritative recovery resolves it.
                raise
            def refused(conn):
                conn.execute("UPDATE x402_batch_authorizations SET state='refused',updated_at=? WHERE operation_id=?",
                             (spend_service._now(), self.operation_id))
                conn.execute('UPDATE x402_batch_channels SET pending_operation=NULL,updated_at=? '
                             'WHERE channel_id=? AND pending_operation=?', (spend_service._now(), key, self.operation_id))
            spend_service.release_unsigned(reservation, on_released=refused)
            self.parent._reservations.remove(reservation)
            raise
        context = self.context.copy()
        context.signed_max_claimable = str(max(high_water, ceiling))
        if ceiling >= high_water:
            context.signature = '0x' + signature.hex()
        ClientChannelStorage().set(key, context)
        return signature


class GuardedBatchScheme(BatchSettlementEvmScheme):
    def __init__(self, parent):
        self.parent = parent
        super().__init__(parent, BatchSettlementEvmSchemeOptions(storage=ClientChannelStorage(),
                         deposit_strategy=self._refuse_deposit, payer_authorizer=parent.address))
        # State is reconciled against the saved operation by accept_receipt,
        # not blindly advanced by transport hooks with an unbound response.
        self.scheme_hooks = SimpleNamespace()

    @staticmethod
    def _refuse_deposit(_context):
        raise ChannelUnavailable('Escrow funding requires independent human approval. Prepare a deposit in setup.')

    def create_payment_payload(self, requirements, extensions=None):
        if not is_mangrove_resource(self.parent._resource):
            raise ChannelUnavailable('Batch payments are restricted to the configured MangroveAI service.')
        extra = requirements.extra or {}
        if extra.get('voucherManager', 'server') != 'server':
            raise ChannelUnavailable('Only the reviewed server-managed batch mode is enabled.')
        # The SDK's salt selects the channel for this new authorization. Never
        # change saved proofs, pending requests, or recovery identities here.
        self._salt = batch_payment_service.selected_channel_salt(self.parent.address, str(requirements.network))
        config = self.build_channel_config(requirements)
        key = compute_channel_id(config, str(requirements.network)).lower()
        recover_channel_operation(key)
        inventory = batch_payment_service.status(accounting=True)
        current = next((c for c in inventory['channels'] if c['channelId'].lower() == key), None)
        operation_id = payment_operations.current_operation.get()
        with spend_service._budget_transaction() as conn:
            pending_deposit = conn.execute("SELECT 1 FROM x402_batch_deposits WHERE channel_id=? "
                "AND state NOT IN ('confirmed','expired','cancelled')", (key,)).fetchone()
        funding = None
        included = pending_deposit and batch_payment_service.included_funding_ready(key, current)
        if pending_deposit and not included:
            funding = batch_payment_service.funding_for_tool(key, config.to_dict(), requirements, operation_id, current)
        elif not current or current.get('state') != 'ready' or current.get('canAuthorize') is not True:
            reason = ('The selected escrow channel requires review. Existing funds remain in escrow.'
                      if current and current.get('state') == 'review' else
                      'The selected escrow channel has a pending withdrawal.'
                      if current and current.get('state') == 'withdrawing' else
                      'The selected escrow channel is not ready for payments. Refresh its status in Wallet overview.')
            raise ChannelUnavailable(reason + ' No new deposit was made by this request.')
        context = self._storage.get(key)
        if context is None:
            raise ChannelUnavailable("Channel metadata is missing.")
        self._voucher_signer = VoucherSigner(self.parent, config.to_dict(), operation_id, context,
                                            amount(requirements.amount), requirements, funding)
        try:
            if funding:
                # Use the SDK's real-request voucher builder, but never its
                # automatic deposit authorizer (which would choose new terms).
                ceiling = amount(context.charged_cumulative_amount) + amount(requirements.amount)
                voucher = self._create_voucher_payload(key, str(ceiling), str(requirements.network), config)
                payload = batch_payment_service.funded_payload(config.to_dict(), key, ceiling,
                    bytes.fromhex(voucher['voucher']['signature'].removeprefix('0x')), funding,
                    self._voucher_signer.deposit_signature)
                batch_payment_service.save_funded_payload(funding, payload, operation_id)
                return payload
            return super().create_payment_payload(requirements, extensions)
        except Exception:
            with spend_service._budget_transaction() as conn:
                reserved = conn.execute('SELECT 1 FROM x402_batch_authorizations WHERE operation_id=?', (operation_id,)).fetchone()
            if not reserved:
                self._storage.finish(key, operation_id)  # Refused before any signing request.
            raise


def restore_prepared_proof(operation_id):
    """Retry the same custody request after a crash, never authorize a new ceiling."""
    import base64
    import json

    with spend_service._budget_transaction() as conn:
        row = conn.execute("SELECT a.*,o.payment_headers FROM x402_batch_authorizations a JOIN x402_operations o "
                           "ON o.id=a.operation_id WHERE a.operation_id=? AND a.state='pending'", (operation_id,)).fetchone()
    if not row or row['payment_headers']:
        return
    prepared = payment_operations.unseal(row['prepared'])
    args = prepared['arguments']
    funding = prepared.get('funding')
    deposit_signature = wallet_manager.sign_batch_payment(**funding['arguments']) if funding else None
    signature = wallet_manager.sign_batch_payment(**args)  # Protected journal returns exact prior signature.
    storage = ClientChannelStorage()
    context = storage.get(row['channel_id'])
    if context is None:
        raise ChannelUnavailable('Channel recovery metadata is missing.')
    ceiling = int(row['signed_ceiling'])
    if ceiling >= amount(context.signed_max_claimable or '0'):
        context.signed_max_claimable = str(ceiling)
        context.signature = '0x' + signature.hex()
        storage.set(row['channel_id'], context)
    payload = {'x402Version': 2, 'accepted': prepared['accepted'], 'payload': {
        'type': 'voucher', 'channelConfig': args['channel_config'], 'voucher': {
            'channelId': row['channel_id'], 'maxClaimableAmount': str(ceiling), 'signature': '0x' + signature.hex()}}}
    if funding:
        payload['payload'] = batch_payment_service.funded_payload(args['channel_config'], row['channel_id'],
            ceiling, signature, funding, deposit_signature)
        batch_payment_service.save_funded_payload(funding, payload['payload'], operation_id)
    identity = payment_operations.identity_headers(operation_id)
    recovery = {'idempotency': 'v1', 'headers': {**identity, 'X-Payment-Operation-Id': operation_id,
        'PAYMENT-SIGNATURE': base64.b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode()}}
    if prepared['transport'] == 'mcp':
        recovery.update(transport='mcp', meta={'x402/payment': payload, 'mangrove/payment': {
            'operation_id': operation_id, 'action_id': identity['X-Payment-Action-Id'],
            'recovery_token': identity['X-Payment-Recovery-Token']}})
    payment_operations.save_headers(operation_id, recovery)


def _recovery_request(operation_id, method, path, **kwargs):
    """Keep unreadable response evidence while preserving the original refusal."""
    try:
        return batch_payment_service.request(method, path, **kwargs)
    except ChannelUnavailable as error:
        if getattr(error, 'upstream_body_unreadable', False) is True:
            payment_operations.record_uncertainty(X402PaymentUncertain(
                operation_id=operation_id, upstream_status=getattr(error, 'upstream_status', None),
                upstream_error_status='unreadable', upstream_reason_status='unreadable'))
        raise


def retire_missing_channel_operation(key, operation_id, identity):
    """Ask the server to fence an absent voucher, never release on a 404 alone.

    The server verifies the original signed proof and atomically records a
    zero-charge terminal outcome before this client can release admission.
    Signed authority remains accounted for. Deposits are never retired here.
    """
    import base64
    import json

    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT a.channel_id,a.base_cumulative,a.prepared,o.payment_headers '
                           'FROM x402_batch_authorizations a JOIN x402_operations o ON o.id=a.operation_id '
                           "WHERE a.operation_id=? AND a.state='pending'", (operation_id,)).fetchone()
    if not row or row['channel_id'] != key or payment_operations.unseal(row['prepared']).get('funding'):
        raise ChannelUnavailable('The original payment requires recovery; no replacement was authorized.')
    if not row['payment_headers']:
        restore_prepared_proof(operation_id)  # Exact original custody journal only.
        with spend_service._budget_transaction() as conn:
            headers = conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?', (operation_id,)).fetchone()[0]
    else:
        headers = row['payment_headers']
    saved = payment_operations.unseal(headers)
    if saved.get('transport') == 'mcp':
        proof = saved.get('meta', {}).get('x402/payment')
    else:
        proof = json.loads(base64.b64decode(saved['headers']['PAYMENT-SIGNATURE'], validate=True))
    if (not isinstance(proof, dict) or proof.get('payload', {}).get('type') != 'voucher'
            or proof['payload'].get('voucher', {}).get('channelId', '').lower() != key):
        raise ChannelUnavailable('Original voucher proof is unavailable; its reservation was retained.')
    return _recovery_request(operation_id, 'POST', 'operation-retire',
        headers={'X-Payment-Recovery-Token': identity['X-Payment-Recovery-Token']},
        json_body={'operation_id': operation_id, 'payment': proof,
                   'base_cumulative_amount': int(row['base_cumulative'])})


def recover_channel_operation(key, operation_id=None):
    """Recover a prior accepted job before admitting another channel payment."""
    from dataclasses import asdict

    from src.services import x402_payer

    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT pending_operation FROM x402_batch_channels WHERE channel_id=?', (key,)).fetchone()
    if not row or not (operation_id or row['pending_operation']):
        return
    oid = operation_id or row['pending_operation']
    identity = payment_operations.identity_headers(oid)
    code, recovered = _recovery_request(oid, 'GET', 'operation-status', params={'operation_id': oid},
        headers={'X-Payment-Recovery-Token': identity['X-Payment-Recovery-Token']})
    payment_operations.record_response_diagnostics(oid, code, recovered)
    if (code == 404 and recovered.get('state') == 'not_found' and operation_id is None
            and payment_operations.current_operation.get() != oid):
        code, recovered = retire_missing_channel_operation(key, oid, identity)
        payment_operations.record_response_diagnostics(oid, code, recovered)
    if code != 200 or recovered.get('state') != 'complete':
        state = recovered.get('state')
        if code == 404 and state == 'not_found':
            raise ChannelUnavailable('The server has no record of the original payment. Recover its saved proof; no replacement was authorized.')
        if code != 200:
            raise ChannelUnavailable('The original payment status could not be verified. Its reservation was retained.')
        raise ChannelUnavailable('The original payment is unresolved (' +
            (state if state in {'running', 'job', 'review', 'verifying', 'pending'} else 'pending') +
            '). Its channel reservation remains protected until its outcome is verified.')
    receipt = accept_receipt(recovered.get('receipt'), operation_id=oid)
    if receipt is None:
        raise ChannelUnavailable('The previous operation has no matching final charge receipt.')
    response = recovered.get('response')
    if not isinstance(response, dict):
        raise ChannelUnavailable('The original tool result is unavailable; payment receipt has been retained.')
    if 'status' in response:
        import base64
        import json
        # Saved REST response from MangroveAI, body is already base64 encoded.
        headers = {'content-type': response['content_type'],
                   'payment-response': base64.b64encode(json.dumps(receipt).encode()).decode()}
        payment_operations.complete(oid, {'status': response['status'], 'headers': headers, 'body': response['body']})
    else:
        from mcp.types import CallToolResult
        result = CallToolResult.model_validate(response)
        value = x402_payer.PaymentResult(status_code=502 if result.isError else 200, body=result.content, paid=True,
            payer=receipt['payer'], network=receipt['network'], mcp_result=result.model_dump(by_alias=True, exclude_none=True),
            payment_scheme='batch-settlement', payment_state=x402_payer.settlement_payment_state(receipt))
        import json
        payment_operations.complete(oid, json.loads(json.dumps(asdict(value), default=lambda v: v.model_dump(by_alias=True))))


def funded_replay_ready(operation_id):
    """Check batch status before permitting the original immutable POST.

    Unknown/confirming outcomes never cause another submission. The server's
    explicit funded state is its finalized deposit barrier; prepared means its
    durable one-shot submission barrier has not yet been crossed. An explicit
    authoritative not_found permits recovery of a crash before the first POST;
    authentication failures and unavailable status never mean not_found.
    Ordinary vouchers may replay only an explicitly missing operation, using
    the existing saved proof and identity. This never releases the channel lock
    or authorization exposure and cannot authorize a replacement payment.
    """
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT prepared FROM x402_batch_authorizations WHERE operation_id=?',
                           (operation_id,)).fetchone()
    if not row:
        return True
    funding = bool(payment_operations.unseal(row['prepared']).get('funding'))
    identity = payment_operations.identity_headers(operation_id)
    code, result = _recovery_request(operation_id, 'GET', 'operation-status',
        params={'operation_id': operation_id},
        headers={'X-Payment-Recovery-Token': identity['X-Payment-Recovery-Token']})
    payment_operations.record_response_diagnostics(operation_id, code, result)
    return (funding and code == 200 and result.get('state') in {'funding_prepared', 'funded'}
            or code == 404 and result.get('state') == 'not_found')


def pending_authorization(*, operation_id=None, reservation_ids=None):
    with spend_service._budget_transaction() as conn:
        if operation_id:
            row = conn.execute("SELECT operation_id FROM x402_batch_authorizations WHERE operation_id=? AND state='pending'",
                               (operation_id,)).fetchone()
            return row is not None
        if reservation_ids:
            marks = ','.join('?' for _ in reservation_ids)
            row = conn.execute(f"SELECT operation_id FROM x402_batch_authorizations WHERE reservation_id IN ({marks}) AND state='pending'",
                               tuple(reservation_ids)).fetchone()
            return row is not None
    return False


def accept_receipt(receipt, *, reservation_ids=None, operation_id=None, payer=None, network=None):
    """Validate a final server charge receipt against this saved authorization.

    This is a charge receipt, not proof of blockchain collection. Signed
    exposure stays counted; the existing exact-payment ledger is not marked
    on-chain settled by a batch receipt.
    """
    if not isinstance(receipt, dict) or receipt.get('success') is not True:
        return None
    extra = receipt.get('extra')
    if not isinstance(extra, dict) or extra.get('state') != 'complete':
        return None
    oid = extra.get('operationId')
    if not isinstance(oid, str) or (operation_id is None and not reservation_ids) or (operation_id and oid != operation_id):
        return None
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT a.*,p.wallet_address,p.network,c.context,c.config_json '
                           'FROM x402_batch_authorizations a JOIN x402_payments p ON p.id=a.reservation_id '
                           'JOIN x402_batch_channels c ON c.channel_id=a.channel_id WHERE a.operation_id=?', (oid,)).fetchone()
        if not row or (reservation_ids and row['reservation_id'] not in reservation_ids):
            return None
        if (receipt.get('payer', '').lower() != row['wallet_address'].lower() or receipt.get('network') != row['network']
                or (payer and payer.lower() != row['wallet_address'].lower()) or (network and network != row['network'])):
            return None
        state = extra.get('channelState')
        refused = (state is None and extra.get('verificationState') == 'refused'
                   and extra.get('depositState') == 'unconfirmed' and not receipt.get('transaction')
                   and bool(payment_operations.unseal(row['prepared']).get('funding')))
        if not refused and (not isinstance(state, dict) or state.get('channelId', '').lower() != row['channel_id']):
            return None
        try:
            charged = amount(extra['chargedAmount'])
            if refused and charged != 0:
                return None
            # This authenticated refusal says the original tool never ran. It
            # supplies no new channel accounting; preserve the saved baseline.
            cumulative = int(row['base_cumulative']) if refused else amount(state['chargedCumulativeAmount'])
            if charged > int(row['requested_amount']) or cumulative != int(row['base_cumulative']) + charged:
                return None
            if row['state'] == 'complete' and int(row['charged_amount']) != charged:
                return None
            context = payment_operations.unseal(row['context'])
            # Never roll back a newer response when replaying a completed call.
            context['chargedCumulativeAmount'] = str(max(amount(context['chargedCumulativeAmount']), cumulative))
            conn.execute("UPDATE x402_batch_authorizations SET charged_amount=?,state='complete',updated_at=? WHERE operation_id=?",
                         (str(charged), spend_service._now(), oid))
            conn.execute('UPDATE x402_batch_channels SET context=?,pending_operation=CASE WHEN pending_operation=? THEN NULL '
                         'ELSE pending_operation END,updated_at=? WHERE channel_id=?',
                         (payment_operations.seal(context), oid, spend_service._now(), row['channel_id']))
        except (ValueError, KeyError, TypeError):
            return None
    return {**receipt, 'scheme': 'batch-settlement', 'transaction': None}
