"""Display refresh scheduling; never a substitute for payment authorization."""
from __future__ import annotations

import time


class BalanceRefresh:
    """Refresh once on selection and each observed deposit completion, not a timer.

    Failed attempts consume their trigger too. The human can retry explicitly.
    Ordinary status/approval tracking continues independently.
    """

    def __init__(self):
        self.scope = None
        self.completion = None

    def observe(self, snapshot):
        scope = tuple(snapshot.get(k) for k in ('selected_wallet', 'chain_id', 'service_origin', 'channel_id'))
        plan = snapshot.get('plan') or {}
        completion = ((plan.get('id'), plan.get('state'))
                      if plan.get('state') in {'funding_finalizing', 'ready'}
                      and (plan.get('summary') or {}).get('funding_micro_usd') else None)
        changed = scope != self.scope or (completion is not None and completion != self.completion)
        self.scope, self.completion = scope, completion
        return bool(scope[0] and changed)


def failed_balance(previous):
    """Keep old readings visibly separate from usable, verified amounts."""
    previous = previous or {}
    last = previous if previous.get('state') == 'verified' else previous.get('last_verified')
    result = dict(state='unavailable', wallet_micro_usd=None,
                  escrow_onchain_micro_usd=None, checked_at=None,
                  attempted_at=int(time.time()))
    if last:
        result['last_verified'] = last
    return result
