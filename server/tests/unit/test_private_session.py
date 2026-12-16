import os
from pathlib import Path

import pytest

from src.custody.private_session import private_dialog_lock


@pytest.fixture
def lock_path(tmp_path, monkeypatch):
    monkeypatch.setattr('src.custody.private_session.tempfile.gettempdir', lambda: str(tmp_path))
    return tmp_path / f'mangrove-private-wallet-{os.geteuid()}.lock'


def test_restart_cannot_open_a_second_private_dialog_and_closure_releases_lock(lock_path):
    with private_dialog_lock():
        with pytest.raises(ValueError, match='already open'), private_dialog_lock():
            pytest.fail('Second private session admitted')
    with private_dialog_lock():
        assert lock_path.read_bytes() == b''


def test_symlink_and_writable_lock_fail_closed(lock_path):
    target = Path(str(lock_path) + '.target')
    target.write_text('untouched')
    lock_path.symlink_to(target)
    with pytest.raises(OSError), private_dialog_lock():
        pytest.fail('Symlink admitted')
    assert target.read_text() == 'untouched'
    lock_path.unlink()
    lock_path.touch(mode=0o600)
    lock_path.chmod(0o666)
    with pytest.raises(ValueError, match='Unsafe'), private_dialog_lock():
        pytest.fail('Writable lock admitted')
