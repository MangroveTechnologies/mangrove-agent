"""Resume human-approved onboarding using public custody RPCs only.

This bridge never grants permission, resets usage, or treats a prepared request
as human approval. Custody owns the plan and independently verifies completion.
"""
from __future__ import annotations

import json
import logging
import os
import re
import stat
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.config import app_config
from src.custody import client
from src.custody.review_errors import REVIEW_FAILURES, public_review_code
from src.services import wallet_setup
from src.shared.errors import SigningError

_LOCK = threading.Lock()
_ACTIVE = {'funding_requested', 'funding_review', 'funding_queued', 'funding_submitting', 'funding_finalizing', 'ready'}
_ACCOUNTING_RETRY = {'challenge': None, 'attempts': 0, 'after': 0.0}
_FUNDING_OBSERVATION = {'deposit': None, 'after': 0.0}
_SELECTION_RETRY = {'token': None, 'attempts': 0, 'failures': 0, 'after': 0.0}


class SelectionSyncPending(Exception):
    pass


def _background_tick():
    try:
        progress()
    except Exception:  # noqa: BLE001 -- preserve original requests; never log private provider errors
        logging.getLogger(__name__).warning('Guided wallet connection unavailable; original setup retained')


def _selection_tick():
    """Immediate authenticated wakeup, with bounded fast retries and fallback."""
    if time.monotonic() < _SELECTION_RETRY['after']:
        return
    try:
        _background_tick()
        selection = status().get('wallet_selection') or {}
        token = selection.get('token')
        if not isinstance(token, str):
            _SELECTION_RETRY['after'] = time.monotonic() + 60
            return  # Old custody is handled by the slower compatibility check.
        if token != _SELECTION_RETRY['token']:
            _SELECTION_RETRY.update(token=token, attempts=0)
        pending = selection.get('state') != 'ready' and _SELECTION_RETRY['attempts'] < 15
        _SELECTION_RETRY['attempts'] += 1
        client.call('wallet_selection_wait', {'token': token, 'timeout': 2 if pending else 30})
        _SELECTION_RETRY.update(failures=0, after=0.0)
        _background_tick()
    except Exception:
        # No busy loop after disconnect; the scheduled retry is bounded.
        logging.getLogger(__name__).warning('Wallet selection sync unavailable; paid requests remain guarded')
        failures = min(6, _SELECTION_RETRY['failures'] + 1)
        _SELECTION_RETRY.update(failures=failures, after=time.monotonic() + min(60, 2 ** failures))


def _selection_cycle(scheduler):
    try:
        _selection_tick()
    finally:
        if scheduler.running:
            # Schedule after completion; a blocking watch must not produce
            # recurring max-instances warnings or accumulate queued jobs.
            scheduler.add_job(_selection_cycle, 'date', args=[scheduler], id='wallet-selection',
                              run_date=datetime.now(timezone.utc) + timedelta(seconds=2),
                              replace_existing=True, max_instances=1, coalesce=True)


def start_background():
    """Memory-only worker: approved setup survives closing its installer terminal."""
    if getattr(app_config, 'MANGROVE_ACCESS_MODE', None) != 'x402' or not client.configured():
        return None
    from apscheduler.executors.pool import ThreadPoolExecutor
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(executors={'default': ThreadPoolExecutor(max_workers=2)})
    scheduler.add_job(_background_tick, 'interval', seconds=60, max_instances=1, coalesce=True)
    scheduler.add_job(_selection_cycle, 'date', args=[scheduler], id='wallet-selection',
                      run_date=datetime.now(timezone.utc), max_instances=1, coalesce=True)
    scheduler.start()
    return scheduler


def status():
    if getattr(app_config, 'MANGROVE_ACCESS_MODE', None) != 'x402' or not client.configured():
        return {'supported': False}
    try:
        result = client.call('guided_setup_status', {})
    except client.CustodyRefused:
        return {'supported': False}
    if not isinstance(result, dict) or 'selected_wallet' not in result or 'plan' not in result:
        raise SigningError('Guided custody returned an invalid public status.')
    return {**result, 'supported': True, 'settings_synced': _settings_match(result)}


def _settings_match(snapshot):
    """Read-only mirror check for CLI observers; never claims payment readiness."""
    plan = snapshot.get('plan') or {}
    summary = plan.get('summary') or {}
    total = (snapshot.get('limits') or {}).get('total_micro_usd')
    return (plan.get('state') in _ACTIVE and type(total) is int
            and _plan_channel_matches(snapshot)
            and (plan.get('state') == 'ready' or summary.get('total_limit_micro_usd') == total)
            and getattr(app_config, 'X402_PAYER_WALLET', None) == snapshot.get('selected_wallet')
            and getattr(app_config, 'X402_SPEND_CAP_USD', None) == total / 1_000_000
            and getattr(app_config, 'X402_BATCH_ENABLED', False) is True)


def _plan_channel_matches(snapshot):
    legacy = '0x' + '00' * 32
    selected = snapshot.get('channel_salt', legacy)
    planned = ((snapshot.get('plan') or {}).get('summary') or {}).get('channel_salt', legacy)
    return (isinstance(selected, str) and re.fullmatch(r'0x[0-9a-f]{64}', selected) is not None
            and selected == planned)


def _config_path():
    home = app_config.agent_home()
    directory = Path(home) / 'config' if home else Path(__file__).resolve().parents[1] / 'config'
    return directory / f'{app_config.ENVIRONMENT}-config.json'


def _save_public(updates):
    """Preserve all unrelated configuration and all durable spending usage."""
    path = _config_path()
    if path.is_symlink():
        raise SigningError('Guided setup refuses a symlink configuration.')
    config = json.loads(path.read_text())
    if not isinstance(config, dict):
        raise SigningError('Guided setup configuration is invalid.')
    changed = any(config.get(key) != value for key, value in updates.items())
    if changed:
        config.update(updates)
        fd, temporary = tempfile.mkstemp(prefix='.guided-wallet-', dir=path.parent)
        try:
            with os.fdopen(fd, 'w') as stream:
                os.chmod(temporary, 0o600)
                json.dump(config, stream, indent=2, allow_nan=False)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
    for key, value in updates.items():
        setattr(app_config, key, value)


def _mirror(snapshot):
    wallet = snapshot.get('selected_wallet')
    if not isinstance(wallet, str) or not re.fullmatch(r'0x[0-9a-fA-F]{40}', wallet):
        return False
    readiness = wallet_setup.status(wallet)
    if (readiness.get('service') != 'ready' or readiness.get('wallet') != 'backed_up'
            or readiness.get('identity') != 'approved'
            or readiness.get('network') != f"eip155:{snapshot.get('chain_id')}"):
        return False
    updates = {'X402_PAYER_WALLET': wallet}
    plan = snapshot.get('plan') or {}
    # A draft or failed funding plan does not revoke already active permission. Keep
    # mirroring/acknowledging that current policy after a restart or lease expiry;
    # otherwise custody waits for acknowledgement before human approval while
    # this bridge waits for human approval before acknowledging. Never mirror
    # the draft's proposed cap or start its funding.
    selected_ready = bool(snapshot.get('wallet_selection')) and (not plan or plan.get('state') in {'draft', 'needs_review'})
    active = (plan.get('state') in _ACTIVE or selected_ready) and readiness.get('payment_policy') in {'configured', 'limit_reached'}
    if active:
        if not selected_ready and not _plan_channel_matches(snapshot):
            return False
        limits = readiness.get('limits') or {}
        total = limits.get('lifetime_micro_usd')
        summary = plan.get('summary') or {}
        mismatched_plan = (not selected_ready and (
            (plan.get('state') != 'ready' and total != summary.get('total_limit_micro_usd'))
            or summary.get('wallet_address', '').lower() != wallet.lower()
            or summary.get('chain_id') != snapshot.get('chain_id')
            or summary.get('service_origin') != snapshot.get('service_origin')))
        if type(total) is not int or total <= 0 or mismatched_plan:
            return False
        schemes = readiness.get('payment_schemes')
        if not isinstance(schemes, list) or 'batch' not in schemes:
            return False
        updates.update(X402_SPEND_CAP_USD=total / 1_000_000, X402_BATCH_ENABLED=True)
    _save_public(updates)
    selection = snapshot.get('wallet_selection')
    if active and selection and readiness.get('payment_policy') == 'configured':
        try:
            client.call('wallet_selection_ack', {'token': selection['token'], 'wallet_address': wallet})
        except Exception as error:
            raise SelectionSyncPending() from error
    return active


def _report(plan, phase, **details):
    return client.call('guided_setup_report', {'plan_id': plan['id'], 'phase': phase, **details})


@contextmanager
def _process_lock():
    """Serialize progress across workers; crash release never deletes financial state."""
    import fcntl
    path = _config_path().parent / '.guided-progress.lock'
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise SigningError('Guided progress lock has unsafe permissions.')
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
        os.close(descriptor)


def _sync_accounting(snapshot, batch):
    challenge = snapshot.get('accounting_challenge')
    if not isinstance(challenge, str) or not re.fullmatch(r'[0-9a-f]{64}', challenge):
        return
    if time.monotonic() < _ACCOUNTING_RETRY['after']:
        return
    try:
        params = {'challenge': challenge}
        if snapshot.get('recovery_receipt_version') == 2:
            params['recovery'] = '1'
        code, response = batch.request('GET', 'channel-status', params=params)
        receipt = response.get('recovery_receipt' if params.get('recovery') == '1' else 'accounting_receipt')
        if code == 200 and isinstance(receipt, dict):
            client.call('guided_accounting_report', {'receipt': receipt})
            _ACCOUNTING_RETRY.update(challenge=challenge, attempts=0, after=0.0)
            return
        raise SigningError('Verified accounting is unavailable.')
    except Exception:  # Optional verified billing cannot hide a confirmed deposit.
        attempts = min(_ACCOUNTING_RETRY['attempts'] + 1, 6)
        _ACCOUNTING_RETRY.update(challenge=challenge, attempts=attempts,
                                 after=time.monotonic() + min(300, 5 * 2 ** attempts))
        logging.getLogger(__name__).error('Verified allowance accounting unavailable; commitments retained; retry delayed')


def _retain_failure(snapshot, code):
    """Persist only a fixed public reason; never discard an uncertain operation."""
    plan = snapshot.get('plan') or {}
    if plan.get('state') in {'funding_requested', 'funding_review', 'funding_submitting', 'funding_finalizing'}:
        try:
            _report(plan, 'error', error_code=code, expected_state=plan['state'])
        except Exception:  # noqa: BLE001 -- custody may be disconnected; preserve original intent
            logging.getLogger(__name__).error('Guided funding failure could not be recorded in custody')
    return {**snapshot, 'bridge_state': 'waiting', 'bridge_error':
            'funding_prepare_unavailable' if code in ({'PREPARATION_UNAVAILABLE', 'SETUP_POLICY_UNAVAILABLE', 'DEPOSIT_REVIEW_UNAVAILABLE'} | REVIEW_FAILURES.keys()) else 'funding_recovery_pending'}


def progress():
    # Parallel HTTP polls must never prepare two nonces or submit simultaneously.
    if not _LOCK.acquire(blocking=False):
        return {'supported': True, 'bridge_state': 'busy'}
    try:
        snapshot = status()
        if not snapshot.get('supported'):
            return snapshot
        with _process_lock() as acquired:
            if not acquired:
                return {'supported': True, 'bridge_state': 'busy'}
            return _progress_locked()
    finally:
        _LOCK.release()


def _progress_locked():
    # Reload after lock acquisition; another worker may have completed a phase.
    snapshot = status()
    plan = snapshot.get('plan') or {}
    from src.services import batch_payment_service as batch
    failure_code = 'SETUP_POLICY_UNAVAILABLE'
    return_mirrored = None
    if snapshot.get('return_work_pending') is True:
        # An older funding plan must not starve an independently approved return
        # or its unsigned cancellation. Share the existing process fence.
        from src.services.guided_refunds import progress as progress_refund
        try:
            return_mirrored = _mirror(snapshot)
            if return_mirrored:
                progress_refund(snapshot)
        except Exception:
            logging.getLogger(__name__).warning('Original return recovery unavailable; other wallet work retained')
    try:
        if plan.get('state') == 'needs_review' and plan.get('error_code') == 'FUNDING_REVIEW_REQUIRED' and plan.get('deposit_id'):
            # Synchronize the exact protected decision before any new preparation.
            reviewed = batch.deposit_approval_status(plan['deposit_id'])
            if reviewed.get('state') == 'cancelled':
                batch.reconcile_cancelled_deposits(channel_id=(plan.get('summary') or {}).get('channel_id'))
                _report(plan, 'cancelled', deposit_id=plan['deposit_id'])
                return status()
            if reviewed.get('state') == 'expired':
                from src.services.deposit_expiry_recovery import recover
                recover(plan, _report)
                return status()
        mirrored = return_mirrored if return_mirrored is not None else _mirror(snapshot)
        # Idle acknowledgement must not renew accounting every minute. Observe
        # billing only while progressing an approved funding operation; ordinary
        # payments obtain their own signed receipt at admission.
        if (plan.get('state') in _ACTIVE - {'ready'} and snapshot.get('selected_wallet')
                and getattr(app_config, 'X402_PAYER_WALLET', None) == snapshot['selected_wallet']):
            _sync_accounting(snapshot, batch)
        if (plan.get('state') == 'needs_review'
                and plan.get('error_code') == 'SUBMISSION_UNCERTAIN' and plan.get('deposit_id')):
            if (plan.get('summary') or {}).get('funding_mode') in {batch.STANDALONE_FUNDING, 'first_paid_tool'}:
                now = time.monotonic()
                deposit = plan['deposit_id']
                if _FUNDING_OBSERVATION['deposit'] != deposit or now >= _FUNDING_OBSERVATION['after']:
                    _FUNDING_OBSERVATION.update(deposit=deposit, after=now + 60)
                    try:
                        observed = batch.observe_deposit(deposit)
                        if observed.get('state') in {'included', 'confirmed'}:
                            _report(plan, observed['state'], deposit_id=deposit, transaction=observed['transaction'])
                            return status()
                    except Exception:
                        # Read-only recovery cannot justify releasing exposure.
                        # The independently verified expiry job remains available.
                        logging.getLogger(__name__).warning('Original funding observation unavailable; commitments retained')
            from src.services.deposit_expiry_recovery import recover
            recover(plan, _report)
            return status()
        if not mirrored:
            if plan.get('state') in {'funding_requested', 'funding_review', 'funding_submitting', 'funding_finalizing'}:
                return _retain_failure(snapshot, 'SETUP_POLICY_UNAVAILABLE')
            return snapshot
        if plan.get('state') == 'funding_requested':
            funding = (plan.get('summary') or {}).get('funding_micro_usd')
            if type(funding) is not int or funding <= 0:
                return snapshot  # Custody verifies reuse of existing escrow itself.
            exact = f'{funding // 1_000_000}.{funding % 1_000_000:06d}'
            failure_code = 'PREPARATION_UNAVAILABLE'
            funding_mode = (plan.get('summary') or {}).get('funding_mode')
            if funding_mode not in {None, 'first_paid_tool', batch.STANDALONE_FUNDING}:
                return _retain_failure(snapshot, 'PREPARATION_UNAVAILABLE')
            channel_salt = (plan.get('summary') or {}).get('channel_salt', batch.LEGACY_CHANNEL_SALT)
            prepared = batch.recover_prepared_deposit(
                wallet=snapshot['selected_wallet'], network=f"eip155:{snapshot['chain_id']}",
                channel_id=(plan.get('summary') or {}).get('channel_id'),
                amount_micro_usdc=funding, funding_mode=funding_mode) if not plan.get('deposit_id') else None
            if prepared is None:
                prepared = batch.prepare_deposit(top_up=True, amount_usdc=exact, funding_mode=funding_mode,
                                                 channel_salt=channel_salt)
            deposit = prepared.get('depositId')
            if (not isinstance(deposit, str)
                    or (plan.get('deposit_id') and deposit != plan['deposit_id'])):
                return _retain_failure(snapshot, 'PREPARATION_UNAVAILABLE')
            failure_code = 'DEPOSIT_REVIEW_UNAVAILABLE'
            if prepared.get('approval_delivery') == 'pending_delivery':
                code = public_review_code(prepared.get('approval_delivery_error')) or 'DEPOSIT_REVIEW_DELIVERY_REFUSED'
                return _retain_failure(snapshot, code)
            _report(plan, 'prepared', deposit_id=deposit)
        elif plan.get('state') in {'funding_review', 'funding_queued', 'funding_submitting', 'funding_finalizing'}:
            failure_code = 'SUBMISSION_UNCERTAIN'
            review = plan.get('funding_request') or {}
            deposit = plan.get('deposit_id')
            if not deposit:
                return snapshot
            if (plan.get('summary') or {}).get('funding_mode') == 'first_paid_tool':
                # Setup never submits a zero-charge deposit. Only the original
                # paid tool operation may use a separately approved deposit.
                now = time.monotonic()
                if _FUNDING_OBSERVATION['deposit'] == deposit and now < _FUNDING_OBSERVATION['after']:
                    return snapshot
                # A bounded local throttle, not evidence of financial state.
                # Failed observations also wait; existing commitments stay held.
                _FUNDING_OBSERVATION.update(deposit=deposit, after=now + 60)
                result = batch.observe_deposit(deposit)
                phase = result.get('state')
                if phase in {'submitted', 'included', 'confirmed', 'expired'}:
                    details = {'deposit_id': deposit}
                    if result.get('transaction') is not None:
                        details['transaction'] = result['transaction']
                    _report(plan, phase, **details)
                return status()
            if plan['state'] == 'funding_review':
                if review.get('identifier') != deposit or review.get('state') != 'approved':
                    return snapshot
                # Persist the recovery phase before signing/submission, including
                # a crash before the service receives this first submission.
                _report(plan, 'submitted', deposit_id=deposit)
            if (plan.get('summary') or {}).get('funding_mode') == batch.STANDALONE_FUNDING:
                now = time.monotonic()
                if _FUNDING_OBSERVATION['deposit'] == deposit and now < _FUNDING_OBSERVATION['after']:
                    return snapshot
                _FUNDING_OBSERVATION.update(deposit=deposit, after=now + 60)
            result = batch.submit_deposit(deposit)
            phase = result.get('state')
            if phase in {'submitted', 'included', 'confirmed', 'expired'}:
                details = {'deposit_id': deposit}
                if result.get('transaction') is not None:
                    details['transaction'] = result['transaction']
                _report(plan, phase, **details)
        return status()
    except SelectionSyncPending:
        # Selection races/disconnects are not evidence of a funding failure.
        return {**snapshot, 'bridge_state': 'waiting', 'bridge_error': 'wallet_selection_pending'}
    except Exception as error:  # noqa: BLE001 -- uncertain operations retain original custody/deposit identities
        if failure_code == 'DEPOSIT_REVIEW_UNAVAILABLE':
            if isinstance(error, client.CustodyRefused):
                failure_code = public_review_code(error.code) or failure_code
            elif isinstance(error, SigningError):
                failure_code = 'DEPOSIT_REVIEW_CONNECTION_UNAVAILABLE'
        logging.getLogger(__name__).error('Guided wallet funding requires recovery; original operation retained')
        return _retain_failure(snapshot, failure_code)
