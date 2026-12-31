"""Durable identity for an outbound paid operation, separate from its payment.

Only encrypted payment headers/results are persisted. No URL, body, signature or
private key appears in diagnostics. Pending fingerprints deduplicate SDK retries
which lack a caller key; explicit identities survive successful completion too.
"""
from __future__ import annotations

import hashlib
import json
import math
import secrets
import uuid
from contextvars import ContextVar
from dataclasses import dataclass

from src.services import spend_service
from src.shared.crypto.fernet import decrypt, encrypt, require_existing_master_key
from src.shared.errors import ValidationError, X402PaymentUncertain
from src.shared.logging import get_logger

_log = get_logger(__name__)

current_operation: ContextVar[str | None] = ContextVar('x402_operation', default=None)
MAX_RESULT_BYTES = 8 * 1024 * 1024


@dataclass
class PaymentAttempt:
    operation_id: str


current_attempt: ContextVar[PaymentAttempt | None] = ContextVar('payment_attempt', default=None)


def fingerprint(payer: str, network: str, method: str, resource: str, content: bytes) -> str:
    digest = hashlib.sha256()
    for part in (payer.lower().encode(), network.encode(), method.upper().encode(), resource.encode(), content):
        digest.update(len(part).to_bytes(8, 'big'))
        digest.update(part)
    return digest.hexdigest()


def _recover_pending(digest: str, operation_id: str | None) -> str | None:
    from src.services import payment_reconciliation_worker as worker

    try:
        with spend_service._budget_transaction() as conn:
            row = conn.execute(
                "SELECT id FROM x402_operations WHERE fingerprint = ? AND state = 'pending' "
                "AND (? IS NULL OR id = ?) ORDER BY created_at, id LIMIT 1",
                (digest, operation_id, operation_id),
            ).fetchone()
        if row is not None:
            from src.services.batch_payer import restore_prepared_proof
            restore_prepared_proof(row['id'])
            with spend_service._budget_transaction() as conn:
                batch = conn.execute('SELECT channel_id,prepared FROM x402_batch_authorizations WHERE operation_id=?',
                                     (row['id'],)).fetchone()
            if batch:
                from src.services.batch_payer import recover_channel_operation
                recover_channel_operation(batch['channel_id'], operation_id=row['id'])
                return row['id']
            from src.services.x402_reconciliation import reconcile_unspendable
            for reservation_id in reservation_ids(row['id']):
                result = reconcile_unspendable(reservation_id)
                if result and result.get('ledger_changed'):
                    _log.info('x402.operation.authorization_closed', operation_id=row['id'],
                              reservation_id=reservation_id, outcome=result['outcome'])
            if worker.configured_urls():
                worker.run_once(operation_id=row['id'], batch_size=1)
    except Exception as error:
        _log.warning('x402.operation.recovery_unavailable', error_type=type(error).__name__)


def begin(digest: str, operation_id: str | None = None) -> tuple[dict, bool]:
    if operation_id is not None:
        try:
            operation_id = str(uuid.UUID(operation_id))
        except (ValueError, TypeError, AttributeError):
            raise ValidationError('Payment operation identity must be a UUID.') from None
        with spend_service._budget_transaction() as conn:
            for _ in range(64):
                link = conn.execute('SELECT next_id FROM x402_recovery_state WHERE operation_id=?', (operation_id,)).fetchone()
                if not link or not link['next_id']:
                    break
                operation_id = link['next_id']
            else:
                raise ValidationError('Payment recovery history limit reached.')
    recovered_id = _recover_pending(digest, operation_id)
    with spend_service._budget_transaction() as conn:
        lookup_id = operation_id or recovered_id
        row = conn.execute('SELECT * FROM x402_operations WHERE id = ?', (lookup_id,)).fetchone() if lookup_id else None
        for _ in range(64):
            link = conn.execute('SELECT next_id FROM x402_recovery_state WHERE operation_id=?', (row['id'],)).fetchone() if row else None
            if not link or not link['next_id']:
                break
            row = conn.execute('SELECT * FROM x402_operations WHERE id=?', (link['next_id'],)).fetchone()
        else:
            raise ValidationError('Payment recovery history limit reached.')
        if row is not None:
            if row['fingerprint'] != digest:
                raise ValidationError('Payment operation identity was reused with different request parameters.')
            if row['state'] == 'unsigned_failed':
                previous = conn.execute('SELECT 1 FROM x402_payments WHERE operation_id = ? LIMIT 1', (row['id'],)).fetchone()
                if previous:
                    if not _proven_unpaid(conn, row['id']):
                        raise ValidationError('This payment attempt is closed; use a new operation identity.')
                    recovery = conn.execute('SELECT * FROM x402_recovery_state WHERE operation_id=?', (row['id'],)).fetchone()
                    if recovery and recovery['replacement_allowed']:
                        oid, now = str(uuid.uuid4()), spend_service._now()
                        conn.execute("INSERT INTO x402_operations(id,fingerprint,state,created_at,updated_at) VALUES (?,?,'pending',?,?)", (oid,digest,now,now))
                        conn.execute('INSERT INTO x402_recovery_state(operation_id,action_id,token) VALUES (?,?,?)', (oid,recovery['action_id'],recovery['token']))
                        conn.execute('UPDATE x402_recovery_state SET next_id=? WHERE operation_id=?', (oid,row['id']))
                        return {'id': oid, 'state': 'pending', 'payment_headers': None, 'response': None}, True
                    if not row['payment_headers']:
                        error = X402PaymentUncertain(
                            operation_id=row['id'],
                            reservation_ids=[p[0] for p in conn.execute('SELECT id FROM x402_payments WHERE operation_id=?', (row['id'],))],
                            upstream_error='legacy_recovery_proof_missing',
                        )
                        error.payment_state = 'released'
                        raise error
                    return dict(row), False
                # A failure before any reservation is safe to reclaim.
                conn.execute("UPDATE x402_operations SET state = 'pending', updated_at = ? WHERE id = ?",
                             (spend_service._now(), row['id']))
                return {**dict(row), 'state': 'pending'}, True
            return dict(row), False
        if operation_id is None:
            row = conn.execute(
                "SELECT * FROM x402_operations WHERE fingerprint = ? AND state = 'pending' ORDER BY created_at, id LIMIT 1",
                (digest,),
            ).fetchone()
            if row is not None:
                return dict(row), False
        oid, now = operation_id or str(uuid.uuid4()), spend_service._now()
        conn.execute("INSERT INTO x402_operations(id, fingerprint, state, created_at, updated_at) VALUES (?, ?, 'pending', ?, ?)",
                     (oid, digest, now, now))
        return {'id': oid, 'state': 'pending', 'payment_headers': None, 'response': None}, True


def require_unsigned(conn, operation_id: str) -> None:
    row = conn.execute('SELECT state FROM x402_operations WHERE id = ?', (operation_id,)).fetchone()
    ids = [r[0] for r in conn.execute("SELECT id FROM x402_payments WHERE operation_id = ? AND state != 'released'", (operation_id,))]
    if row is None or row['state'] != 'pending' or ids:
        raise X402PaymentUncertain(operation_id=operation_id, reservation_ids=ids)


def reservation_ids(operation_id: str) -> list[str]:
    with spend_service._budget_transaction() as conn:
        return [r[0] for r in conn.execute('SELECT id FROM x402_payments WHERE operation_id = ?', (operation_id,))]


def proven_unpaid(operation_id: str) -> bool:
    """Allow explicit replacement only after every reservation is finalized unused."""
    with spend_service._budget_transaction() as conn:
        return _proven_unpaid(conn, operation_id)


def _proven_unpaid(conn, operation_id):
    operation = conn.execute('SELECT state FROM x402_operations WHERE id = ?', (operation_id,)).fetchone()
    if operation is None or operation['state'] != 'unsigned_failed':
        return False
    payments = conn.execute(
        "SELECT p.state, p.release_reason, p.transaction_hash, EXISTS ("
        "SELECT 1 FROM x402_reconciliation_evidence e WHERE e.reservation_id = p.id "
        "AND e.outcome = p.release_reason) AS has_evidence "
        "FROM x402_payments p WHERE p.operation_id = ?", (operation_id,),
    ).fetchall()
    return bool(payments) and all(
        p['state'] == 'released' and not p['transaction_hash'] and p['has_evidence']
        and p['release_reason'] in {'expired_unused_at_finalized_block', 'cancelled_at_finalized_block'}
        for p in payments
    )


def recovery_headers(operation_id: str) -> dict:
    with spend_service._budget_transaction() as conn:
        rows = conn.execute("SELECT transaction_hash FROM x402_payments WHERE operation_id = ? AND state = 'settled'",
                            (operation_id,)).fetchall()
        if len(rows) == 1 and rows[0]['transaction_hash']:
            return {'X-Payment-Recovery-Transaction': rows[0]['transaction_hash']}
        cancelled = conn.execute("SELECT e.evidence_json FROM x402_reconciliation_evidence e JOIN x402_payments p ON p.id=e.reservation_id "
                                 "WHERE p.operation_id=? AND p.state='released' AND e.outcome='cancelled_at_finalized_block'",
                                 (operation_id,)).fetchall()
        if len(cancelled) == 1:
            transaction = json.loads(cancelled[0]['evidence_json']).get('evidence', {}).get('transaction')
            if transaction:
                return {'X-Payment-Recovery-Transaction': transaction}
    return {}


def identity_headers(operation_id: str) -> dict:
    with spend_service._budget_transaction() as conn:
        row = conn.execute('SELECT * FROM x402_recovery_state WHERE operation_id=?', (operation_id,)).fetchone()
        if not row or not row['token']:
            original = conn.execute('SELECT payment_headers FROM x402_operations WHERE id=?', (operation_id,)).fetchone()
            saved = unseal(original['payment_headers']) if original and original['payment_headers'] else {}
            token = saved.get('headers', {}).get('X-Payment-Recovery-Token') or secrets.token_urlsafe(32)
            conn.execute('INSERT INTO x402_recovery_state(operation_id,action_id,token) VALUES (?,?,?) '
                         'ON CONFLICT(operation_id) DO UPDATE SET token=excluded.token',
                         (operation_id, operation_id, seal({'token': token})))
            row = conn.execute('SELECT * FROM x402_recovery_state WHERE operation_id=?', (operation_id,)).fetchone()
        return {'X-Payment-Action-Id': row['action_id'], 'X-Payment-Recovery-Token': unseal(row['token'])['token']}


def record_replacement_permission(operation_id: str, allowed: bool) -> None:
    if allowed is not True:
        return
    identity_headers(operation_id)
    with spend_service._budget_transaction() as conn:
        conn.execute('UPDATE x402_recovery_state SET replacement_allowed=1 WHERE operation_id=?', (operation_id,))


def seal(value: dict) -> bytes:
    require_existing_master_key()
    return encrypt(json.dumps(value, separators=(',', ':')).encode())


def unseal(value: bytes) -> dict:
    return json.loads(decrypt(value))


def save_headers(operation_id: str, headers: dict) -> None:
    encrypted = seal(headers)
    with spend_service._budget_transaction() as conn:
        cursor = conn.execute("UPDATE x402_operations SET payment_headers = ?, updated_at = ? WHERE id = ? AND state = 'pending' AND payment_headers IS NULL",
                              (encrypted, spend_service._now(), operation_id))
        if cursor.rowcount != 1:
            raise X402PaymentUncertain(operation_id=operation_id)


def complete(operation_id: str, result: dict) -> None:
    encrypted = seal(result)
    with spend_service._budget_transaction() as conn:
        from src.services.refund_service import watch_failed_operation
        watch_failed_operation(conn, operation_id, result)
        conn.execute("UPDATE x402_operations SET state = 'complete', response = ?, payment_headers = NULL, updated_at = ? WHERE id = ? AND state = 'pending'",
                     (encrypted, spend_service._now(), operation_id))


def abandon_unsigned(operation_id: str) -> None:
    with spend_service._budget_transaction() as conn:
        conn.execute("UPDATE x402_operations SET state = 'unsigned_failed', updated_at = ? WHERE id = ? AND state = 'pending' "
                     "AND payment_headers IS NULL AND NOT EXISTS (SELECT 1 FROM x402_payments WHERE operation_id = ? AND state != 'released')",
                     (spend_service._now(), operation_id, operation_id))


def tracked_payment(function):
    """Operation identity for explicit async HTTP/MCP payer entrypoints."""
    import functools
    import inspect
    from dataclasses import asdict

    @functools.wraps(function)
    async def execute(*args, **kwargs):
        import httpx

        from src.services import x402_payer
        parameters = inspect.signature(function).bind(*args, **kwargs)
        parameters.apply_defaults()
        values = parameters.arguments
        headers = httpx.Headers(values.get('headers') or {})
        resource = values.get('url') or values.get('resource')
        if any(k.lower() in {'authorization', 'x-api-key', 'payment-signature', 'x-payment'} for k in headers) or httpx.URL(resource).userinfo:
            raise ValidationError('Payment requests cannot contain credentials or an existing signature.')
        if values.get('resource'):
            url = httpx.URL(resource)
            if not url.host or url.query or url.fragment or not (url.scheme == 'https' or (url.scheme == 'http' and url.host in {'localhost', '127.0.0.1', '::1'})):
                raise ValidationError('MCP resources require HTTPS or HTTP loopback without queries or fragments.')
            arguments = values.get('arguments')
            if not isinstance(values.get('name'), str) or not values['name'] or (arguments is not None and not isinstance(arguments, dict)):
                raise ValidationError('MCP calls require a tool name and an argument object.')
            try:
                values['arguments'] = json.loads(json.dumps(arguments or {}, allow_nan=False))
            except (ValueError, TypeError):
                raise ValidationError('MCP arguments must be JSON values.') from None
        if values.get('url'):
            url = httpx.URL(resource)
            if not url.host or not (url.scheme == 'https' or (
                url.scheme == 'http' and url.host in {'localhost', '127.0.0.1', '::1'}
            )):
                raise ValidationError('Payment requests require HTTPS or HTTP loopback.')
            timeout = values['timeout']
            if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
                raise ValidationError('The payment request timeout must be finite and positive.')
            # Only the operation transport may attach its private recovery token.
            headers.pop('X-Payment-Recovery-Token', None)
            values['headers'] = dict(headers)
        payer = x402_payer.resolve_payer_wallet(values.get('wallet_address'))
        network = x402_payer.get_network()
        content = values.get('content') or b''
        if isinstance(content, str):
            content = content.encode()
        if values.get('resource') and values['arguments']:
            content = json.dumps({'name': values['name'], 'arguments': values['arguments']}, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        if values.get('expected_payment') is not None:
            content += json.dumps(values['expected_payment'], sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
        method = values.get('method') or 'MCP:' + values.get('name', '')
        digest = fingerprint(payer, network, method, resource, content)
        import anyio
        operation, created = await anyio.to_thread.run_sync(
            begin, digest, values.get('operation_id') or headers.get('X-Payment-Operation-Id'),
        )
        oid = operation['id']
        attempt = current_attempt.get()
        if values.get('resource') and attempt is not None:
            attempt.operation_id = oid
        if not created:
            if operation['response']:
                cached = unseal(operation['response'])
                if 'status' in cached:
                    import base64
                    response = httpx.Response(cached['status'], headers=cached['headers'], content=base64.b64decode(cached['body']))
                    settlement = x402_payer.decode_settlement(response, payer=payer, network=network, operation_id=oid)
                    return x402_payer.PaymentResult(status_code=response.status_code, body=x402_payer._decode_body(response), paid=settlement is not None,
                                                   transaction=settlement.get('transaction') if settlement else None, network=network, payer=payer,
                                                   payment_scheme=settlement.get('scheme', 'exact') if settlement else 'exact',
                                                   payment_state=x402_payer.settlement_payment_state(settlement))
                if values.get('resource'):
                    from mcp.types import CallToolResult
                    raw = cached.get('mcp_result') or {'content': cached['body']}
                    cached['body'] = CallToolResult.model_validate(raw).content
                return x402_payer.PaymentResult(**cached)
            if operation['payment_headers']:
                from src.services.batch_payer import funded_replay_ready
                try:
                    ready = await anyio.to_thread.run_sync(funded_replay_ready, oid)
                except Exception:
                    raise X402PaymentUncertain(operation_id=oid, reservation_ids=reservation_ids(oid)) from None
                if not ready:
                    return x402_payer.PaymentResult(status_code=202, body={'operation_id': oid, 'state': 'pending'},
                        paid=False, network=network, payer=payer,
                        payment_scheme='batch-settlement', payment_state='pending')
            if values.get('resource') and operation['payment_headers']:
                recovery = unseal(operation['payment_headers'])
                if recovery.get('transport') == 'mcp' and recovery.get('idempotency') == 'v1':
                    try:
                        session = values['session']
                        await session.initialize()
                        identity = identity_headers(oid)
                        payment_meta = {**recovery['meta'].get('mangrove/payment', {}), 'action_id': identity['X-Payment-Action-Id']}
                        hint = recovery_headers(oid).get('X-Payment-Recovery-Transaction')
                        if hint:
                            payment_meta['transaction'] = hint
                        raw = await session.call_tool(name=values['name'], arguments=values['arguments'], meta={**recovery['meta'], 'mangrove/payment': payment_meta})
                        record_replacement_permission(oid, (raw.meta or {}).get('mangrove/payment', {}).get('replacement_allowed') is True)
                        result = x402_payer.mcp_payment_result(raw, payer=payer, reservations=reservation_ids(oid), resource=resource)
                        if result.payment_state == 'pending':
                            record_response_diagnostics(oid, result.status_code, (result.mcp_result or {}).get('structuredContent', result.body))
                            return result
                        encoded = json.loads(json.dumps(asdict(result), default=lambda value: value.model_dump(by_alias=True)))
                        if len(json.dumps(encoded).encode()) <= MAX_RESULT_BYTES:
                            complete(oid, encoded)
                        return result
                    except X402PaymentUncertain as error:
                        error.operation_id = oid
                        raise
                    except Exception:
                        raise X402PaymentUncertain(operation_id=oid, reservation_ids=reservation_ids(oid)) from None
            if values.get('url') and operation['payment_headers']:
                recovery = unseal(operation['payment_headers'])
                if recovery.get('idempotency') == 'v1':
                    try:
                        outgoing = httpx.Headers(headers)
                        outgoing.update(recovery['headers'])
                        outgoing.update(identity_headers(oid))
                        outgoing.update(recovery_headers(oid))
                        outgoing['X-Payment-Operation-Id'] = oid
                        async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(trust_env=False),
                                                     timeout=values['timeout'], trust_env=False, follow_redirects=False) as client:
                            response = await client.request(method, resource, headers=outgoing, content=content)
                        record_replacement_permission(oid, response.headers.get('X-Payment-Replacement-Allowed') == 'true')
                        ids = reservation_ids(oid)
                        settlement = x402_payer.decode_settlement(response, payer=payer, network=network, operation_id=oid)
                        if settlement is None and response.headers.get('X-Payment-Operation-State') == 'pending':
                            from src.services.batch_payer import pending_authorization
                            if pending_authorization(operation_id=oid):
                                record_response_diagnostics(oid, response.status_code, x402_payer._decode_body(response))
                                return x402_payer.PaymentResult(status_code=response.status_code, body=x402_payer._decode_body(response),
                                    paid=False, network=network, payer=payer, payment_scheme='batch-settlement', payment_state='pending')
                        if settlement is None:
                            error = x402_payer.unconfirmed_response_error(response, ids)
                            error.operation_id = oid
                            raise error
                        spend_service.reconcile(ids, status_code=response.status_code, settlement=settlement)
                        if response.headers.get('X-Payment-Operation-State') == 'pending':
                            error = x402_payer.unconfirmed_response_error(response, ids)
                            error.operation_id = oid
                            error.payment_state = 'settled'
                            raise error
                        result = x402_payer.PaymentResult(status_code=response.status_code, body=x402_payer._decode_body(response), paid=True,
                                                         transaction=settlement.get('transaction'), network=network, payer=payer,
                                                         payment_scheme=settlement.get('scheme', 'exact'),
                                                         payment_state=x402_payer.settlement_payment_state(settlement))
                        complete(oid, asdict(result))
                        return result
                    except X402PaymentUncertain:
                        raise
                    except Exception:
                        # A recovery transport or ledger failure cannot justify
                        # another payment. Do not expose URLs or provider text.
                        raise X402PaymentUncertain(operation_id=oid) from None

            raise X402PaymentUncertain(operation_id=oid, reservation_ids=reservation_ids(oid))
        token = current_operation.set(oid)
        try:
            result = await function(*parameters.args, **parameters.kwargs)
            if result.payment_state == 'pending':
                record_response_diagnostics(oid, result.status_code, (result.mcp_result or {}).get('structuredContent', result.body))
                return result
            if isinstance(result.body, dict) and result.body.get('error') in {
                'payment_operation_pending', 'payment_result_persistence_pending', 'payment_receipt_persistence_pending',
            }:
                diagnostics = x402_payer._safe_uncertain_metadata(result.body)
                diagnostics['upstream_status'] = result.status_code
                error = X402PaymentUncertain(operation_id=oid, reservation_ids=reservation_ids(oid), **diagnostics)
                error.payment_state = 'settled' if result.paid else 'unresolved'
                raise error
            try:
                if reservation_ids(oid):
                    encoded = json.loads(json.dumps(asdict(result), default=lambda value: value.model_dump(by_alias=True)))
                    if len(json.dumps(encoded).encode()) <= MAX_RESULT_BYTES:
                        complete(oid, encoded)
            except Exception:
                error = X402PaymentUncertain(operation_id=oid)
                error.payment_state = 'settled' if result.paid else 'unresolved'
                raise error from None
            return result
        except X402PaymentUncertain as error:
            error.operation_id = oid
            raise
        finally:
            current_operation.reset(token)
            try:
                abandon_unsigned(oid)
            except Exception as error:
                _log.warning('x402.operation.cleanup_pending', operation_id=oid, error_type=type(error).__name__)
    @functools.wraps(function)
    async def wrapped(*args, **kwargs):
        try:
            return await execute(*args, **kwargs)
        except X402PaymentUncertain as error:
            record_uncertainty(error)
            raise
    return wrapped


def _read_diagnostics(value) -> dict:
    from src.shared.errors import payment_diagnostics
    try:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError
        metadata = json.loads(value)
        if not isinstance(metadata, dict):
            raise ValueError
        allowed = payment_diagnostics().keys()
        return payment_diagnostics(**{key: metadata[key] for key in allowed if key in metadata})
    except (ValueError, TypeError, RecursionError):
        return payment_diagnostics(upstream_error_status='unreadable', upstream_reason_status='unreadable')


def record_response_diagnostics(operation_id, status, body) -> None:
    """Record failed status reads/accepted pending responses without changing recovery."""
    if type(status) is not int or not 400 <= status <= 599:
        return
    from src.shared.errors import payment_diagnostics
    readable = isinstance(body, dict)
    body = body if readable else {}
    diagnostics = payment_diagnostics(upstream_status=status, upstream_error=body.get('error'),
        upstream_reason=body.get('reason'), correlation_id=body.get('correlation_id'),
        upstream_error_status=None if readable else 'unreadable',
        upstream_reason_status=None if readable else 'unreadable')
    record_uncertainty(X402PaymentUncertain(operation_id=operation_id, **diagnostics))


def record_uncertainty(error: X402PaymentUncertain) -> None:
    """Retain safe evidence without changing payment, channel or recovery state.

    Local duplicate/recovery errors reuse the last observed upstream diagnostic;
    they must not erase it with an empty record. A late failure cannot reopen a
    completed operation. Diagnostic I/O failure never masks payment uncertainty.
    """
    if not error.operation_id:
        return
    from src.shared.errors import payment_diagnostics
    fields = payment_diagnostics().keys()
    public = error.to_dict()
    metadata = {key: public[key] for key in fields}
    observed = (metadata['upstream_status'] is not None or
                any(metadata[key] != 'missing' for key in ('upstream_error_status', 'upstream_reason_status')))
    try:
        with spend_service._budget_transaction() as conn:
            row = conn.execute('SELECT metadata FROM x402_operation_diagnostics WHERE operation_id=?',
                               (error.operation_id,)).fetchone()
            if observed:
                conn.execute("INSERT INTO x402_operation_diagnostics(operation_id,metadata,observed_at) "
                             "SELECT id,?,? FROM x402_operations WHERE id=? AND state='pending' "
                             "ON CONFLICT(operation_id) DO UPDATE SET metadata=excluded.metadata, observed_at=excluded.observed_at",
                             (json.dumps(metadata), spend_service._now(), error.operation_id))
            elif row:
                for key, value in _read_diagnostics(row['metadata']).items():
                    if key != 'correlation_id' or value is not None:
                        setattr(error, key, value)
    except Exception as failure:
        _log.warning('x402.operation.diagnostics_unavailable', error_type=type(failure).__name__)


def pending_status() -> list[dict]:
    """Identifiers and payment state only; recovery secrets never leave storage."""
    with spend_service._budget_transaction() as conn:
        rows = conn.execute("SELECT o.id, o.created_at, d.metadata AS diagnostic_metadata, d.observed_at AS diagnostic_observed_at, "
                            "a.channel_id, a.state AS batch_state, a.charged_amount, a.requested_amount, "
                            "c.pending_operation AS channel_pending_operation, COUNT(p.id) AS payment_count, "
                            "COALESCE(SUM(CASE WHEN p.state = 'authorized' THEN p.amount_micro_usd ELSE 0 END), 0) AS pending_micro_usd, "
                            "COALESCE(SUM(CASE WHEN p.state = 'settled' THEN p.amount_micro_usd ELSE 0 END), 0) AS settled_micro_usd "
                            "FROM x402_operations o LEFT JOIN x402_payments p ON p.operation_id = o.id "
                            "LEFT JOIN x402_operation_diagnostics d ON d.operation_id=o.id "
                            "LEFT JOIN x402_batch_authorizations a ON a.operation_id=o.id "
                            "LEFT JOIN x402_batch_channels c ON c.channel_id=a.channel_id "
                            "WHERE o.state = 'pending' GROUP BY o.id ORDER BY o.created_at LIMIT 100").fetchall()
    result = []
    for row in rows:
        item = dict(row)
        metadata = item.pop('diagnostic_metadata')
        item['diagnostics'] = _read_diagnostics(metadata) if metadata is not None else None
        item['payment_scheme'] = 'batch-settlement' if item['channel_id'] else 'exact'
        item['channel_blocked'] = item.pop('channel_pending_operation') == item['id']
        charged = item.pop('charged_amount')
        item['charged_micro_usd'] = int(charged or 0) if item['channel_id'] else item['settled_micro_usd']
        requested = item.pop('requested_amount')
        item['uncertain_reserved_micro_usd'] = item['pending_micro_usd']
        if item['channel_id']:
            item['uncertain_reserved_micro_usd'] = int(requested) if item['batch_state'] in {'pending', 'review'} else 0
        item['recovery_action'] = 'recover_original_operation'
        item['retry_payment'] = False
        result.append(item)
    return result
