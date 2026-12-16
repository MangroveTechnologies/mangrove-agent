"""Network migration uses synthetic files/services, never native custody state."""
import importlib
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@pytest.fixture
def module(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / 'scripts'))
    return importlib.import_module('custody_network')


def signed(chain=8453):
    key = Ed25519PrivateKey.generate()
    pin = key.public_key().public_bytes_raw().hex()
    data = dict(version=1, algorithm='Ed25519', public_key=pin, service_origin='http://127.0.0.1:5013',
                chain_id=chain, pay_to='0x' + '1' * 40, receiver_authorizer='0x' + '2' * 40,
                withdraw_delay_seconds=86400, challenge='a' * 64)
    message = 'Mangrove custody enrollment v1\n' + json.dumps(data, sort_keys=True, separators=(',', ':'))
    data['signature'] = key.sign(message.encode()).hex()
    return data


def test_metadata_requires_chain_origin_pin_and_signature(module):
    data = signed()
    options = dict(pin=data['public_key'], origin=data['service_origin'], network='eip155:8453', challenge=data['challenge'])
    assert module.verify_metadata(data, **options) == data
    for field, value in [('chain_id', 84532), ('service_origin', 'https://wrong.example'),
                         ('public_key', '0' * 64), ('pay_to', '0x' + '3' * 40),
                         ('challenge', 'b' * 64), ('withdraw_delay_seconds', 1)]:
        with pytest.raises(Exception):
            module.verify_metadata({**data, field: value}, **options)


@pytest.fixture
def installation(module, tmp_path, monkeypatch):
    root = tmp_path / 'installed'
    state = root / 'state'
    state.mkdir(parents=True)
    (state / 'daemon.lock').touch()
    (state / 'wallets.db').write_bytes(b'original encrypted wallet marker')
    (state / 'policy.db').write_bytes(b'original allowance and signature history')
    policy = dict(custody_uid=os.getuid(), agent_uid=502, human_uid=501,
                  state_dir=str(state), socket_path=str(root / 'run/agent.sock'),
                  human_socket_path=str(root / 'run/human.sock'),
                  policy={'x402': {}, 'approval_receipt_public_key': 'a' * 64})
    metadata = signed(84532)
    application = dict(X402_NETWORK='eip155:84532', X402_USDC_CONTRACT=module.NETWORKS['sepolia'][1],
                       X402_MANGROVE_BASE_URL='http://127.0.0.1:5013/api/v1', X402_MANGROVE_ENVIRONMENT='local',
                       X402_PAY_TO=metadata['pay_to'], X402_BATCH_RECEIVER_AUTHORIZER=metadata['receiver_authorizer'],
                       X402_BATCH_WITHDRAW_DELAY=86400, CUSTODY_SERVICE_METADATA=metadata,
                       DB_PATH=str(state / 'wallets.db'), MASTER_KEY_PATH=str(state / 'master.key'))
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    write(root / 'configuration/policy.json', policy)
    write(root / 'configuration/config/custody-config.json', application)
    write(root / 'setup.json', dict(version=1, revision='1' * 40, agent_user='mangrove-agent', human_uid=501,
                                  routing={k: application[k] for k in module.ROUTING}))
    def owned(path, *_args, **_kwargs):
        assert path.exists() and not path.is_symlink()
    migration = module.NetworkMigration(root, owned, Mock(side_effect=AssertionError('No real OS commands')))
    def inspect():
        migration.record = migration.read(migration.record_path)
        migration.settings = migration.read(migration.policy_path)
    migration._inspect = inspect
    migration.stop = Mock()
    migration.start = Mock()
    migration.probe = Mock()
    migration.idle = Mock()
    migration.quiesce = lambda: os.open(state / 'daemon.lock', os.O_RDWR)
    monkeypatch.setattr(module.os, 'chown', lambda *_: None)
    migration.test_metadata = metadata
    return migration


def switch(migration, name, **kwargs):
    data = signed(8453) if name == 'mainnet' else migration.test_metadata
    migration.apply_network(name, confirm=Mock(), fetch=lambda *_: data, **kwargs)


def test_roundtrip_preserves_both_ledgers_and_scopes_client_workspaces(installation):
    m = installation
    original = (m.root / 'state/policy.db').read_bytes()
    switch(m, 'mainnet')
    main_state = m.root / 'state-mainnet'
    assert not (main_state / 'wallets.db').exists()  # No key copying or wallet relabelling.
    (main_state / 'policy.db').write_bytes(b'mainnet approvals remain')
    main_record = m.read(m.record_path)
    assert main_record['workspace_name'] == 'MangroveAgent-mainnet'
    assert m.read(m.application_path)['X402_NETWORK'] == 'eip155:8453'
    main_metadata = m.read(m.application_path)['CUSTODY_SERVICE_METADATA']
    switch(m, 'sepolia')
    assert m.read(m.record_path)['workspace_name'] == 'MangroveAgent'
    assert (m.root / 'state/policy.db').read_bytes() == original
    m.apply_network('mainnet', confirm=Mock(), fetch=lambda *_: main_metadata)
    assert (main_state / 'policy.db').read_bytes() == b'mainnet approvals remain'
    assert not m.pending.exists()


def test_unresolved_mainnet_work_still_blocks_leaving_mainnet(installation):
    m = installation
    switch(m, 'mainnet')
    m.start.reset_mock()
    before = m.application_path.read_bytes()
    m.idle.side_effect = ValueError('outstanding escrow')
    with pytest.raises(ValueError, match='outstanding escrow'):
        switch(m, 'sepolia')
    assert m.application_path.read_bytes() == before
    assert not m.pending.exists()
    assert (m.root / 'state-mainnet').exists()
    m.start.assert_called_once()


def test_unreconciled_sepolia_is_preserved_without_blocking_isolated_mainnet(installation):
    from src.custody.policy import Policy
    from src.custody.network_transition import require_idle
    m = installation
    state = m.root / 'state'
    (state / 'policy.db').unlink()  # Replace only this test fixture's marker.
    policy = Policy({}, state)
    policy.db.execute('INSERT INTO spending_requests VALUES(?,?,?,?,?,?,?)',
                      ('pending-original', '{}', 'revision', 'base', 'approved_pending_sync', None, None))
    policy.db.execute('CREATE TABLE custody_audit_outbox (state TEXT)')
    policy.db.execute("INSERT INTO custody_audit_outbox VALUES('pending')")
    policy.db.execute('CREATE TABLE guided_wallet_setup (id INTEGER, value TEXT)')
    policy.db.execute('INSERT INTO guided_wallet_setup VALUES(1,?)',
                      (json.dumps({'plan': {'state': 'funding_submitting', 'deposit_id': 'original'}}),))
    policy.db.execute("INSERT INTO usage VALUES('x402_deposits','11000000')")
    policy.db.commit()
    with pytest.raises(ValueError):
        require_idle(policy)
    policy.db.close()
    before = {path.name: path.read_bytes() for path in state.iterdir()}
    m.idle.side_effect = AssertionError('Sepolia must not require settlement or a balance reset')
    switch(m, 'mainnet')
    assert {path.name: path.read_bytes() for path in state.iterdir()} == before
    assert not (m.root / 'state-mainnet/wallets.db').exists()
    assert not (m.root / 'state-mainnet/policy.db').exists()
    profiles = m.read(m.profiles_path)
    old = profiles['profiles']['eip155:84532']
    assert old['status'] == 'paused' and old['reconciliation_required_on_resume'] is True
    assert profiles['active_network'] == 'eip155:8453'
    assert profiles['history'][-1]['source_disposition'] == 'paused_testnet'
    m.idle.side_effect = None
    switch(m, 'sepolia')
    assert {path.name: path.read_bytes() for path in state.iterdir()} == before


def test_testnet_pause_still_requires_exclusive_daemon_lock(installation):
    m = installation
    before = m.application_path.read_bytes()
    m.quiesce = Mock(side_effect=ValueError('in-flight operation still holds the lock'))
    with pytest.raises(ValueError, match='in-flight'):
        switch(m, 'mainnet')
    assert m.application_path.read_bytes() == before
    assert not m.pending.exists()
    assert not (m.root / 'state-mainnet').exists()
    m.start.assert_called_once()


@pytest.mark.parametrize('corruption', ['shared_state', 'nested_state', 'wallet_path', 'key_path', 'wrong_chain'])
def test_saved_profile_cannot_alias_or_relabel_sepolia_state(installation, corruption):
    m = installation
    switch(m, 'mainnet')
    main_metadata = m.read(m.application_path)['CUSTODY_SERVICE_METADATA']
    switch(m, 'sepolia')
    profiles = m.read(m.profiles_path)
    target = profiles['profiles']['eip155:8453']
    old_state = m.root / 'state'
    if corruption in {'shared_state', 'nested_state'}:
        state = old_state if corruption == 'shared_state' else old_state / 'nested'
        state.mkdir(exist_ok=True)
        target['settings']['state_dir'] = str(state)
        target['application'].update(DB_PATH=str(state/'wallets.db'), MASTER_KEY_PATH=str(state/'master.key'))
    elif corruption == 'wallet_path':
        target['application']['DB_PATH'] = str(old_state/'wallets.db')
    elif corruption == 'key_path':
        target['application']['MASTER_KEY_PATH'] = str(old_state/'master.key')
    else:
        target['application']['X402_NETWORK'] = 'eip155:84532'
    m.profiles_path.write_text(json.dumps(profiles))
    m.stop.reset_mock()
    before = m.application_path.read_bytes()
    with pytest.raises(ValueError):
        m.apply_network('mainnet', confirm=Mock(), fetch=lambda *_: main_metadata)
    m.stop.assert_not_called()
    assert m.application_path.read_bytes() == before


def test_cancellation_precedes_service_stop_and_same_network_checks_backend(installation):
    m = installation
    cancel = Mock(side_effect=ValueError('cancelled'))
    with pytest.raises(ValueError, match='cancelled'):
        m.apply_network('mainnet', confirm=cancel, fetch=lambda *_: signed())
    m.stop.assert_not_called()
    assert not m.pending.exists()
    with pytest.raises(ValueError, match='terms changed'):
        m.apply_network('sepolia', confirm=Mock(), fetch=lambda *_: signed())
    m.stop.assert_not_called()


def test_production_profile_cannot_switch_to_sepolia_even_if_client_requests_it(installation):
    m = installation
    application = m.read(m.application_path)
    application['X402_MANGROVE_ENVIRONMENT'] = 'prod'
    m.application_path.write_text(json.dumps(application))
    fetch = Mock()
    with pytest.raises(ValueError, match='Production'):
        m.apply_network('sepolia', confirm=Mock(), fetch=fetch)
    fetch.assert_not_called()
    m.stop.assert_not_called()


def test_failed_readiness_retains_approved_journal_and_resumes_without_new_state(installation):
    m = installation
    m.probe.side_effect = ValueError('not ready')
    with pytest.raises(ValueError, match='not ready'):
        switch(m, 'mainnet')
    (m.root / 'state-mainnet/policy.db').write_bytes(b'new durable state')
    m.probe.side_effect = None
    switch(m, 'mainnet')
    assert (m.root / 'state-mainnet/policy.db').read_bytes() == b'new durable state'
    assert not m.pending.exists()


@pytest.mark.parametrize('failure_file', ['network-profiles.json', 'custody-config.json', 'policy.json', 'setup.json', '.network-publication.json'])
def test_interrupted_publication_resumes_without_resetting_state(module, installation, monkeypatch, failure_file):
    m = installation
    real = module.atomic_json
    failed = False
    def interrupted(path, value, **kwargs):
        nonlocal failed
        if path.name == failure_file and not failed:
            failed = True
            raise OSError('simulated power loss')
        return real(path, value, **kwargs)
    monkeypatch.setattr(module, 'atomic_json', interrupted)
    with pytest.raises(OSError):
        switch(m, 'mainnet')
    assert m.pending.exists()
    with pytest.raises(ValueError, match='originally approved'):
        switch(m, 'sepolia')
    switch(m, 'mainnet')
    assert not m.pending.exists()
    assert m.read(m.application_path)['X402_NETWORK'] == 'eip155:8453'
    assert (m.root / 'state/policy.db').read_bytes() == b'original allowance and signature history'


def test_unregistered_state_and_changed_saved_authority_are_refused(installation):
    m = installation
    (m.root / 'state-mainnet').mkdir()
    with pytest.raises(ValueError, match='Unregistered'):
        switch(m, 'mainnet')
    (m.root / 'state-mainnet').rmdir()
    switch(m, 'mainnet')
    changed = {**m.test_metadata, 'pay_to': '0x' + '3' * 40}
    with pytest.raises(ValueError, match='terms changed'):
        m.apply_network('sepolia', confirm=Mock(), fetch=lambda *_: changed)


def test_daemon_cannot_start_with_partially_published_profile(installation, monkeypatch):
    import hashlib
    from src.custody import bootstrap
    m = installation
    monkeypatch.setattr(bootstrap, 'check_owned_path', m.owned)
    settings, application = m.read(m.policy_path), m.read(m.application_path)
    transaction = dict(version=1, phase='prepared', settings=settings, application=application)
    m.pending.write_text(json.dumps(transaction))
    m.publication.write_text('{}')
    with pytest.raises(ValueError, match='interrupted'):
        bootstrap.validate_network_publication(m.policy_path, settings, application)
    fingerprint = lambda value: hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    m.publication.write_text(json.dumps(dict(version=1, application_digest=fingerprint(application),
                                           settings_digest=fingerprint(settings))))
    # A daemon must not need read access to the root-private recovery journal.
    real_read = Path.read_text
    def read(path, *args, **kwargs):
        if path == m.pending:
            raise PermissionError('root-only journal')
        return real_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_text', read)
    with pytest.raises(ValueError, match='interrupted'):
        bootstrap.validate_network_publication(m.policy_path, settings, {**application, 'X402_NETWORK': 'eip155:8453'})
    bootstrap.validate_network_publication(m.policy_path, settings, application)
