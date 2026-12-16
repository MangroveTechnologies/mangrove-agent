"""Local service defaults to Sepolia; dev and production services are mainnet-only."""
import pytest

from src.custody.network_policy import resolve


@pytest.mark.parametrize('environment', [None, '', 'prod', 'dev'])
def test_production_and_dev_default_to_mainnet_and_refuse_testnet(environment):
    assert resolve(environment)[0] == 'eip155:8453'
    with pytest.raises(ValueError, match='Production and dev'):
        resolve(environment, 'eip155:84532')


def test_local_service_defaults_to_sepolia():
    assert resolve('local')[0] == 'eip155:84532'


@pytest.mark.parametrize('network', ['eip155:8453', 'eip155:84532'])
def test_local_network_has_its_canonical_token(network):
    chosen, token, label = resolve('local', network)
    assert chosen == network
    assert ('Mainnet' in label) == (network == 'eip155:8453')
    assert token == ('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913' if network == 'eip155:8453'
                     else '0x036CbD53842c5426634e7929541eC2318f3dCF7e')


@pytest.mark.parametrize('environment,network', [('unknown', 'eip155:8453'), ('local', 'eip155:1'), ('prod', 'base')])
def test_unknown_network_or_environment_is_rejected(environment, network):
    with pytest.raises(ValueError):
        resolve(environment, network)
