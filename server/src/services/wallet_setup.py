"""Unsigned wallet setup inspection. No chain RPC, payments, or budget mutations."""
import re
from urllib.parse import urlsplit

from src.config import app_config
from src.custody import client
from src.services import wallet_manager
from src.shared.clients.mangrove import _payment_destination
from src.shared.errors import SigningError, ValidationError
from src.shared.x402.config import get_network, get_payer_wallet


def status(address: str | None = None) -> dict:
    network = get_network()
    selected = address if address is not None else get_payer_wallet() or None
    result = {"service": "unconfigured", "network": network, "address": selected,
              "wallet": "not_selected", "identity": "not_checked", "payment_policy": "not_checked",
              "limits": None, "policy_revision": None, "signed": False, "funds_checked": False}
    if selected is not None and (not isinstance(selected, str) or not re.fullmatch(r"0x[0-9a-fA-F]{40}", selected)):
        result.update(service="invalid_configuration", address=None)
        return result
    # Metadata only: never inspect ciphertext or a private custody database.
    local = next((w for w in wallet_manager._local_wallets()
                  if selected and w.address.lower() == selected.lower()), None)
    if local and local.custody_status == "migration_required":
        result["wallet"] = "migration_required"
    if not client.configured():
        return result
    if network not in {"eip155:8453", "eip155:84532"}:
        result["service"] = "unsupported_network"
        return result
    try:
        destination = urlsplit(_payment_destination(app_config)["base_url"])
    except (ValidationError, ValueError, TypeError):
        result["service"] = "invalid_configuration"
        return result
    try:
        inspected = client.call("readiness", {
            "wallet_address": selected, "chain_id": int(network.split(":")[1]),
            "origin": f"{destination.scheme}://{destination.netloc}",
            "batch": getattr(app_config, "X402_BATCH_ENABLED", False) is True,
        })
    except client.CustodyRefused:
        result["service"] = "inspection_refused"
        return result
    except SigningError:
        result["service"] = "unavailable"
        return result
    if (not isinstance(inspected, dict) or type(inspected.get("protocol_version")) is not int
            or inspected.get("protocol_version") != 1 or inspected.get("service") != "ready"
            or not {"wallet", "identity", "payment_policy", "limits", "policy_revision"} <= inspected.keys()
            or inspected.get("wallet") not in {None, "not_found", "backed_up", "backup_required"}
            or inspected.get("identity") not in {"not_checked", "approved", "policy_required", "configuration_mismatch"}
            or inspected.get("payment_policy") not in {"not_checked", "configured", "policy_required", "limit_reached"}):
        result["service"] = "upgrade_required"
        return result
    for field in ("service", "identity", "payment_policy", "limits", "policy_revision"):
        result[field] = inspected[field]
    schemes = inspected.get('payment_schemes')
    if isinstance(schemes, list) and all(isinstance(s, str) and s in {'exact', 'batch'} for s in schemes):
        result['payment_schemes'] = schemes
    if result["wallet"] != "migration_required":
        result["wallet"] = inspected["wallet"] or "not_selected"
    return result
