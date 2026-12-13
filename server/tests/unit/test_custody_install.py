"""Generated protected configuration must resolve services without network I/O."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def installer():
    script = Path(__file__).resolve().parents[3] / "scripts/install-custody.py"
    spec = importlib.util.spec_from_file_location("custody_installer_config", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_custody_configuration_pins_reviewed_local_service_default(installer, tmp_path):
    from src.shared.clients.mangrove import _payment_destination

    root = Path(__file__).resolve().parents[3]
    catalog = json.loads((root / "server/src/config/mangrove-endpoints.json").read_text())
    example = json.loads((root / "server/src/config/local-example-config.json").read_text())
    application = installer.custody_application(example, catalog, tmp_path)
    assert "X402_MANGROVE_ENVIRONMENT" not in example
    assert application["X402_MANGROVE_ENVIRONMENT"] == catalog["default_environment"]["local"]
    config = SimpleNamespace(ENVIRONMENT="custody", MANGROVE_ENDPOINTS=catalog, **application)
    destination = _payment_destination(config)
    assert destination["environment"] == "prod"
    assert destination["base_url"] == catalog["environments"]["prod"]["base_url"]
    assert application["MANGROVE_API_KEY"] == "" and "CUSTODY_SOCKET" not in application


def test_explicit_reviewed_service_override_is_preserved(installer, tmp_path):
    catalog = {"default_environment": {"local": "prod"}, "environments": {"local": {}, "prod": {}}}
    application = installer.custody_application({"X402_MANGROVE_ENVIRONMENT": "local"}, catalog, tmp_path)
    assert application["X402_MANGROVE_ENVIRONMENT"] == "local"
    with pytest.raises(ValueError, match="reviewed"):
        installer.custody_application({"X402_MANGROVE_ENVIRONMENT": "unreviewed"}, catalog, tmp_path)


def test_backup_command_uses_protected_installation_and_policy_paths(monkeypatch):
    import shlex

    from src.custody import runtime
    from src.services.wallet_manager import _reveal_cmd_for_address

    prefix = (
        "sudo", "-u", "custody-user", "/Library/Protected Custody/.venv/bin/python", "-I",
        "/Library/Protected Custody/scripts/custody-service.py", "admin", "--config",
        "/Library/Protected Custody/configuration/policy.json",
    )
    address = "0x" + "11" * 20
    monkeypatch.setattr(runtime, "_admin_command_prefix", prefix)
    assert shlex.split(_reveal_cmd_for_address(address)) == [*prefix, "backup", address]


@pytest.mark.parametrize('code,stdout,stderr', [
    (0, 'User agent is not allowed to run sudo on host.\n', ''),  # native macOS root inspection
    (1, '', 'User agent is not allowed to run sudo on host.\n'),
])
def test_sudo_policy_requires_explicit_denial_despite_platform_exit_code(installer, monkeypatch, code, stdout, stderr):
    from unittest.mock import Mock
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/usr/bin/sudo')
    inspect = Mock(return_value=SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr))
    monkeypatch.setattr(installer.subprocess, 'run', inspect)
    installer.require_no_sudo_authority('agent')
    assert inspect.call_args.args[0] == ['/usr/bin/sudo', '-l', '-U', 'agent']
    assert inspect.call_args.kwargs['env']['LC_ALL'] == 'C'


@pytest.mark.parametrize('code,output', [
    (0, 'User agent may run the following commands on host:\n    (ALL) ALL'),
    (1, 'sudo: a password is required'),
    (1, ''),
    (1, 'User somebody_else is not allowed to run sudo on host.'),
    (2, 'User agent is not allowed to run sudo on host.'),
    (0, 'User agent is not allowed to run sudo on host.\n    (ALL) ALL'),
])
def test_sudo_grants_errors_and_ambiguous_results_fail_closed(installer, monkeypatch, code, output):
    from unittest.mock import Mock
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/usr/bin/sudo')
    monkeypatch.setattr(installer.subprocess, 'run', Mock(return_value=SimpleNamespace(returncode=code, stdout=output, stderr='')))
    with pytest.raises(ValueError, match='sudo authority or its policy'):
        installer.require_no_sudo_authority('agent')


def test_sudo_inspection_prefers_system_binary_over_caller_path(installer, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.setattr(installer.os.path, 'isfile', lambda path: path == '/usr/bin/sudo')
    monkeypatch.setattr(installer.shutil, 'which', lambda name: '/tmp/caller-controlled-sudo')
    inspect = Mock(return_value=SimpleNamespace(returncode=0,
                   stdout='User agent is not allowed to run sudo on host.\n', stderr=''))
    monkeypatch.setattr(installer.subprocess, 'run', inspect)
    installer.require_no_sudo_authority('agent')
    assert inspect.call_args.args[0][0] == '/usr/bin/sudo'


@pytest.mark.parametrize('human_uid', [0, 501, 502])
def test_human_enrollment_refuses_shared_or_root_identity_before_writes(installer, monkeypatch, human_uid):
    from unittest.mock import Mock

    args = installer.argument_parser('linux').parse_args([
        '--custody-user', 'custody', '--agent-user', 'agent', '--human-user', 'human'])
    accounts = {'custody': SimpleNamespace(pw_uid=501), 'agent': SimpleNamespace(pw_uid=502),
                'human': SimpleNamespace(pw_uid=human_uid)}
    monkeypatch.setattr(installer.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(installer.pwd, 'getpwnam', lambda name: accounts[name])
    create = Mock(side_effect=AssertionError('Invalid roles must never write installation state'))
    monkeypatch.setattr(installer.Path, 'mkdir', create)
    with pytest.raises(ValueError, match='distinct non-root'):
        installer.install(args)
    create.assert_not_called()


def test_linux_service_permits_receipt_delivery_without_relaxing_privilege_guards(installer, tmp_path):
    _name, raw = installer.service_definition(['/protected/python', '-I', '/protected/service.py'],
                                             'custody', 501, tmp_path / 'state', tmp_path / 'run', 'linux')
    service = raw.decode()
    assert 'RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6\n' in service
    assert 'NoNewPrivileges=yes\n' in service
    assert 'CapabilityBoundingSet=\n' in service
    assert 'ProtectSystem=strict\n' in service
    assert 'ProtectHome=yes\n' in service
    assert 'ExecStart=/protected/python -I /protected/service.py\n' in service
