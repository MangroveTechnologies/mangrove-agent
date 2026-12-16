"""Reviewed payment networks; production cannot opt into test funds."""

NETWORKS = {
    'eip155:8453': ('0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913', 'Base Mainnet - real funds'),
    'eip155:84532': ('0x036CbD53842c5426634e7929541eC2318f3dCF7e', 'Base Sepolia - test funds'),
}


def resolve(environment, network=None):
    environment = environment or 'prod'
    if environment not in {'local', 'dev', 'prod'}:
        raise ValueError('Unsupported payment service environment')
    network = network or ('eip155:8453' if environment == 'prod' else 'eip155:84532')
    if network not in NETWORKS:
        raise ValueError('Only Base Mainnet and Base Sepolia are supported')
    if environment == 'prod' and network != 'eip155:8453':
        raise ValueError('Production wallet payments require Base Mainnet; use an explicit local/development service for Sepolia')
    token, label = NETWORKS[network]
    return network, token, label
