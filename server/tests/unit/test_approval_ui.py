"""Human approval controllers with synthetic state; never open a desktop or keys."""
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody import approval_ui, runtime
from src.custody.policy import canonical, digest
from src.shared.errors import SigningError

ADDRESS = '0x' + '11' * 20


@pytest.fixture
def controller(monkeypatch):
    monkeypatch.setattr(runtime, '_active', True)
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE approvals (digest TEXT PRIMARY KEY, created_at INTEGER NOT NULL)')
    policy = SimpleNamespace(db=db)
    wallets = Mock()
    wallets.list_wallets.return_value = []
    wallets.create_wallet.return_value = SimpleNamespace(address=ADDRESS)
    wallets.import_wallet.return_value = SimpleNamespace(address=ADDRESS)
    wallets.confirm_backup.return_value = SimpleNamespace(address=ADDRESS)
    wallets.reveal_wallet_secret.return_value = SimpleNamespace(secret='synthetic-private-backup')
    wallets.stash_external_secret.return_value = 'internal-only-token'
    result = approval_ui.HumanApprovals(policy, Mock(), wallets)
    yield result
    db.close()


def test_human_controller_refuses_before_accessing_wallet_or_database(monkeypatch):
    monkeypatch.setattr(runtime, '_active', False)
    policy = Mock()
    with pytest.raises(SigningError):
        approval_ui.HumanApprovals(policy, Mock(), Mock())
    policy.db.execute.assert_not_called()


def test_actions_recheck_custody_role(controller, monkeypatch):
    monkeypatch.setattr(runtime, '_active', False)
    with pytest.raises(SigningError):
        controller.create_wallet('Base Sepolia (test funds)')
    controller.wallets.create_wallet.assert_not_called()


def test_wallet_creation_has_its_own_audit_and_never_grants_spending(controller):
    assert controller.create_wallet('Base Sepolia (test funds)') == ADDRESS
    controller.wallets.create_wallet.assert_called_once_with(chain='evm', network='testnet', chain_id=84532)
    rows = controller.policy.db.execute('SELECT action_id,action,outcome,public_details FROM human_action_events').fetchall()
    assert len(rows) == 2 and rows[0][0] == rows[1][0]
    assert [row[2] for row in rows] == ['approved', 'completed']
    assert json.loads(rows[1][3])['address'] == ADDRESS
    assert controller.policy.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0
    assert not controller.spending.mock_calls


def test_import_never_records_secret_or_one_use_token(controller):
    controller.import_wallet('synthetic-input-secret', 'Base Sepolia (test funds)')
    controller.wallets.import_wallet.assert_called_once_with('internal-only-token', chain='evm', network='testnet', chain_id=84532)
    audit = repr(controller.policy.db.execute('SELECT * FROM human_action_events').fetchall())
    assert 'synthetic-input-secret' not in audit and 'internal-only-token' not in audit
    assert 'wallet_import' in audit and ADDRESS in audit
    assert not controller.spending.mock_calls


def test_backup_display_does_not_confirm_or_log_secret(controller):
    assert controller.backup_secret(ADDRESS) == 'synthetic-private-backup'
    controller.wallets.confirm_backup.assert_not_called()
    audit = repr(controller.policy.db.execute('SELECT * FROM human_action_events').fetchall())
    assert 'synthetic-private-backup' not in audit
    assert 'display_approved' in audit
    controller.confirm_backup(ADDRESS)
    controller.wallets.confirm_backup.assert_called_once_with(ADDRESS)
    assert controller.policy.db.execute('SELECT outcome FROM human_action_events ORDER BY rowid').fetchall() == [('display_approved',), ('confirmed',)]


def test_failed_wallet_operation_keeps_approval_audit_without_false_completion(controller):
    controller.wallets.create_wallet.side_effect = ValueError('synthetic failure')
    with pytest.raises(ValueError):
        controller.create_wallet('Base Sepolia (test funds)')
    assert controller.policy.db.execute('SELECT outcome FROM human_action_events').fetchall() == [('approved',)]
    controller.wallets.create_wallet.assert_called_once()


def test_wallet_count_guard_survives_move_to_human_screen(controller):
    controller.wallets.list_wallets.return_value = [object()] * 16
    with pytest.raises(ValueError, match='limit reached'):
        controller.create_wallet('Base Sepolia (test funds)')
    with pytest.raises(ValueError, match='limit reached'):
        controller.import_wallet('synthetic-input', 'Base Sepolia (test funds)')
    controller.wallets.create_wallet.assert_not_called()
    controller.wallets.stash_external_secret.assert_not_called()


def test_escrow_approval_uses_reviewed_snapshot_not_changed_file(controller, monkeypatch, tmp_path):
    from src.custody import batch
    validate = Mock()
    monkeypatch.setattr(batch, 'validate', validate)
    request = {'operation': 'sign_batch_payment', 'arguments': {'primary_type': 'ReceiveWithAuthorization', 'message': {'value': 5_000_000}}}
    path = tmp_path / 'request.json'
    path.write_text(json.dumps(request))
    reviewed = controller.load_escrow(path)
    path.write_text(json.dumps({**request, 'arguments': {**request['arguments'], 'message': {'value': 500_000_000}}}))
    assert controller.approve_escrow(reviewed) == digest(request)
    assert controller.policy.db.execute('SELECT digest FROM approvals').fetchall() == [(digest(request),)]
    assert validate.call_args.kwargs['message']['value'] == 5_000_000
    assert not controller.spending.mock_calls and not controller.wallets.mock_calls


def test_escrow_approval_refuses_tampered_reviewed_snapshot(controller, monkeypatch):
    from src.custody import batch
    validate = Mock()
    monkeypatch.setattr(batch, 'validate', validate)
    review = approval_ui.ReviewedEscrow(canonical({'arguments': {'amount': 1}}), 'different-digest')
    with pytest.raises(ValueError, match='changed'):
        controller.approve_escrow(review)
    assert controller.policy.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0
    validate.assert_not_called()


@pytest.mark.parametrize('body', [
    '{"operation":"sign_batch_payment","operation":"other","arguments":{}}',
    '{"operation":"sign","arguments":{}}',
    '{"operation":"sign_batch_payment","arguments":{"primary_type":"Voucher"}}',
])
def test_escrow_rejects_ambiguous_or_non_deposit_requests(controller, tmp_path, body):
    path = tmp_path / 'request.json'
    path.write_text(body)
    with pytest.raises(ValueError):
        controller.load_escrow(path)
    assert controller.policy.db.execute('SELECT count(*) FROM approvals').fetchone()[0] == 0


def test_escrow_request_read_is_bounded(controller, tmp_path):
    path = tmp_path / 'request.json'
    path.write_bytes(b' ' * (approval_ui.MAX_FRAME + 1))
    with pytest.raises(ValueError, match='size limit'):
        controller.load_escrow(path)


def test_spending_review_distinguishes_total_used_remaining_and_funding():
    record = {'state': 'pending', 'revision': 'reviewed-revision', 'current_total_limit_micro_usd': 10_000_000,
              'current_usage_micro_usd': 7_000_000, 'request': {
                  'approval_id': 'request-id', 'wallet_address': ADDRESS, 'chain_id': 84532,
                  'service_origin': 'https://example.com', 'total_limit_micro_usd': 25_000_000,
                  'max_payment_micro_usd': 100_000, 'usage_micro_usd': 6_000_000,
                  'expires_at': 1_800_000_000, 'previous_revision': 'old-revision'}}
    text = approval_ui.spending_summary(record)
    assert 'Current total allowance: 10 USDC' in text
    assert 'Already authorized: 7 USDC' in text
    assert 'Remaining under proposed allowance: 18 USDC' in text
    assert 'Per-payment limit (unchanged): 0.1 USDC' in text
    assert 'no escrow is funded' in text
    assert 'no budget period is reset' in text
    assert 'reviewed-revision' in text


def test_exact_micro_amounts_do_not_round_up_or_accept_booleans():
    assert approval_ui.amount(1) == '0.000001 USDC'
    assert approval_ui.amount(1_000_001) == '1.000001 USDC'
    with pytest.raises(ValueError):
        approval_ui.amount(True)


def test_wallet_and_spending_audits_coexist_in_protected_policy_database(monkeypatch, tmp_path):
    from src.custody.policy import Policy
    from src.custody.spending_approvals import SpendingApprovals

    monkeypatch.setattr(runtime, '_active', True)
    policy = Policy({}, tmp_path)
    try:
        spending = SpendingApprovals(policy)
        controller = approval_ui.HumanApprovals(policy, spending, Mock())
        assert controller.spending.list_requests() == []
        controller._event('synthetic-action', 'wallet_create', 'approved', {'chain_id': 84532})
        assert policy.db.execute('SELECT action FROM human_action_events').fetchone()[0] == 'wallet_create'
        assert policy.db.execute('SELECT count(*) FROM human_events').fetchone()[0] == 0
    finally:
        policy.db.close()
