"""Agent wallet creation cannot generate keys or dispatch custody mutation."""
import json
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from src.custody import client, runtime
from src.mcp import registry, tools
from src.services import wallet_manager


@pytest.mark.parametrize('api_key', ['', 'test-key-1'])
async def test_agent_wallet_creation_never_generates_keys(monkeypatch, api_key):
    monkeypatch.setattr(registry, '_tools', [])
    monkeypatch.setattr(runtime, 'active', lambda: False)
    generate, dispatch, connect = Mock(), Mock(), Mock()
    monkeypatch.setattr(wallet_manager.Account, 'create', generate)
    monkeypatch.setattr(client, 'call', dispatch)
    monkeypatch.setattr(wallet_manager, 'get_connection', connect)
    server = FastMCP('wallet-creation-approval')
    tools._register_wallet(server)
    result = json.loads(await server._tool_manager._tools['create_wallet'].run({'api_key': api_key}))
    assert result['error'] is True
    if not api_key:
        assert result['code'] == 'AUTH_INVALID_API_KEY'
    else:
        assert result['code'] == 'SIGNING_ERROR'
    generate.assert_not_called()
    dispatch.assert_not_called()
    connect.assert_not_called()
