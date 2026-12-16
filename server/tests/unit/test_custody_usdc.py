"""Reviewed token bindings stay independent of application state and config."""
import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest
from src.custody import batch, usdc
from src.services import wallet_manager

from tests.unit import test_batch_custody

channel = test_batch_custody.channel

EXPECTED = {
    8453: '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913',
    84532: '0x036cbd53842c5426634e7929541ec2318f3dcf7e',
}


def test_reviewed_bindings_and_legacy_service_interface_are_identical():
    assert usdc.canonical_usdc_addresses() == EXPECTED
    assert wallet_manager.canonical_usdc_addresses() == EXPECTED
    assert wallet_manager._X402_USDC_BY_CHAIN_ID == EXPECTED


@pytest.mark.parametrize('accessor', [usdc.canonical_usdc_addresses, wallet_manager.canonical_usdc_addresses])
def test_returned_mapping_cannot_change_validation_bindings(accessor):
    returned = accessor()
    returned[84532] = '0x' + '77' * 20
    returned[1] = '0x' + '88' * 20
    assert usdc.canonical_usdc_addresses() == EXPECTED
    assert wallet_manager.canonical_usdc_addresses() == EXPECTED


@pytest.mark.parametrize('kind', ['voucher', 'deposit'])
def test_batch_validation_imports_no_application_or_private_state(channel, kind):
    request = getattr(test_batch_custody, kind)(channel)
    expected = batch.validate(**request)
    program = '''import importlib.abc,json,sys
blocked=[]
class RefuseApplicationState(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path=None,target=None):
  if fullname.startswith(('src.config','src.services','src.shared.crypto','src.shared.db')):
   blocked.append(fullname)
   raise AssertionError('Batch validation must not load application or private state')
sys.meta_path.insert(0,RefuseApplicationState())
sys.path.insert(0,sys.argv[1])
from src.custody.batch import validate
result=validate(**json.load(sys.stdin))
assert not blocked,blocked
assert not any(name.startswith(('src.config','src.services','src.shared.crypto','src.shared.db')) for name in sys.modules)
print(json.dumps(result))
'''
    result = subprocess.run([sys.executable, '-I', '-c', program, str(Path(__file__).resolve().parents[2])],
                            input=json.dumps(request), capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == list(expected)


@pytest.mark.parametrize('token', [EXPECTED[8453], '0x' + '77' * 20])
def test_configuration_cannot_authorize_wrong_chain_or_unreviewed_token(channel, monkeypatch, token):
    from src.config import app_config

    monkeypatch.setattr(app_config, 'X402_USDC_CONTRACT', token)
    monkeypatch.setenv('X402_USDC_CONTRACT', token)
    request = copy.deepcopy(test_batch_custody.voucher(channel))
    request['channel_config']['token'] = token
    with pytest.raises(ValueError, match='token mismatch'):
        batch.validate(**request)
    assert usdc.canonical_usdc_addresses() == EXPECTED
