"""Read-only projection never returns secrets or calls mutation methods."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody.desktop_view import amount, project, snapshot

WALLET = '0x' + '11' * 20


def sample():
    return dict(selected_wallet=WALLET, chain_id=84532,
                balance=dict(state='verified', wallet_micro_usd=900719925474099312345, checked_at=123),
                financial_summary=dict(accounting_state='current', selected_channel_credit_micro_usd=4500000,
                                       accounting_expires_at=9999999999, blocking_reasons=[]),
                limits=dict(total_micro_usd=10000000, max_payment_micro_usd=100000),
                allocation={}, wallet_selection={'state': 'ready'})


def test_only_explicit_public_fields_cross_bridge():
    s = sample()
    s.update(private_key='secret-marker', signatures=['secret-marker'], plan={'state': 'draft', 'signature': 'secret-marker'})
    s['balance']['secret'] = 'secret-marker'
    wallets = [SimpleNamespace(address=WALLET, backup_confirmed_at=1, chain='evm', chain_id=84532, encrypted_secret='secret-marker')]
    req = dict(state='active', signature='secret-marker', request={'wallet_address': WALLET, 'total_limit_micro_usd': 10000000})
    result = project(s, wallets, [req], [])
    assert 'secret-marker' not in json.dumps(result)
    assert result['wallets'] == [{'address': WALLET, 'backupConfirmed': True}]
    assert result['balance']['wallet'] == '900719925474099312345'
    assert result['history'] == [{'kind': 'spending_limit', 'amount': '10000000', 'state': 'active'}]


@pytest.mark.parametrize('value', [True, -1, '12000000', 1.1, None])
def test_amounts_are_not_coerced_or_guessed(value):
    assert amount(value) is None


def test_failed_or_expired_reads_do_not_become_current_money():
    s = sample()
    s['balance'].update(state='unavailable', last_verified={'state': 'verified', 'wallet_micro_usd': 12, 'checked_at': 5})
    s['financial_summary']['accounting_state'] = 'stale'
    result = project(s, [], [], [])
    assert result['balance']['wallet'] is None
    assert result['balance']['lastKnown'] == '12'
    assert result['accounting']['available'] is None


def test_snapshot_and_refresh_have_fixed_read_paths():
    controller = Mock()
    controller.guided_status.return_value = sample()
    controller.guided_balance.return_value = sample()
    controller.list_wallets.return_value = []
    controller.spending.list_requests.return_value = []
    controller.list_escrow_requests.return_value = []
    snapshot(controller)
    controller.guided_balance.assert_not_called()
    snapshot(controller, refresh=True)
    controller.guided_balance.assert_called_once_with()
    assert {c[0] for c in controller.mock_calls} == {'guided_status', 'guided_balance', 'list_wallets', 'spending.list_requests', 'list_escrow_requests'}


def test_old_revision_requires_upgrade_instead_of_inventing_summary():
    controller = Mock()
    controller.guided_status.return_value = {'balance': {'wallet_micro_usd': 100}}
    with pytest.raises(ValueError, match='does not support'):
        snapshot(controller)
    controller.list_wallets.assert_not_called()


def test_history_excludes_other_wallet_and_arbitrary_status_text():
    records = [{'state': 'secret-marker', 'request': {'wallet_address': WALLET, 'total_limit_micro_usd': 3}},
               {'state': 'active', 'request': {'wallet_address': '0x' + '22'*20, 'total_limit_micro_usd': 5}}]
    assert project(sample(), [], records, [])['history'] == [{'kind': 'spending_limit', 'amount': '3', 'state': 'unavailable'}]


def test_shared_frontend_contract_fixture_matches_python():
    from pathlib import Path
    expected = json.loads((Path(__file__).resolve().parents[3] / 'desktop/fixtures/custody-view-v1.json').read_text())
    assert project(sample(), [SimpleNamespace(address=WALLET, backup_confirmed_at=1, chain='evm', chain_id=84532)], [], []) == expected


def test_unselected_wallet_never_includes_unbound_history():
    s = sample()
    s['selected_wallet'] = None
    assert project(s, [], [{'state': 'active', 'request': {'total_limit_micro_usd': 2}}], [])['history'] == []


def test_first_run_without_wallet_does_not_attempt_balance_rpc():
    controller = Mock()
    value = sample()
    value['selected_wallet'] = None
    controller.guided_status.return_value = value
    controller.list_wallets.return_value = []
    controller.spending.list_requests.return_value = []
    controller.list_escrow_requests.return_value = []
    assert snapshot(controller, refresh=True)['selectedWallet'] is None
    controller.guided_balance.assert_not_called()
