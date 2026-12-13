"""Reviewed chain/token bindings, independent of application configuration."""
USDC_BY_CHAIN_ID = {
    8453: '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913',
    84532: '0x036cbd53842c5426634e7929541ec2318f3dcf7e',
}


def canonical_usdc_addresses():
    """Return a copy so callers cannot modify the reviewed bindings."""
    return USDC_BY_CHAIN_ID.copy()
