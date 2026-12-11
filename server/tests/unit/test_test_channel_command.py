"""Human selection command requests metadata only, never payment authority."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.fixture
def command():
    path = Path(__file__).resolve().parents[3] / 'scripts/custody-test-channel.py'
    spec = importlib.util.spec_from_file_location('test_channel_command', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot():
    return {'selected_wallet': '0x' + '12' * 20, 'chain_id': 84532,
            'service_origin': 'http://127.0.0.1:5013', 'channel_salt': '0x' + '00' * 32}


def test_cancel_requests_only_public_status(command):
    client = Mock()
    client.call.return_value = snapshot()
    assert command.select_channel(client, 'ad3886b3-0058-45d5-90d4-32ddce45a929', lambda _: '') is None
    client.call.assert_called_once_with('guided_status', {})


def test_exact_confirmation_binds_displayed_identity_without_signing(command):
    client = Mock()
    before = snapshot()
    after = {**before, 'channel_salt': '0x' + '34' * 32}
    client.call.side_effect = [before, after]
    identifier = 'ad3886b3-0058-45d5-90d4-32ddce45a929'
    assert command.select_channel(client, identifier, lambda _: 'CREATE TEST CHANNEL') == after
    assert client.call.call_count == 2
    client.call.assert_called_with('guided_new_channel', {
        'identifier': identifier, 'expected_wallet': before['selected_wallet'],
        'expected_channel_salt': before['channel_salt'],
        'expected_service_origin': before['service_origin']})


def test_mainnet_refused_before_confirmation(command):
    client = Mock()
    client.call.return_value = {**snapshot(), 'chain_id': 8453}
    confirm = Mock()
    with pytest.raises(ValueError):
        command.select_channel(client, 'ad3886b3-0058-45d5-90d4-32ddce45a929', confirm)
    confirm.assert_not_called()
    client.call.assert_called_once_with('guided_status', {})


def test_status_display_never_dumps_plan_or_signatures(command):
    value = {**snapshot(), 'plan': {'signature': 'private-canary'}, 'secret': 'private-canary'}
    assert 'private-canary' not in str(command.public_selection(value))
