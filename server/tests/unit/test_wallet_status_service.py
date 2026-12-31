"""First status reads use unsigned custody metadata without spending side effects."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.config import app_config
from src.custody import client, runtime
from src.services import spend_service, wallet_status_service
from src.shared.db import sqlite

ADDRESS = '0x' + '1' * 40


@pytest.fixture
def custody(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, 'DB_PATH', str(tmp_path / 'status.db'))
    monkeypatch.setattr(app_config, 'X402_PAYER_WALLET', ADDRESS)
    monkeypatch.setattr(app_config, 'X402_NETWORK', 'eip155:8453')
    monkeypatch.setattr(app_config, 'X402_SPEND_CAP_USD', 25)
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(client, 'configured', lambda: True)
    sqlite.reset_connection()
    sqlite.init_db()
    data = {'wallets': [{'address': ADDRESS, 'chain': 'evm', 'network': 'mainnet',
                        'chain_id': 8453, 'label': 'private wallet label',
                        'created_at': '2026-01-01T00:00:00+00:00',
                        'backup_confirmed_at': '2026-01-01T00:00:00+00:00'}],
            'policy': {'wallet_address': ADDRESS, 'chain_id': 8453,
                       'active_approval_id': 'private-approval', 'revision': 'a' * 64,
                       'remaining_micro_usd': 4_999_999, 'total_limit_micro_usd': 5_000_000,
                       'usage_micro_usd': 1, 'policy_valid': True, 'accounting_version': 2,
                       'budget_scope': 'custody_lifetime'}, 'calls': [], 'fail': False}

    def call(operation, arguments):
        data['calls'].append(operation)
        if data['fail']:
            raise OSError('private transport error')
        if operation == 'list_wallets':
            return data['wallets']
        if operation == 'spending_limit_status':
            assert arguments == {'wallet_address': ADDRESS, 'chain_id': 8453}
            return data['policy']
        pytest.fail(f'Status attempted side-effecting operation {operation}')

    monkeypatch.setattr(client, 'call', call)
    yield data
    sqlite.reset_connection()


def test_first_read_loads_wallet_and_approved_allowance(custody):
    result = wallet_status_service.get_snapshot()
    assert result['wallets_count'] == 1
    assert result['wallets_status'] == 'loaded'
    assert result['payer']['selection_status'] == 'configured'
    assert result['payer']['backup_confirmed'] is True
    budget = result['budget']
    assert budget['cap_source'] == 'authorized'
    assert budget['cap_usd'] == budget['remaining_usd'] == 4.999999
    assert budget['custody_allowance']['total_limit_micro_usd'] == 5_000_000
    assert budget['escrow_balance_status'] == 'not_checked'
    assert custody['calls'] == ['list_wallets', 'spending_limit_status']
    assert spend_service.list_payments() == []


def test_repeated_concurrent_reads_preserve_period_and_reservations(custody):
    before = wallet_status_service.get_snapshot()
    spend_service.reserve(value=5000, wallet_address=ADDRESS)
    ledger = spend_service.list_payments()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: wallet_status_service.get_snapshot(), range(8)))
    for result in results:
        assert result['budget']['period_id'] == before['budget']['period_id']
        assert result['budget']['period_started_at'] == before['budget']['period_started_at']
        assert result['budget']['remaining_usd'] == 4.994999
        assert result['budget']['reserved_usd'] == .005
        assert result['budget']['custody_allowance']['total_limit_micro_usd'] == 5_000_000
    assert spend_service.list_payments() == ledger
    assert set(custody['calls']) == {'list_wallets', 'spending_limit_status'}


def test_outage_preserves_initialized_metadata_and_budget(custody):
    before = wallet_status_service.get_snapshot()
    custody['fail'] = True
    after = wallet_status_service.get_snapshot()
    assert after['wallets_count'] == 1
    assert after['wallets_status'] == after['payer']['selection_status'] == 'unavailable'
    assert after['payer']['wallet_stored'] is True
    assert after['budget']['policy_status'] == 'unavailable'
    assert after['budget']['policy_initialized'] is True
    assert after['budget']['remaining_usd'] == before['budget']['remaining_usd']
    assert 'private transport' not in str(after)


def test_initial_outage_is_not_absence(custody):
    custody['fail'] = True
    result = wallet_status_service.get_snapshot()
    assert result['wallets_count'] is None
    assert result['payer']['selection_status'] == 'unavailable'
    assert result['budget']['policy_initialized'] is False
    assert result['budget']['cap_source'] == 'config'
    assert result['budget']['custody_allowance'] is None


def test_successful_empty_inventory_is_absent(custody):
    custody['wallets'] = []
    result = wallet_status_service.get_snapshot()
    assert result['wallets_count'] == 0
    assert result['wallets_status'] == 'absent'
    assert result['payer']['selection_status'] == 'wallet_not_found'
    assert custody['calls'] == ['list_wallets']


def test_unconfigured_empty_cache_is_uninitialized(custody, monkeypatch):
    monkeypatch.setattr(client, 'configured', lambda: False)
    result = wallet_status_service.get_snapshot()
    assert result['wallets_status'] == 'uninitialized'
    assert result['payer']['selection_status'] == 'uninitialized'
    assert custody['calls'] == []


def test_pending_approval_does_not_replace_active_budget(custody):
    before = wallet_status_service.get_snapshot()
    custody['policy']['pending_approval_id'] = 'pending-private'
    custody['policy']['pending_total_limit_micro_usd'] = 90_000_000
    after = wallet_status_service.get_snapshot()
    assert after['budget'] == before['budget']
    assert 'pending-private' not in str(after['budget'])


def test_policy_failure_preserves_loaded_wallet_and_local_ledger(custody):
    before = wallet_status_service.get_snapshot()
    custody['policy']['policy_valid'] = False
    after = wallet_status_service.get_snapshot()
    assert after['wallets_status'] == 'loaded'
    assert after['budget']['policy_status'] == 'unavailable'
    assert after['budget']['remaining_usd'] == before['budget']['remaining_usd']


def test_reporting_failure_is_sanitized_without_failing_discovery(custody, monkeypatch):
    def failed():
        raise OSError('private ledger location')
    monkeypatch.setattr(spend_service, 'get_status', failed)
    result = wallet_status_service.get_snapshot()
    assert result['wallets_status'] == 'loaded'
    assert result['budget'] == {'exhausted': None, 'error': 'unavailable'}
