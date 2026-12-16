"""Reviewed payment networks.

The MangroveAI service environment decides the network: a local backend starts
on Base Sepolia and may explicitly select Base Mainnet for testing; the dev and
production services use Base Mainnet only.
"""

NETWORKS = {
    'eip155:8453': ('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913', 'Base Mainnet - real funds'),
    'eip155:84532': ('0x036CbD53842c5426634e7929541eC2318f3dCF7e', 'Base Sepolia - test funds'),
}


def resolve(environment, network=None):
    environment = environment or 'prod'
    if environment not in {'local', 'dev', 'prod'}:
        raise ValueError('Unsupported payment service environment')
    network = network or ('eip155:84532' if environment == 'local' else 'eip155:8453')
    if network not in NETWORKS:
        raise ValueError('Only Base Mainnet and Base Sepolia are supported')
    if environment != 'local' and network != 'eip155:8453':
        raise ValueError('Production and dev wallet payments require Base Mainnet; use an explicit local service for Sepolia')
    token, label = NETWORKS[network]
    return network, token, label
