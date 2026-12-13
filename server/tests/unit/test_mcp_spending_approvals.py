"""MCP may propose and inspect spending, never supply human approval."""
import json
from unittest.mock import Mock

import pytest
from mcp.server.fastmcp import FastMCP

from src.mcp import registry, tools
from src.services import spending_approval_service
from src.shared.errors import SigningError

IDENTIFIER = '12345678-1234-1234-1234-123456789012'


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(registry, '_tools', [])
    instance = FastMCP('spending-approval-contract')
    tools._register_x402_spend(instance)
    return instance


async def call(server, name, **arguments):
    return json.loads(await server._tool_manager._tools[name].run(arguments))


@pytest.mark.parametrize('name,args', [
    ('x402_spend_reset', {'confirm': True}),
    ('x402_spending_limit_request', {'approval_id': IDENTIFIER, 'total_limit_usdc': '25'}),
    ('x402_spending_limit_status', {}),
])
async def test_auth_precedes_service_calls(server, monkeypatch, name, args):
    propose, status = Mock(), Mock()
    monkeypatch.setattr(spending_approval_service, 'propose', propose)
    monkeypatch.setattr(spending_approval_service, 'status', status)
    result = await call(server, name, **args)
    assert result['code'] == 'AUTH_INVALID_API_KEY'
    propose.assert_not_called()
    status.assert_not_called()


async def test_proposal_preserves_exact_amount_and_request_identity(server, monkeypatch):
    propose = Mock(return_value={'state': 'pending', 'escrow_funding_authorized': False})
    monkeypatch.setattr(spending_approval_service, 'propose', propose)
    result = await call(server, 'x402_spending_limit_request', approval_id=IDENTIFIER,
                        total_limit_usdc='25.000001', api_key='test-key-1')
    assert result == {'state': 'pending', 'escrow_funding_authorized': False}
    propose.assert_called_once_with(IDENTIFIER, '25.000001')


@pytest.mark.parametrize('identifier,amount', [('invalid', '25'), (IDENTIFIER, '1' * 33)])
async def test_proposal_matches_rest_validation(server, monkeypatch, identifier, amount):
    propose = Mock()
    monkeypatch.setattr(spending_approval_service, 'propose', propose)
    result = await call(server, 'x402_spending_limit_request', approval_id=identifier,
                        total_limit_usdc=amount, api_key='test-key-1')
    assert result['code'] == 'VALIDATION_ERROR'
    propose.assert_not_called()


async def test_status_keeps_pending_sync_distinct_from_active(server, monkeypatch):
    status = Mock(return_value={'approval': {'state': 'approved_pending_sync'}, 'custody': {'total_limit_micro_usd': 25_000_000}})
    monkeypatch.setattr(spending_approval_service, 'status', status)
    result = await call(server, 'x402_spending_limit_status', approval_id=IDENTIFIER, api_key='test-key-1')
    assert result['approval']['state'] == 'approved_pending_sync'
    status.assert_called_once_with(IDENTIFIER)


async def test_custody_failure_is_structured(server, monkeypatch):
    monkeypatch.setattr(spending_approval_service, 'status', Mock(side_effect=SigningError('Custody unavailable')))
    result = await call(server, 'x402_spending_limit_status', api_key='test-key-1')
    assert result['error'] is True
    assert result['message'] == 'Custody unavailable'
