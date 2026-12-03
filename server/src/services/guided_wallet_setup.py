"""Resume human-approved onboarding using public custody RPCs only.

This bridge never grants permission, resets usage, or treats a prepared request
as human approval. Custody owns the plan and independently verifies completion.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

from src.config import app_config
from src.custody import client
from src.services import wallet_setup
from src.shared.errors import SigningError

_LOCK = threading.Lock()
_ACTIVE = {'funding_requested', 'funding_review', 'funding_submitting', 'ready'}


def _background_tick():
    try:
        progress()
    except Exception:  # noqa: BLE001 -- preserve original requests; never log private provider errors
        logging.getLogger(__name__).warning('Guided wallet connection unavailable; original setup retained')


def start_background():
    """Memory-only worker: approved setup survives closing its installer terminal."""
    if getattr(app_config, 'MANGROVE_ACCESS_MODE', None) != 'x402' or not client.configured():
        return None
    from apscheduler.executors.pool import ThreadPoolExecutor
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(executors={'default': ThreadPoolExecutor(max_workers=1)})
    scheduler.add_job(_background_tick, 'interval', seconds=3, max_instances=1, coalesce=True)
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
    return {**result, 'supported': True}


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
    active = plan.get('state') in _ACTIVE and readiness.get('payment_policy') == 'configured'
    if active:
        limits = readiness.get('limits') or {}
        total = limits.get('lifetime_micro_usd')
        summary = plan.get('summary') or {}
        if (type(total) is not int or total <= 0 or total != summary.get('total_limit_micro_usd')
                or summary.get('wallet_address', '').lower() != wallet.lower()
                or summary.get('chain_id') != snapshot.get('chain_id')
                or summary.get('service_origin') != snapshot.get('service_origin')):
            return False
        schemes = readiness.get('payment_schemes')
        if not isinstance(schemes, list) or 'batch' not in schemes:
            return False
        updates.update(X402_SPEND_CAP_USD=total / 1_000_000, X402_BATCH_ENABLED=True)
    _save_public(updates)
    return active


def _report(plan, phase, **details):
    return client.call('guided_setup_report', {'plan_id': plan['id'], 'phase': phase, **details})


def _retain_failure(snapshot, code):
    """Persist only a fixed public reason; never discard an uncertain operation."""
    plan = snapshot.get('plan') or {}
    if plan.get('state') in {'funding_requested', 'funding_review', 'funding_submitting'}:
        try:
            _report(plan, 'error', error_code=code)
        except Exception:  # noqa: BLE001 -- custody may be disconnected; preserve original intent
            logging.getLogger(__name__).error('Guided funding failure could not be recorded in custody')
    return {**snapshot, 'bridge_state': 'waiting', 'bridge_error':
            'funding_prepare_unavailable' if code == 'PREPARATION_UNAVAILABLE' else 'funding_recovery_pending'}


def progress():
    # Parallel HTTP polls must never prepare two nonces or submit simultaneously.
    if not _LOCK.acquire(blocking=False):
        return {'supported': True, 'bridge_state': 'busy'}
    try:
        snapshot = status()
        if not snapshot.get('supported'):
            return snapshot
        plan = snapshot.get('plan') or {}
        from src.services import batch_payment_service as batch
        try:
            if not _mirror(snapshot):
                if plan.get('state') in {'funding_requested', 'funding_review', 'funding_submitting'}:
                    return _retain_failure(snapshot, 'PREPARATION_UNAVAILABLE')
                return snapshot
            if plan.get('state') == 'funding_requested':
                funding = (plan.get('summary') or {}).get('funding_micro_usd')
                if type(funding) is not int or funding <= 0:
                    return snapshot  # Custody verifies reuse of existing escrow itself.
                exact = f'{funding // 1_000_000}.{funding % 1_000_000:06d}'
                prepared = batch.prepare_deposit(top_up=True, amount_usdc=exact)
                deposit = prepared.get('depositId')
                if (not isinstance(deposit, str)
                        or (plan.get('deposit_id') and deposit != plan['deposit_id'])):
                    return _retain_failure(snapshot, 'PREPARATION_UNAVAILABLE')
                _report(plan, 'prepared', deposit_id=deposit)
            elif plan.get('state') in {'funding_review', 'funding_submitting'}:
                review = plan.get('funding_request') or {}
                deposit = plan.get('deposit_id')
                if not deposit:
                    return snapshot
                if plan['state'] == 'funding_review':
                    if review.get('identifier') != deposit or review.get('state') != 'approved':
                        return snapshot
                    # Persist the recovery phase before signing/submission, including
                    # a crash before the service receives this first submission.
                    _report(plan, 'submitted', deposit_id=deposit)
                result = batch.submit_deposit(deposit)
                phase = result.get('state')
                if phase in {'submitted', 'confirmed'}:
                    details = {'deposit_id': deposit}
                    if result.get('transaction') is not None:
                        details['transaction'] = result['transaction']
                    _report(plan, phase, **details)
            return {**status(), 'settings_synced': True}
        except Exception:  # noqa: BLE001 -- uncertain operations retain original custody/deposit identities
            logging.getLogger(__name__).error('Guided wallet funding requires recovery; original operation retained')
            return _retain_failure(snapshot, 'SUBMISSION_UNCERTAIN' if plan.get('state') in {'funding_review', 'funding_submitting'} else 'PREPARATION_UNAVAILABLE')
    finally:
        _LOCK.release()
