"""Synthetic desktop IPC tests; no OS accounts, real keys, or approval actions."""
import json
import os
import socket
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.custody import human_client, runtime
from src.custody.bootstrap import validate_human_channel
from src.custody.daemon import HumanListener, _handle
from src.custody.transport import receive, send


def settings(path=Path('/protected/run/agent.sock')):
    return {'agent_uid': 501, 'custody_uid': 502, 'human_uid': 503,
            'socket_path': str(path), 'human_socket_path': str(path.with_name('human.sock'))}


@pytest.mark.parametrize('uid', [0, 501, 502, True, None, '503', -1])
def test_human_identity_cannot_be_agent_custody_root_or_invalid(uid):
    with pytest.raises(ValueError):
        validate_human_channel({**settings(), 'human_uid': uid})


@pytest.mark.parametrize('path', ['relative.sock', '/tmp/human.sock', '/protected/run/agent.sock', '/protected/run/../human.sock'])
def test_human_socket_cannot_escape_protected_sibling(path):
    with pytest.raises(ValueError):
        validate_human_channel({**settings(), 'human_socket_path': path})


def test_existing_installation_without_human_enrollment_keeps_channel_disabled():
    assert validate_human_channel({'agent_uid': 501, 'custody_uid': 502}) is None
    with pytest.raises(ValueError):
        human_client.HumanClient({'agent_uid': 501, 'custody_uid': 502})


def test_human_client_rechecks_os_identity_before_every_action(monkeypatch):
    monkeypatch.setattr(os, 'geteuid', lambda: 503)
    client = human_client.HumanClient(settings())
    monkeypatch.setattr(os, 'geteuid', lambda: 501)
    sock = Mock()
    monkeypatch.setattr(socket, 'socket', sock)
    with pytest.raises(ValueError, match='human desktop'):
        client.call('approve', {'identifier': 'not-used'})
    sock.assert_not_called()


def test_desktop_initialize_never_activates_custody_or_reads_wallets(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(human_client.sys, 'flags', SimpleNamespace(isolated=True))
    monkeypatch.setattr(os, 'geteuid', lambda: 503)
    monkeypatch.setattr(human_client, 'check_owned_path', Mock())
    monkeypatch.setattr(human_client, 'check_ancestors', Mock())
    verify = Mock()
    monkeypatch.setattr(human_client, 'verify_immutable_runtime', verify)
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps(settings()))
    controller = human_client.initialize(str(path))
    assert isinstance(controller, human_client.RemoteApprovals)
    assert runtime.active() is False
    verify.assert_called_once()


def test_untrusted_server_peer_receives_no_request(monkeypatch):
    monkeypatch.setattr(os, 'geteuid', lambda: 503)
    client = human_client.HumanClient(settings())
    monkeypatch.setattr(human_client, 'check_ancestors', Mock())
    monkeypatch.setattr(human_client, 'check_owned_path', Mock())
    monkeypatch.setattr(Path, 'lstat', lambda _: SimpleNamespace(st_mode=0o140600, st_uid=502))
    connection = Mock()
    context = Mock()
    context.__enter__ = Mock(return_value=connection)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(socket, 'socket', Mock(return_value=context))
    monkeypatch.setattr(human_client, 'peer_uid', lambda _: 501)
    send_mock = Mock()
    monkeypatch.setattr(human_client, 'send', send_mock)
    with pytest.raises(ValueError, match='identity'):
        client.call('import_wallet', {'secret': 'SYNTHETIC'})
    send_mock.assert_not_called()


@pytest.mark.parametrize('allowed', [True, False])
def test_kernel_peer_admission_precedes_human_dispatch(allowed):
    client, server = socket.socketpair()
    broker = Mock()
    broker.dispatch.return_value = {'synthetic': True}
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    worker = threading.Thread(target=_handle, args=(server, broker, os.getuid() if allowed else os.getuid()+1,
                                                   threading.Lock(), slots))
    with client:
        send(client, {'operation': 'approve', 'arguments': {'identifier': 'synthetic'}})
        worker.start()
        result = receive(client)
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert result['ok'] is allowed
    assert broker.dispatch.call_count == int(allowed)
    assert slots.acquire(blocking=False)


def test_human_broker_has_no_generic_sign_or_arbitrary_file_read(monkeypatch):
    from src.custody import human_channel
    controller = Mock()
    monkeypatch.setattr(human_channel, 'HumanApprovals', Mock(return_value=controller))
    monkeypatch.setattr(human_channel, 'SpendingApprovals', Mock())
    broker = human_channel.HumanBroker(SimpleNamespace(policy=Mock(), settings={}))
    for op in ['sign', 'sign_x402_authorization', '_load_secret', 'read_file', '__getattribute__']:
        with pytest.raises(ValueError, match='not available'):
            broker.dispatch({'operation': op, 'arguments': {}})
    assert not controller.mock_calls


def test_human_listener_uses_separate_socket_and_cleans_it(tmp_path, monkeypatch):
    from src.custody import human_channel
    broker = Mock()
    broker.dispatch.return_value = {'synthetic': 'read-only'}
    monkeypatch.setattr(human_channel, 'HumanBroker', Mock(return_value=broker))
    with tempfile.TemporaryDirectory(prefix='mg-human-', dir='/tmp') as directory:
        config = settings(Path(directory) / 'agent.sock')
        config.update(human_uid=os.getuid(), agent_uid=os.getuid()+1, custody_uid=os.getuid()+2)
        path = Path(config['human_socket_path'])
        with HumanListener(config, Mock(), threading.Lock()):
            assert path.is_socket()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.connect(str(path))
                send(connection, {'operation': 'list_requests', 'arguments': {}})
                assert receive(connection)['result'] == {'synthetic': 'read-only'}
            assert not Path(config['socket_path']).exists()
        assert not path.exists()


def test_remote_facade_never_invokes_local_wallet_controller():
    client = Mock()
    remote = human_client.RemoteApprovals(client)
    remote.import_wallet('synthetic-secret', 'Base Sepolia (test funds)')
    client.call.assert_called_once_with('import_wallet', {'secret': 'synthetic-secret', 'network_name': 'Base Sepolia (test funds)'})


def test_escrow_queue_approval_binds_reviewed_revision_before_mutation(monkeypatch):
    from src.custody import human_channel
    controller = Mock()
    monkeypatch.setattr(human_channel, 'HumanApprovals', Mock(return_value=controller))
    monkeypatch.setattr(human_channel, 'SpendingApprovals', Mock())
    broker = human_channel.HumanBroker(SimpleNamespace(policy=Mock(), settings={}))
    queue = Mock()
    queue.get_escrow.return_value = {'state': 'pending', 'revision': 'old', 'request': {'exact': 'terms'}}
    monkeypatch.setattr(broker, '_escrow', lambda: queue)
    guide = Mock()
    monkeypatch.setattr(broker, '_guide', lambda: guide)
    with pytest.raises(ValueError, match='changed'):
        broker.approve_escrow_request('request-id', 'changed')
    controller.approve_escrow.assert_not_called()
    queue.mark_escrow.assert_not_called()
    guide.check_funding_approval.assert_not_called()
    guide.check_funding_approval.side_effect = ValueError('Insufficient verified balance')
    with pytest.raises(ValueError, match='balance'):
        broker.approve_escrow_request('request-id', 'old')
    controller.approve_escrow.assert_not_called()
    queue.mark_escrow.assert_not_called()
    guide.check_funding_approval.side_effect = None
    broker.approve_escrow_request('request-id', 'old')
    guide.check_funding_approval.assert_called_with('request-id', 'old')
    reviewed = controller.approve_escrow.call_args.args[0]
    assert reviewed.request_json == '{"exact":"terms"}' and reviewed.revision == 'old'
    queue.mark_escrow.assert_called_once_with('request-id', 'old', 'approved')
