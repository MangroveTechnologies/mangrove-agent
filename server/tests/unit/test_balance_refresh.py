"""Refresh behavior and stale-display safety use synthetic state only."""
from src.custody.balance_refresh import BalanceRefresh, failed_balance


def snapshot(**changes):
    return dict(selected_wallet='wallet-a', chain_id=84532, service_origin='service', channel_id='channel-a', **changes)


def test_idle_status_does_not_repeat_balance_reads_and_switches_do():
    gate = BalanceRefresh()
    state = snapshot()
    assert gate.observe(state)
    for _ in range(1000):
        assert not gate.observe(state)
    state['selected_wallet'] = 'wallet-b'
    assert gate.observe(state)
    state['channel_id'] = 'channel-b'
    assert gate.observe(state)
    state['chain_id'] = 8453
    assert gate.observe(state)
    state['service_origin'] = 'other-service'
    assert gate.observe(state)
    assert not gate.observe(state)


def test_deposit_progress_refreshes_only_at_confirmation_and_completion():
    gate = BalanceRefresh()
    state = snapshot(plan={'id': 'deposit', 'summary': {'funding_micro_usd': 5000000}})
    assert gate.observe(state)
    for phase in ['draft', 'funding_review', 'funding_submitting', 'funding_finalizing', 'ready']:
        state['plan']['state'] = phase
        assert gate.observe(state) is (phase in {'funding_finalizing', 'ready'})
        assert not gate.observe(state)


def test_refresh_failure_keeps_display_history_not_spendable_balance():
    old = dict(state='verified', wallet_micro_usd=9000000, escrow_onchain_micro_usd=0, checked_at=123)
    failure = failed_balance(old)
    assert failure['wallet_micro_usd'] is None
    assert failure['checked_at'] is None
    assert failure['last_verified'] == old
    assert failed_balance(failure)['last_verified'] == old
