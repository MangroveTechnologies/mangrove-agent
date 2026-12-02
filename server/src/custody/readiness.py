"""Public, unsigned custody preflight. Never an authorization to sign.

Called under the daemon dispatch lock so policy and usage are a coherent view.
Only allowlisted public fields leave custody; no signatures or approvals do.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from src.custody.policy import digest, integer


def inspect(policy, *, wallet_address=None, chain_id=None, origin=None, batch=False):
    import httpx

    from src.config import app_config
    from src.services import wallet_manager
    from src.shared.clients.mangrove import _payment_destination

    if type(batch) is not bool:
        raise ValueError("Invalid payment mode")
    if wallet_address is not None and (
        not isinstance(wallet_address, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet_address)
    ):
        raise ValueError("Invalid public address")
    if chain_id is not None and (type(chain_id) is not int or chain_id not in {8453, 84532}):
        raise ValueError("Unsupported payment network")
    if origin is not None:
        if not isinstance(origin, str) or len(origin) > 2048:
            raise ValueError("Invalid origin")
        parsed = urlsplit(origin)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment):
            raise ValueError("Invalid origin")
    result = {"protocol_version": 1, "service": "ready", "policy_revision": digest(policy.settings),
              "wallet": None, "identity": "not_checked", "payment_policy": "not_checked",
              "limits": None, "signed": False}
    if wallet_address is None:
        return result
    wallet = next((w for w in wallet_manager.list_wallets()
                   if w.address.lower() == wallet_address.lower() and w.chain == "evm"), None)
    if wallet is None:
        result["wallet"] = "not_found"
        return result
    result["wallet"] = "backed_up" if wallet.backup_confirmed_at else "backup_required"
    settings = policy.settings
    result['payment_schemes'] = [scheme for scheme, key in (('exact', 'x402'), ('batch', 'x402_batch'))
                                 if settings.get(key, {}).get('wallet_address', '').lower() == wallet_address.lower()
                                 and settings.get(key, {}).get('chain_id') == chain_id
                                 and settings.get(key, {}).get('lifetime_micro_usd', 0) > 0]
    result["identity"] = "approved" if (
        origin is not None and origin in settings.get("siwx_origins", [])
        and f"eip155:{chain_id}" in settings.get("identity_chains", [])
        and wallet_address.lower() in {w.lower() for w in settings.get("identity_wallets", [])}
    ) else "policy_required"
    if result["identity"] == "approved":
        # SIWX also binds to the independently installed service/network config.
        # Ordinary agent configuration cannot replace those protected choices.
        expected = httpx.URL(_payment_destination(app_config)["base_url"])
        expected_origin = f"{expected.scheme}://{expected.netloc.decode('ascii')}"
        if origin != expected_origin or f"eip155:{chain_id}" != str(app_config.X402_NETWORK):
            result["identity"] = "configuration_mismatch"
    rule = settings.get("x402_batch" if batch else "x402", {})
    if rule.get("wallet_address", "").lower() != wallet_address.lower() or rule.get("chain_id") != chain_id:
        result["payment_policy"] = "policy_required"
        return result
    # These are configured bounds, not a promise that arbitrary terms will pass.
    # Full recipients/transaction/time checks remain in Policy.sign.
    cap = integer(rule.get("lifetime_micro_usd", 0))
    per_payment = integer(rule.get("max_payment_micro_usd", 0))
    row = policy.db.execute("SELECT amount FROM usage WHERE scope='x402'").fetchone()
    used = int(row[0]) if row else 0
    result["limits"] = {"max_payment_micro_usd": per_payment, "lifetime_micro_usd": cap,
                        "remaining_micro_usd": max(0, cap - used)}
    result["payment_policy"] = "configured" if cap > used and per_payment > 0 else "limit_reached"
    return result
