"""Startup diagnostics reveal fixed codes only and never grant readiness."""
import json
import os
from unittest.mock import Mock

import pytest

from src.custody import startup_status


def test_startup_record_never_serializes_exception_text(tmp_path, monkeypatch):
    target = tmp_path / 'startup-status.json'
    monkeypatch.setattr(startup_status, '_path', target)
    monkeypatch.setattr(startup_status, '_stage', 'runtime_permissions')
    startup_status.failed(PermissionError('synthetic-private-value-must-not-appear'))
    raw = target.read_text()
    value = json.loads(raw)
    assert 'synthetic-private' not in raw
    assert value['error'] == 'PermissionError'
    assert value['stage'] == 'runtime_permissions'
    assert set(value) == {'version', 'pid', 'at_ns', 'stage', 'error'}
    assert target.stat().st_mode & 0o777 == 0o644


def test_unknown_exception_class_and_stage_cannot_escape(tmp_path, monkeypatch):
    target = tmp_path / 'startup-status.json'
    monkeypatch.setattr(startup_status, '_path', target)
    exception = type('SyntheticPrivateExceptionName', (Exception,), {})
    startup_status.mark('database', exception('synthetic-private-detail'))
    assert json.loads(target.read_text())['error'] == 'other'
    before = target.read_bytes()
    startup_status.mark('synthetic-private-stage')
    assert target.read_bytes() == before


def test_diagnostic_write_failure_does_not_stop_custody(tmp_path, monkeypatch):
    monkeypatch.setattr(startup_status, '_path', tmp_path / 'missing' / 'status.json')
    startup_status.mark('database')


def test_begin_does_not_write_when_custody_identity_differs(tmp_path, monkeypatch):
    from src.custody import transport
    path = tmp_path / 'policy.json'
    path.write_text(json.dumps({'custody_uid': os.geteuid()+1, 'socket_path': str(tmp_path/'agent.sock')}))
    monkeypatch.setattr(transport, 'check_owned_path', Mock())
    monkeypatch.setattr(transport, 'check_ancestors', Mock())
    monkeypatch.setattr(startup_status, '_path', None)
    startup_status.begin(path)
    assert startup_status._path is None
    assert not (tmp_path/'startup-status.json').exists()
