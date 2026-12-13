"""Human-reviewed correction of an unused enrollment's escrow authority.

This is deliberately not key rotation for funded channels. Root routing and the
receipt pin remain unchanged; only signed, explicitly approved metadata is stored.
"""
from __future__ import annotations

import json


def metadata(policy):
    from src.config import app_config
    row = policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
    return (json.loads(row[0]).get('service_metadata') if row else None) or app_config.CUSTODY_SERVICE_METADATA


def terms(policy):
    from src.config import app_config
    row = policy.db.execute('SELECT review FROM wallet_enrollment WHERE id=1').fetchone()
    approved = json.loads(row[0]).get('service_metadata') if row else None
    if approved:
        return approved
    return {'pay_to': app_config.X402_PAY_TO, 'receiver_authorizer': app_config.X402_BATCH_RECEIVER_AUTHORIZER,
            'withdraw_delay_seconds': app_config.X402_BATCH_WITHDRAW_DELAY}
