"""Synthetic launch boundary checks; never contacts installed wallets or chain."""
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from src.custody.launch_eligibility import require_financial_ready, verify_provisional_credit

WALLET = '0x' + '11' * 20
CHANNEL = '0x' + '22' * 32
TX = '0x' + '33' * 32


def ready():
    return {'selected_wallet': WALLET, 'chain_id': 8453, 'channel_id': CHANNEL,
        'wallet_selection': {'state': 'ready'}, 'limits': {'max_payment_micro_usd': 1000000},
        'balance': {'wallet_micro_usd': 0},
        'financial_summary': {'wallet_address': WALLET, 'chain_id': 8453, 'accounting_state': 'current',
            'accounting_expires_at': int(time.time()) + 60, 'approved_lifetime_micro_usd': 5000000,
            'remaining_permission_micro_usd': 5000000, 'selected_channel_credit_micro_usd': 4999999,
            'blocking_reasons': []}}


@pytest.mark.parametrize('field,value', [('accounting_state','stale'),('accounting_expires_at',0),
    ('approved_lifetime_micro_usd',0),('remaining_permission_micro_usd',0),('remaining_permission_micro_usd',True),
    ('selected_channel_credit_micro_usd',0),('selected_channel_credit_micro_usd',None),
    ('wallet_address','wrong'),('chain_id',84532),('blocking_reasons',['escrow_restricted'])])
def test_no_allowance_no_credit_or_wrong_scope_refuses_launch(field, value):
    snapshot = ready()
    snapshot['financial_summary'][field] = value
    with pytest.raises(ValueError):
        require_financial_ready(snapshot)


def test_zero_cash_with_verified_escrow_and_allowance_is_eligible():
    require_financial_ready(ready())


@pytest.fixture
def provisional(monkeypatch):
    from src.custody import action_requests, accounting_chain
    from src.services import batch_payment_service
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE allowance_accounting (id INTEGER, body TEXT)')
    db.execute('CREATE TABLE escrow_review_requests (identifier TEXT, revision TEXT, state TEXT)')
    db.execute("INSERT INTO escrow_review_requests VALUES ('original','digest','approved')")
    channel = dict(channelId=CHANNEL, fundingState='included', fundingTransaction=TX, fundingObservedAt=int(time.time()))
    db.execute('INSERT INTO allowance_accounting VALUES (1,?)', (json.dumps({'channels':[channel]}),))
    snapshot = ready()
    snapshot['plan'] = dict(state='funding_finalizing', deposit_id='original', transaction=TX)
    request = {'arguments': {'wallet_address': WALLET, 'domain': {'chainId': 8453}}}
    monkeypatch.setattr(action_requests.ActionRequests, 'get_escrow', lambda *_: {'revision':'digest', 'request':request})
    rpc = Mock()
    monkeypatch.setattr(accounting_chain, 'PublicChain', lambda _: rpc)
    verify = Mock()
    monkeypatch.setattr(batch_payment_service, 'verify_included_deposit_transaction', verify)
    yield SimpleNamespace(db=db), snapshot, channel, rpc, verify
    db.close()


def test_provisional_launch_rechecks_original_transaction_without_finalizing(provisional):
    policy, snapshot, _, rpc, verify = provisional
    require_financial_ready(snapshot)
    verify_provisional_credit(policy, snapshot)
    assert verify.call_args.args[0] == TX
    assert verify.call_args.args[2:] == (CHANNEL, 'eip155:8453')
    rpc.close.assert_called_once()
    assert snapshot['plan']['state'] == 'funding_finalizing'


@pytest.mark.parametrize('fault',['stale','future','missing_tx','submitted','unapproved','wrong_chain','rpc_failure'])
def test_provisional_launch_fails_closed(provisional, fault):
    policy, snapshot, channel, rpc, verify = provisional
    if fault == 'stale': channel['fundingObservedAt'] -= 61
    if fault == 'future': channel['fundingObservedAt'] += 60
    if fault == 'missing_tx': snapshot['plan']['transaction'] = None
    if fault == 'submitted': snapshot['plan']['state'] = 'funding_submitting'
    if fault == 'unapproved': policy.db.execute("UPDATE escrow_review_requests SET state='pending'")
    if fault == 'wrong_chain': snapshot['chain_id'] = 84532
    if fault == 'rpc_failure': verify.side_effect = ValueError('synthetic outage')
    policy.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps({'channels':[channel]}),))
    with pytest.raises(ValueError):
        verify_provisional_credit(policy, snapshot)
    if fault != 'rpc_failure': verify.assert_not_called()
    assert snapshot['plan']['deposit_id'] == 'original'


@pytest.mark.parametrize('stale', ['accounting', 'included', 'none'])
def test_launch_refreshes_stale_evidence_without_payment(provisional, monkeypatch, stale):
    from src.custody import accounting_refresh
    from src.custody.launch_eligibility import refresh_for_launch
    policy, snapshot, channel, _, _ = provisional
    if stale == 'accounting':
        snapshot['financial_summary']['accounting_expires_at'] = 0
    if stale == 'included':
        channel['fundingObservedAt'] -= 50
        policy.db.execute('UPDATE allowance_accounting SET body=?', (json.dumps({'channels':[channel]}),))
    refresh = Mock()
    monkeypatch.setattr(accounting_refresh, 'refresh_accounting', refresh)
    refresh_for_launch(policy, snapshot)
    if stale == 'none':
        refresh.assert_not_called()
    else:
        refresh.assert_called_once_with(policy, WALLET, 8453, force=True)


def test_launch_refusal_never_reflects_untrusted_error_text():
    from src.custody.launch_eligibility import LaunchRefused
    error = LaunchRefused('secret-provider-error')
    assert error.code == 'LAUNCH_CHECK_UNAVAILABLE'
    assert 'secret-provider-error' not in str(error)
