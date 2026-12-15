"""Synthetic wallet boundary checks; no live custody, wallets or private windows."""
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody.desktop_view import project
from src.custody.desktop_wallet import dispatch, perform_private, validate
from tests.unit.test_desktop_view import sample

WALLET = '0x' + '11' * 20
TOKEN = 'a' * 64


@pytest.fixture
def controller():
    value = Mock()
    current = sample()
    current.update(chain_id=84532, selected_wallet=WALLET, wallet_selection={'token': TOKEN, 'state': 'ready'})
    value.guided_status.return_value = current
    value.guided_balance.return_value = current
    value.list_wallets.return_value = [SimpleNamespace(address=WALLET, chain='evm', chain_id=84532, backup_confirmed_at=0)]
    value.spending.list_requests.return_value = []
    value.list_escrow_requests.return_value = []
    return value


def test_public_selection_uses_checked_token_and_one_explicit_refresh(controller):
    result = dispatch(controller, dict(operation='select', address=WALLET, chainId=84532, token=TOKEN))
    controller.guided_select_checked.assert_called_once_with(WALLET, TOKEN)
    controller.guided_balance.assert_called_once_with()
    assert result['snapshot']['selectionToken'] == TOKEN
    controller.create_wallet.assert_not_called()
    controller.backup_secret.assert_not_called()


@pytest.mark.parametrize('change', [dict(chainId=8453), dict(chainId=True), dict(token='stale'),
                                    dict(address='0x'+'22'*20), dict(secret='synthetic-private-marker')])
def test_selection_refuses_changed_or_unbound_terms(controller, change):
    payload = dict(operation='select', address=WALLET, chainId=84532, token=TOKEN)
    payload.update(change)
    with pytest.raises(ValueError):
        dispatch(controller, payload)
    controller.guided_select_checked.assert_not_called()
    controller.guided_balance.assert_not_called()


def test_public_adapter_cannot_create_import_reveal_or_confirm(controller):
    for operation in ('create', 'import', 'backup', 'confirm'):
        payload = dict(operation=operation, chainId=84532)
        if operation in {'backup', 'confirm'}:
            payload['address'] = WALLET
        with pytest.raises(ValueError, match='separate private'):
            dispatch(controller, payload)
    for method in ('create_wallet', 'import_wallet', 'backup_secret', 'confirm_backup'):
        getattr(controller, method).assert_not_called()


def test_private_confirm_rechecks_backup_status_and_is_not_repeated(controller):
    payload = dict(operation='confirm', chainId=84532, address=WALLET)
    perform_private(controller, payload)
    controller.confirm_backup.assert_called_once_with(WALLET)
    controller.list_wallets.return_value[0].backup_confirmed_at = 1
    perform_private(controller, payload)
    controller.confirm_backup.assert_called_once_with(WALLET)


def test_private_import_only_accepts_secret_from_private_input(controller):
    payload = dict(operation='import', chainId=84532)
    with pytest.raises(ValueError):
        perform_private(controller, {**payload, 'secret': 'synthetic-private-marker'})
    with pytest.raises(ValueError):
        perform_private(controller, payload)
    perform_private(controller, payload, secret='synthetic-private-marker')
    controller.import_wallet.assert_called_once_with('synthetic-private-marker', 'Base Sepolia (test funds)')


def test_human_role_is_required_before_wallet_access(controller):
    controller.require_role.side_effect = PermissionError('test refusal')
    with pytest.raises(PermissionError):
        validate(controller, dict(operation='create', chainId=84532))
    controller.guided_status.assert_not_called()
    controller.create_wallet.assert_not_called()


def test_wallet_projection_excludes_unknown_and_other_networks(controller):
    wallets = controller.list_wallets.return_value
    wallets += [SimpleNamespace(address='0x'+'22'*20, chain='evm', chain_id=8453, backup_confirmed_at=1),
                SimpleNamespace(address='0x'+'33'*20, backup_confirmed_at=1)]
    result = project(controller.guided_status(), wallets, [], [])
    assert result['wallets'] == [{'address': WALLET, 'backupConfirmed': False}]


def test_private_launcher_never_serializes_private_return(monkeypatch, capsys, controller):
    from src.custody import desktop_wallet
    path = Path(__file__).resolve().parents[3] / 'scripts/custody-desktop.py'
    spec = importlib.util.spec_from_file_location('private_desktop_launcher_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'initialize', lambda _: controller)
    private = Mock(return_value='synthetic-private-marker')
    monkeypatch.setattr(desktop_wallet, 'open_private', private)
    monkeypatch.setattr(sys, 'argv', [str(path), '--config', '/synthetic/policy', '--action', 'private-wallet'])
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(dict(operation='backup',chainId=84532,address=WALLET)).encode())))
    module.main()
    assert capsys.readouterr().out == ''
    private.assert_called_once()


def test_native_import_returns_only_public_address(controller):
    from src.custody.desktop_wallet import dispatch_private
    controller.import_wallet.return_value = WALLET
    result = dispatch_private(controller, dict(operation='import', chainId=84532, secret='synthetic-marker'))
    assert result == {'state': 'completed', 'address': WALLET}
    controller.import_wallet.assert_called_once_with('synthetic-marker', 'Base Sepolia (test funds)')


@pytest.mark.parametrize('payload', [
    dict(operation='import', chainId=8453, secret='synthetic-marker'),
    dict(operation='import', chainId=84532),
    dict(operation='import', chainId=84532, secret=''),
    dict(operation='create', chainId=84532, secret='synthetic-marker'),
    dict(operation='backup', chainId=84532, address='0x'+'22'*20),
    dict(operation='sign', chainId=84532),
    dict(operation='create', chainId=84532, path='/tmp/unused'),
])
def test_native_private_actions_fail_closed(controller, payload):
    from src.custody.desktop_wallet import dispatch_private
    with pytest.raises(ValueError):
        dispatch_private(controller, payload)
    controller.create_wallet.assert_not_called()
    controller.import_wallet.assert_not_called()
    controller.backup_secret.assert_not_called()


def test_native_backup_is_separate_from_public_projection(controller):
    from src.custody.desktop_wallet import dispatch_private
    controller.backup_secret.return_value = 'synthetic-recovery-marker'
    assert dispatch_private(controller, dict(operation='backup', chainId=84532, address=WALLET)) == {
        'state': 'completed', 'secret': 'synthetic-recovery-marker'}
    controller.require_role.side_effect = PermissionError('synthetic denial')
    with pytest.raises(PermissionError):
        dispatch_private(controller, dict(operation='create', chainId=84532))
    controller.create_wallet.assert_not_called()


def test_native_launcher_uses_headless_adapter_and_redacts_failures(monkeypatch, capsys, controller):
    from contextlib import nullcontext
    from src.custody import desktop_wallet, private_session
    path = Path(__file__).resolve().parents[3] / 'scripts/custody-desktop.py'
    spec = importlib.util.spec_from_file_location('native_desktop_launcher_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'initialize', lambda _: controller)
    monkeypatch.setattr(private_session, 'private_dialog_lock', nullcontext)
    legacy = Mock(side_effect=AssertionError('Legacy window must not open'))
    monkeypatch.setattr(desktop_wallet, 'open_private', legacy)
    monkeypatch.setattr(sys, 'argv', [str(path), '--config', '/synthetic/policy', '--action', 'native-wallet'])
    payload = json.dumps(dict(operation='import', chainId=84532, secret='synthetic-secret-marker')).encode()
    controller.import_wallet.return_value = WALLET
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(payload)))
    module.main()
    assert json.loads(capsys.readouterr().out) == {'state': 'completed', 'address': WALLET}
    controller.import_wallet.side_effect = ValueError('synthetic-secret-marker')
    monkeypatch.setattr(sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(payload)))
    with pytest.raises(SystemExit) as error:
        module.main()
    assert 'synthetic-secret-marker' not in str(error.value)
    assert capsys.readouterr().out == ''
    legacy.assert_not_called()
