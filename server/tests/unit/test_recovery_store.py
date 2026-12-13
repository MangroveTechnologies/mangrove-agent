"""Real local encryption with disposable storage; no custody keys or payments."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from src.config import app_config
from src.services import batch_payment_service as batch
from src.services import payment_operations
from src.shared.crypto import fernet, recovery_store
from src.shared.db import sqlite
from src.shared.errors import SigningError
from x402.mechanisms.evm.batch_settlement.types import ChannelConfig
from x402.mechanisms.evm.batch_settlement.utils import compute_channel_id


@pytest.fixture
def store(tmp_path, monkeypatch):
    data = tmp_path / 'agent-data'
    data.mkdir(mode=0o700)
    monkeypatch.setattr(app_config, 'DB_PATH', str(data / 'agent.db'))
    monkeypatch.setattr(app_config, 'MASTER_KEY_PATH', str(data / 'master.key'))
    monkeypatch.setattr(fernet, '_read_keychain', lambda: None)
    fernet.reset_master_key_cache()
    sqlite.reset_connection()
    sqlite.init_db()
    yield data
    sqlite.reset_connection()
    fernet.reset_master_key_cache()


def test_first_remote_deposit_uses_real_encryption_and_survives_restart(store, monkeypatch):
    # This is the regression: custody wallet creation does not initialize the
    # client's journal key. Preflight correctly refuses until startup does so.
    with pytest.raises(SigningError, match='encryption key is unavailable'):
        payment_operations.seal({'synthetic': True})
    assert not (store / 'master.key').exists()
    recovery_store.initialize()
    key_before = (store / 'master.key').read_bytes()
    config = dict(payer='0x'+'11'*20, payerAuthorizer='0x'+'11'*20,
                  receiver='0x'+'22'*20, receiverAuthorizer='0x'+'33'*20,
                  token='0x036CbD53842c5426634e7929541eC2318f3dCF7e',
                  withdrawDelay=86400, salt='0x'+'00'*32)
    network = 'eip155:84532'
    channel = compute_channel_id(ChannelConfig.from_dict(config), network).lower()
    monkeypatch.setattr(batch, '_identity', lambda: (config['payer'], network))
    monkeypatch.setattr(batch, 'status', lambda: {'channels': []})
    monkeypatch.setattr(batch, '_deposit_terms', lambda *_, **kwargs: ({'amount': '1', 'extra': {'fundingCharge': '1', 'fundingMode': 'standalone_funding'}}, config, channel))
    monkeypatch.setattr(batch, 'channel_chain_state', lambda *_: {'balance': '0', 'totalClaimed': '0', 'withdrawRequestedAt': 0})
    first = batch.prepare_deposit(top_up=True, amount_usdc='10')
    stored = sqlite.get_connection().execute('SELECT request FROM x402_batch_deposits').fetchone()[0]
    assert json.loads(Fernet(key_before).decrypt(stored))['approval'] == first['approvalRequest']
    sqlite.reset_connection()
    fernet.reset_master_key_cache()
    recovery_store.initialize()
    second = batch.prepare_deposit(top_up=True, amount_usdc='10')
    assert second == first
    assert (store / 'master.key').read_bytes() == key_before
    assert (store / 'master.key').stat().st_mode & 0o777 == 0o600


def test_missing_key_after_initialization_is_not_regenerated_even_if_empty(store):
    recovery_store.initialize()
    (store / 'master.key').unlink()
    # A cache must not hide loss of durable recovery material at startup.
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()


def test_historical_ciphertext_without_key_blocks_initialization(store):
    conn = sqlite.get_connection()
    conn.execute('CREATE TABLE historical_state(secret BLOB)')
    conn.execute('INSERT INTO historical_state VALUES(?)', (b'original-ciphertext',))
    conn.commit()
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()
    assert conn.execute('SELECT secret FROM historical_state').fetchone()[0] == b'original-ciphertext'


@pytest.mark.parametrize('name', ['cex-kraken.enc', 'robinhood-oauth.enc', 'oauth.db', 'unknown-backup'])
def test_adjacent_credential_or_unknown_file_blocks_initialization(store, name):
    (store / name).write_bytes(b'original-data')
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()
    assert (store / name).read_bytes() == b'original-data'


def test_invalid_existing_key_never_replaced(store):
    path = store / 'master.key'
    path.write_bytes(b'invalid')
    path.chmod(0o600)
    with pytest.raises(SigningError):
        recovery_store.initialize()
    assert path.read_bytes() == b'invalid'


def test_existing_key_and_ciphertext_preserved(store):
    ciphertext = fernet.encrypt(b'original synthetic data')
    (store / 'cex-test.enc').write_bytes(ciphertext)
    original = (store / 'master.key').read_bytes()
    recovery_store.initialize()
    assert (store / 'master.key').read_bytes() == original
    assert fernet.decrypt(ciphertext) == b'original synthetic data'


def test_parallel_startups_publish_one_persistent_key(store):
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: recovery_store.initialize(), range(4)))
    original = (store / 'master.key').read_bytes()
    ciphertext = payment_operations.seal({'restart': True})
    assert json.loads(Fernet(original).decrypt(ciphertext)) == {'restart': True}
    assert sqlite.get_connection().execute('SELECT count(*) FROM recovery_key_lifecycle').fetchone()[0] == 1


@pytest.fixture
def setup_files(store):
    # setup.sh creates these before uvicorn startup, in the SAME directory as
    # the database. A bare empty temporary directory misses the installed flow.
    for name, content in {'bare.log': 'Starting uvicorn\n', 'bare.pid': '1234\n',
                          'bare.fingerprint': 'synthetic-source-fingerprint\n'}.items():
        (store / name).write_text(content)
    lock = store / '.setup.lock'
    lock.mkdir()
    (lock / 'pid').write_text('1233\n')
    return store


@pytest.mark.parametrize('upgrade', [False, True])
def test_real_remote_app_startup_initializes_before_workers(store, setup_files, monkeypatch, upgrade):
    # Match setup.sh's checkout-root cwd and relative configured state paths.
    monkeypatch.chdir(store.parent)
    monkeypatch.setattr(app_config, 'DB_PATH', './agent-data/agent.db')
    monkeypatch.setattr(app_config, 'MASTER_KEY_PATH', './agent-data/master.key')
    from src import app
    from src.custody import client, runtime
    from src.services import scheduler_service
    monkeypatch.setattr(runtime, '_active', False)
    monkeypatch.setattr(client, 'configured', lambda: True)
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler_service.reset_scheduler_cache()
    original_start = BackgroundScheduler.start
    monkeypatch.setattr(BackgroundScheduler, 'start', lambda self, **_: original_start(self, paused=True))
    monkeypatch.setattr(app_config, 'X402_RECONCILIATION_RPC_URLS', {'eip155:84532': 'https://sepolia.base.org'})
    # Persist the real default scheduler jobs as an older successful run did.
    # Paused schedulers never execute a trade, payment, or network callback.
    if upgrade:
        scheduler_service.start()
        scheduler_service.reset_scheduler_cache()
        assert sqlite.get_connection().execute('SELECT count(*) FROM apscheduler_jobs').fetchone()[0] == 4
        assert not (store / 'master.key').exists()
    start = scheduler_service.start
    def start_after_key():
        fernet.require_existing_master_key()
        start()
    monkeypatch.setattr(scheduler_service, 'start', start_after_key)
    try:
        with TestClient(app.create_app()):
            assert (store / 'master.key').is_file()
            assert sqlite.get_connection().execute('SELECT count(*) FROM apscheduler_jobs').fetchone()[0] == 4
    finally:
        scheduler_service.reset_scheduler_cache()


@pytest.mark.parametrize('artifact', ['bare.log', 'bare.pid', 'bare.fingerprint', '.setup.lock'])
def test_setup_artifact_symlinks_cannot_hide_existing_state(store, tmp_path, artifact):
    target = tmp_path / 'external-state'
    target.write_bytes(b'preserve')
    (store / artifact).symlink_to(target)
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert target.read_bytes() == b'preserve'
    assert not (store / 'master.key').exists()


def test_setup_lock_with_unknown_contents_blocks_initialization(store, setup_files):
    (store / '.setup.lock' / 'credentials.enc').write_bytes(b'preserve')
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()


def test_setup_artifacts_do_not_bypass_existing_ciphertext(store, setup_files):
    conn = sqlite.get_connection()
    conn.execute('CREATE TABLE preserved(secret BLOB)')
    conn.execute('INSERT INTO preserved VALUES(?)', (b'preserve',))
    conn.commit()
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()


def test_existing_scheduler_state_does_not_require_an_encryption_key(store, setup_files):
    # An upgrade has the scheduler records written by earlier successful runs.
    # These are serialized job definitions, not Fernet-encrypted payment data.
    from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(jobstores={'default': SQLAlchemyJobStore(url='sqlite:///' + str(store / 'agent.db'))})
    scheduler.add_job('builtins:print', 'interval', hours=1, id='synthetic-only', args=['synthetic'])
    scheduler.start(paused=True)  # Persist only; never execute a job.
    scheduler.shutdown()
    conn = sqlite.get_connection()
    before = conn.execute('SELECT id,next_run_time,job_state FROM apscheduler_jobs').fetchall()
    recovery_store.initialize()
    assert (store / 'master.key').is_file()
    assert conn.execute('SELECT id,next_run_time,job_state FROM apscheduler_jobs').fetchall() == before


def test_other_binary_columns_in_scheduler_table_still_block_initialization(store):
    conn = sqlite.get_connection()
    conn.execute('CREATE TABLE apscheduler_jobs(id TEXT, job_state BLOB, other_secret BLOB)')
    conn.execute('INSERT INTO apscheduler_jobs VALUES(?,?,?)', ('synthetic', b'job', b'preserve'))
    conn.commit()
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()


@pytest.mark.parametrize('configured,active', [(False, False), (False, True), (True, True)])
def test_non_remote_startup_does_not_initialize_recovery_storage(store, monkeypatch, configured, active):
    from src import app
    from src.custody import client, runtime
    from src.services import scheduler_service

    monkeypatch.setattr(client, 'configured', lambda: configured)
    monkeypatch.setattr(runtime, '_active', active)
    monkeypatch.setattr(scheduler_service, 'start', lambda: None)
    monkeypatch.setattr(scheduler_service, 'shutdown', lambda: None)

    def forbidden():
        pytest.fail('Only a configured remote custody client may initialize recovery storage')

    monkeypatch.setattr(recovery_store, 'initialize', forbidden)
    with TestClient(app.create_app()):
        assert not (store / 'master.key').exists()


def test_remote_startup_with_lost_key_stops_before_workers(store, monkeypatch):
    from src import app
    from src.custody import client, runtime
    from src.services import scheduler_service

    recovery_store.initialize()
    (store / 'master.key').unlink()
    monkeypatch.setattr(client, 'configured', lambda: True)
    monkeypatch.setattr(runtime, '_active', False)

    def forbidden():
        pytest.fail('Workers must not start when durable recovery storage is unavailable')

    monkeypatch.setattr(scheduler_service, 'start', forbidden)
    with pytest.raises(SigningError, match='Restore the original'):
        with TestClient(app.create_app()):
            pytest.fail('Remote startup must refuse a lost recovery key')
    assert not (store / 'master.key').exists()


def test_recovered_setup_guard_allows_first_key_without_replacing_inode(store):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[3] / 'scripts/setup_lock.py'
    spec = importlib.util.spec_from_file_location('recovery_guard_integration', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.recover(store.parent)
    guard = store / '.setup-recovery.guard'
    before = guard.stat()
    recovery_store.initialize()
    module.recover(store.parent)
    assert (store / 'master.key').is_file()
    assert (guard.stat().st_dev, guard.stat().st_ino) == (before.st_dev, before.st_ino)
    assert guard.read_bytes() == b''


@pytest.mark.parametrize('variant', ['contents', 'permissions', 'directory', 'symlink', 'hardlink', 'owner'])
def test_unsafe_setup_recovery_guard_blocks_key_creation(store, tmp_path, monkeypatch, variant):
    import os
    guard = store / '.setup-recovery.guard'
    if variant == 'directory':
        guard.mkdir()
    elif variant == 'symlink':
        target = tmp_path / 'guard-target'
        target.touch(mode=0o600)
        guard.symlink_to(target)
    else:
        guard.touch(mode=0o600)
        if variant == 'contents':
            guard.write_bytes(b'preserve-existing-state')
        elif variant == 'permissions':
            guard.chmod(0o644)
        elif variant == 'hardlink':
            os.link(guard, tmp_path / 'guard-link')
        elif variant == 'owner':
            uid = os.geteuid()
            monkeypatch.setattr(os, 'geteuid', lambda: uid + 1)
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()
    assert guard.exists()


def test_valid_setup_guard_does_not_bypass_lost_key_marker(store):
    (store / '.setup-recovery.guard').touch(mode=0o600)
    recovery_store.initialize()
    (store / 'master.key').unlink()
    with pytest.raises(SigningError, match='Restore the original'):
        recovery_store.initialize()
    assert not (store / 'master.key').exists()
