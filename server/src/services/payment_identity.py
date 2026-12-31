"""Read-only identity of the configured default x402 payer.

Use the payment path's address resolver (without payment authorization), never wallet ordering, labels or balances.
Only authenticated surfaces expose this wallet metadata. No signing, secret
retrieval, balance calls or budget changes are performed here.
"""
from src.config import app_config
from src.shared.errors import ValidationError
from src.shared.x402.config import get_network, get_payer_wallet


def configured_payer_address() -> str | None:
    if not get_payer_wallet().strip():
        return None
    from src.services.x402_payer import resolve_payer_address

    try:
        return resolve_payer_address()
    except ValidationError:
        # Never echo an invalid raw config value (it could contain a secret).
        return None


def get_status(*, wallets=None, refresh_status=None) -> dict:
    if refresh_status is None:
        from src.services.wallet_status_service import get_snapshot
        return get_snapshot(include_budget=False)['payer']
    address = configured_payer_address()
    network = get_network()
    mode = getattr(app_config, "MANGROVE_ACCESS_MODE", None)
    if mode is None:
        from src.shared.clients.mangrove import _api_key
        mode = "api-key" if _api_key(app_config) else "x402"
    if mode not in {"api-key", "oauth", "x402"}:
        mode = "invalid"
    wallet = next((item for item in wallets if address and item.chain == 'evm'
                   and item.address.lower() == address.lower()), None)
    status = ('configured' if wallet is not None else 'wallet_not_found') if address else (
        'invalid_configuration' if get_payer_wallet().strip() else 'not_configured'
    )
    if address and refresh_status in {'unavailable', 'uninitialized'}:
        status = refresh_status
    return {
        "address": address,
        "selection_source": "configuration" if get_payer_wallet().strip() else None,
        "selection_status": status,
        "scope": "default_x402_payer",
        "access_mode": mode,
        "network": network,
        "network_name": {"eip155:8453": "Base Mainnet", "eip155:84532": "Base Sepolia"}.get(network),
        "metadata_status": refresh_status,
        "wallet_stored": wallet is not None,
        "backup_confirmed": bool(wallet.backup_confirmed_at) if wallet is not None else None,
        "balance_checked": False,
    }
