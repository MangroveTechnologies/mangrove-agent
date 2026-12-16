"""CI must exercise the same protected artifact and human-authority boundary."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]


def load_harness():
    spec = importlib.util.spec_from_file_location('custody_ci_harness', ROOT / 'scripts/custody_security_e2e.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_install_uses_built_protected_archive_before_provisioning():
    workflow = yaml.safe_load((ROOT / '.github/workflows/ci.yml').read_text())
    steps = workflow['jobs']['custody-macos-install']['steps']
    build_index, build = next((i, step['run']) for i, step in enumerate(steps)
                             if 'release.build_archive(' in step.get('run', ''))
    provision_index, provision = next((i, step['run']) for i, step in enumerate(steps)
                                     if 'custody_bootstrap.py provision' in step.get('run', ''))
    assert build_index < provision_index
    assert 'sudo' not in build
    assert "['git', 'rev-parse', 'HEAD']" in build
    assert "Path(os.environ['RUNNER_TEMP']) / 'custody-source.tar'" in build
    assert 'git archive' not in provision
    assert 'shasum -a 256 "$RUNNER_TEMP/custody-source.tar"' in provision
    assert 'custody_bootstrap.py provision --protect-python-framework' in provision
    assert '--snapshot-sha256 "$source_digest"' in provision


def test_test_wallet_creation_uses_only_distinct_enrolled_human(monkeypatch):
    harness = load_harness()
    address = '0x' + '12' * 20
    rpc = Mock(return_value={'ok': True, 'result': address})
    monkeypatch.setattr(harness, 'rpc', rpc)
    assert len({harness.CUSTODY, harness.AGENT, harness.OUTSIDER, harness.HUMAN, 0}) == 5
    assert harness.create_test_wallet('Base Sepolia (test funds)') == address
    rpc.assert_called_once_with('create_wallet', {'network_name': 'Base Sepolia (test funds)'},
                                uid=harness.HUMAN, socket_path=harness.HUMAN_SOCKET)
    assert harness.HUMAN_SOCKET != harness.SOCKET


@pytest.mark.parametrize('reply', [
    {'ok': False, 'result': '0x' + '12' * 20},
    {'ok': True, 'result': {'address': '0x' + '12' * 20, 'secret': 'synthetic'}},
    {'ok': True, 'result': 'not-an-address'},
    {'ok': True, 'result': '0x' + '12' * 20, 'secret': 'synthetic'},
])
def test_harness_rejects_failed_or_nonpublic_creation_reply(monkeypatch, reply):
    harness = load_harness()
    monkeypatch.setattr(harness, 'rpc', Mock(return_value=reply))
    with pytest.raises(AssertionError):
        harness.create_test_wallet('Base Sepolia (test funds)')


def test_http_creation_requires_human_authority_before_key_generation(client, monkeypatch):
    from src.custody import runtime
    from src.services import wallet_manager
    monkeypatch.setattr(runtime, '_active', False)
    generate = Mock()
    monkeypatch.setattr(wallet_manager.Account, 'create', generate)
    response = client.post('/api/v1/agent/wallet/create', headers={'X-API-Key': 'test-key-1'}, json={
        'chain': 'evm', 'network': 'testnet', 'chain_id': 84532})
    assert response.status_code == 500
    assert response.json()['code'] == 'SIGNING_ERROR'
    generate.assert_not_called()
