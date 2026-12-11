"""Public financial projections distinguish credit, cash, holds, and unknowns."""
import time

import pytest

from src.custody.allocation import DOMAIN
from src.custody.financial_summary import summarize
from src.custody.policy import canonical
from tests.unit import test_custody_allocation as fixtures
from tests.unit.test_custody_allocation import accept, receipt

allocation = fixtures.allocation
channel = fixtures.channel


def state(a, channel, body):
    identifier = body['channels'][0]['channelId'] if body['channels'] else '0x' + '00' * 32
    return dict(selected_wallet=channel[0].address.lower(), chain_id=84532, service_origin='https://example.com',
                channel_id=identifier, allocation=a.snapshot(),
                balance={'state': 'verified', 'wallet_micro_usd': 9_000_000, 'checked_at': 1},
                limits={'remaining_micro_usd': 10_000_000}, wallet_selection={'state': 'ready'},
                channel_inventory={'channels': [{'channel_id': identifier, 'can_select': True}]})


def signed(a, channel, key, *, channel_state='ready', reserved='200000'):
    r = receipt(a, channel, key, charged=1_000_000)
    r['body']['channels'][0].update(balance='5000000', state=channel_state, reservedAmount=reserved,
                                    canAuthorize=channel_state == 'ready')
    r['signature'] = key.sign((DOMAIN + canonical(r['body'])).encode()).hex()
    accept(a, channel, r)
    return r['body']


def test_available_credit_subtracts_billed_and_pending_not_collected(allocation):
    a, channel, key = allocation
    body = signed(a, channel, key)
    result = summarize(a.policy, state(a, channel, body))
    assert result['wallet_balance_micro_usd'] == 9_000_000
    assert result['available_escrow_micro_usd'] == 3_800_000
    assert result['selected_channel_credit_micro_usd'] == 3_800_000
    assert result['pending_tools_micro_usd'] == 200_000
    assert result['verified_batch_charges_micro_usd'] == 1_000_000
    assert result['authorization_required_per_request'] is True


@pytest.mark.parametrize('reason', ['review', 'withdrawing', 'pending'])
def test_restricted_credit_is_not_presented_as_available(allocation, reason):
    a, channel, key = allocation
    body = signed(a, channel, key, channel_state=reason)
    data = state(a, channel, body)
    data['channel_inventory']['channels'][0]['can_select'] = False
    result = summarize(a.policy, data)
    assert result['available_escrow_micro_usd'] == 0
    assert result['restricted_escrow_micro_usd'] == 3_800_000
    assert 'escrow_restricted' in result['blocking_reasons']


@pytest.mark.parametrize('change', ['expired', 'wallet', 'network', 'origin'])
def test_stale_or_foreign_accounting_is_unknown_not_zero(allocation, change):
    a, channel, key = allocation
    body = signed(a, channel, key)
    data = state(a, channel, body)
    if change == 'expired':
        body['expires_at'] = int(time.time()) - 1
        with a.db:
            a.db.execute('UPDATE allowance_accounting SET body=?', (canonical(body),))
    elif change == 'wallet':
        data['selected_wallet'] = '0x' + '99' * 20
    elif change == 'network':
        data['chain_id'] = 8453
    else:
        data['service_origin'] = 'https://other.example'
    result = summarize(a.policy, data)
    assert result['available_escrow_micro_usd'] is None
    assert result['pending_tools_micro_usd'] is None
    assert 'accounting_not_current' in result['blocking_reasons']


def test_failed_wallet_read_does_not_hide_verified_escrow_or_invent_zero(allocation):
    a, channel, key = allocation
    body = signed(a, channel, key)
    data = state(a, channel, body)
    data['balance'] = {'state': 'unavailable'}
    result = summarize(a.policy, data)
    assert result['wallet_balance_micro_usd'] is None
    assert result['available_escrow_micro_usd'] == 3_800_000


def test_verified_empty_receipt_shows_zero_credit(allocation):
    from tests.unit.test_custody_allocation import empty_receipt
    a, channel, key = allocation
    r = empty_receipt(a, channel, key)
    accept(a, channel, r)
    result = summarize(a.policy, state(a, channel, r['body']))
    assert result['available_escrow_micro_usd'] == 0
    assert result['verified_batch_charges_micro_usd'] == 0
    assert 'escrow_empty_or_reserved' in result['blocking_reasons']
