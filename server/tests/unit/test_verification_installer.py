"""Regression: updater children must inherit a terminal, not a code heredoc."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def installer(tmp_path):
    path = tmp_path / 'install-verification-helper.py'
    shutil.copyfile(ROOT / 'scripts/install-verification-helper.py', path)
    (tmp_path / 'custody_bootstrap.py').write_text('''
import subprocess, sys

def protected_record(**kwargs):
    return {'revision': 'test'}

def review_code_update(record):
    # This is the guard used by the staged administrator updater. No sudo or
    # real installation is involved in this test.
    subprocess.run([sys.executable, '-I', '-c',
                    'import sys; assert sys.stdin.isatty(); print("child_terminal_verified")'], check=True)
    return record

def clean_revision():
    return 'test'
''')
    return path


@pytest.mark.skipif(sys.platform != 'darwin' or os.geteuid() == 0, reason='macOS human installer')
def test_updater_child_inherits_terminal(installer):
    import pty
    master, slave = pty.openpty()
    try:
        done = subprocess.run([sys.executable, '-I', str(installer)], stdin=slave,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10, text=True)
    finally:
        os.close(master)
        os.close(slave)
    assert done.returncode == 0, done.stdout
    assert 'child_terminal_verified' in done.stdout
    assert 'Verification helper installed.' in done.stdout


def test_nonterminal_invocation_refuses_before_update(installer):
    done = subprocess.run([sys.executable, '-I', str(installer)], input='',
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10, text=True)
    assert done.returncode != 0
    assert 'child_terminal_verified' not in done.stdout


def test_shell_launcher_does_not_redirect_python_stdin():
    script = (ROOT / 'scripts/install-verification-helper.command').read_text()
    assert '"$candidate" -I scripts/install-verification-helper.py' in script
    assert '<<' not in script
