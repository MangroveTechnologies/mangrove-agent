"""Verified channel display must never relax complete-accounting guards."""
import json
import time

import pytest

from src.custody.allocation import DOMAIN
from src.custody.policy import canonical
from tests.unit.test_custody_allocation import allocation, channel, prepare, sign, receipt, accept
from tests.unit.test_batch_custody import voucher


def populated(a, ch, key):
    args, record = prepare(a, ch)
    sign(a, args)
    a.confirmed(record['identifier'])
    a.db.commit()
    other = (ch[0], {**ch[1], 'salt': '0x' + '12' * 32})
    a.policy.sign('sign_batch_payment', voucher(other, 1), lambda: 'synthetic-voucher')
    value = receipt(a, ch, key, charged=1)
    value['body']['channels'][0].update(fundingChargedCumulativeAmount='1', toolChargedCumulativeAmount='0')
    value['signature'] = key.sign((DOMAIN + canonical(value['body'])).encode('ascii')).hex()
    accept(a, ch, value)
    a.db.commit()


def test_missing_diagnostic_does_not_hide_verified_escrow_or_release_hold(allocation):
    a, ch, key = allocation
    populated(a, ch, key)
    before = list(a.db.iterdump())
    s = a.snapshot(ch[0].address)
    assert list(a.db.iterdump()) == before
    assert s['state'] == 'accounting_unavailable'
    assert s['actual_spent_micro_usd'] is None
    assert s['escrow_allocation_micro_usd'] is None
    assert s['exposure_hold_micro_usd'] == 1
    assert s['committed_micro_usd'] == 6_000_001
    assert s['unallocated_micro_usd'] == 3_999_999
    assert s['verified_channel_subtotals'] == dict(channel_count=1, missing_channel_count=1,
        escrow_micro_usd=5_999_999, tool_spent_micro_usd=0, funding_charges_micro_usd=1,
        review_channel_count=0, restricted_escrow_micro_usd=0)


@pytest.mark.parametrize('problem', ['stale', 'wrong_wallet', 'missing', 'unavailable', 'excess_charge'])
def test_no_invented_subtotals_for_unverified_channel(allocation, monkeypatch, problem):
    a, ch, key = allocation
    populated(a, ch, key)
    wallet = ch[0].address
    body = json.loads(a.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    if problem == 'stale':
        monkeypatch.setattr(time, 'time', lambda: body['expires_at'] + 1)
    elif problem == 'wrong_wallet':
        wallet = '0x' + '99' * 20
    elif problem == 'missing':
        body['channels'] = []
    elif problem == 'unavailable':
        body['channels'][0]['state'] = 'unavailable'
    else:
        body['channels'][0]['chargedCumulativeAmount'] = '7000000'
    a.db.execute('UPDATE allowance_accounting SET body=?', (canonical(body),))
    s = a.snapshot(wallet)
    assert s['verified_channel_subtotals'] is None
    if problem == 'stale':
        assert s['accounting_state'] == 'stale'


@pytest.mark.parametrize('state', ['review', 'pending', 'withdrawing'])
def test_verified_restricted_balances_remain_visible_without_releasing_holds(allocation, state):
    a, ch, key = allocation
    populated(a, ch, key)
    before = a.snapshot(ch[0].address)
    body = json.loads(a.db.execute('SELECT body FROM allowance_accounting').fetchone()[0])
    body['channels'][0].update(state=state, canAuthorize=False)
    a.db.execute('UPDATE allowance_accounting SET body=?', (canonical(body),))
    history = list(a.db.iterdump())
    result = a.snapshot(ch[0].address)
    assert list(a.db.iterdump()) == history
    assert result['state'] == 'accounting_unavailable'
    assert result['actual_spent_micro_usd'] is None
    assert result['committed_micro_usd'] == before['committed_micro_usd']
    assert result['exposure_hold_micro_usd'] == before['exposure_hold_micro_usd'] == 1
    assert result['unallocated_micro_usd'] == before['unallocated_micro_usd']
    assert result['verified_channel_subtotals']['escrow_micro_usd'] == 5_999_999
    assert result['verified_channel_subtotals']['restricted_escrow_micro_usd'] == 5_999_999
    assert result['verified_channel_subtotals']['review_channel_count'] == int(state == 'review')
