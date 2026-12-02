"""Wallet metadata and narrow signing adapters for isolated OS custody.

The ordinary agent never loads wallet plaintext. A dedicated custody identity
owns its key, database, policy and immutable installation. Local role checks here
route service-internal calls; operating-system access control is the boundary.
Human import, backup and backup confirmation have no REST/MCP/RPC authority.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Literal

from eth_account import Account
from eth_account.datastructures import SignedTransaction
from pydantic import BaseModel

from src.custody import client as custody_client
from src.custody import runtime as custody_runtime
from src.services.secret_vault import vault
from src.shared.crypto.fernet import decrypt, encrypt, get_master_key_source
from src.shared.db.sqlite import get_connection
from src.shared.errors import (
    ChainNotSupportedInV1,
    SigningError,
    WalletAlreadyExists,
    WalletNotFound,
)
from src.shared.logging import get_logger

_log = get_logger(__name__)

_ENCRYPTION_METHOD = "fernet-v1"


# ---------------------------------------------------------------------------
# x402 payment signing has a separate EIP-3009 validator from transactions.
#
# An x402 payment is EIP-712 typed data (EIP-3009 TransferWithAuthorization),
# not a transaction dict. It has no top-level `to`, no tx `type` and no
# authorizationList, so transaction validation cannot meaningfully refuse it — it is a different shape entirely.
#
# It is also NOT inert. The signature IS the payment instrument: whoever holds
# a signed authorization can submit it on-chain and pull `value` USDC from
# `from`, until validBefore expires or the nonce is spent. There is no second
# confirmation step where the user can change their mind. Signing here IS
# spending, so every check below runs BEFORE the key is decrypted, exactly as
# in sign().
#
# This helper validates the cryptographic structure. The isolated broker also
# enforces its protected wallet/payee allowlists, chain, per-payment amount,
# lifetime budget, freshness, backup and replay policy before invoking it.
# ---------------------------------------------------------------------------

_X402_PRIMARY_TYPE = "TransferWithAuthorization"

# Canonical USDC deployments, keyed by chain id. Unlike the 1inch routers
# (one address across chains via deterministic deploy), USDC is deployed
# per chain, so this guard binds contract TO chain: a Base-mainnet USDC
# address inside a Base-Sepolia payload is refused, and vice versa. That
# pairing is the check — neither half means anything alone.
#
# Hardcoded on purpose. X402_USDC_CONTRACT exists
# in config and is deliberately NOT read here: a guard whose allowlist comes
# from config can be widened by editing config, which defeats the point of
# having a guard. Adding a chain is a reviewed source change.
_X402_USDC_BY_CHAIN_ID: dict[int, str] = {
    8453: "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",   # Base mainnet
    84532: "0x036cbd53842c5426634e7929541ec2318f3dcf7e",  # Base Sepolia
}


def canonical_usdc_addresses() -> dict[int, str]:
    """Copy the locally reviewed USDC deployments without exposing mutable policy."""
    return _X402_USDC_BY_CHAIN_ID.copy()


# The canonical EIP-3009 struct, pinned field-for-field and in order.
#
# Checking primaryType alone is not enough: EIP-712 derives its typehash from
# the type DEFINITION, so a payload naming "TransferWithAuthorization" while
# defining different fields signs a different struct than the one we think we
# are approving. Pinning the definition means the bytes we sign are the bytes
# we validated.
_X402_AUTHORIZATION_FIELDS: tuple[tuple[str, str], ...] = (
    ("from", "address"),
    ("to", "address"),
    ("value", "uint256"),
    ("validAfter", "uint256"),
    ("validBefore", "uint256"),
    ("nonce", "bytes32"),
)

# The EIP712Domain fields a USDC payment carries. eth_account builds the
# domain separator from whatever keys `domain` holds, so anything outside this
# set changes the signed hash.
_X402_DOMAIN_KEYS = frozenset({"name", "version", "chainId", "verifyingContract"})

# USDC is 6-decimal on every chain in _X402_USDC_BY_CHAIN_ID. Only used to put
# a human-readable amount in the audit log, and only safe to apply because the
# guard has already pinned the token contract by then.
_USDC_DECIMALS = 6

_UINT256_MAX = 2**256 - 1


def _is_hex_address(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith("0x") or len(value) != 42:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


def _as_uint256(value: object, field: str) -> int:
    """Coerce an EIP-712 uint256 field, refusing anything out of range.

    bool is excluded explicitly — it is an int subclass in Python, and a
    stray True would otherwise sign as 1.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise SigningError(
            f"Refused to sign x402 authorization: `{field}` must be an integer, "
            f"got {type(value).__name__}.",
            suggestion="The payment envelope is malformed. Treat a non-integer amount or timestamp as a bug or a tampered 402 response — do not coerce it.",
        )
    if not 0 <= value <= _UINT256_MAX:
        raise SigningError(
            f"Refused to sign x402 authorization: `{field}` is out of uint256 range.",
            suggestion="The payment envelope is malformed. Do not sign a payload whose amount or timestamps cannot be represented on-chain.",
        )
    return value


def _validate_x402_authorization(
    domain: dict,
    types: dict,
    primary_type: str,
    message: dict,
    wallet_address: str,
) -> tuple[str, int, int]:
    """Refuse to sign anything that is not a USDC TransferWithAuthorization.

    Raises SigningError on any mismatch. Must run BEFORE the private key is
    decrypted so rejected payloads never touch plaintext.

    Returns (payee, value, chain_id) for the audit log — read only after the
    payload has been fully validated, so nothing unvalidated is ever logged
    as though it were approved.
    """
    # -- 0. Shape. These three come from parsing a remote server's 402
    # envelope, so they are attacker-influenced input: a non-mapping must
    # produce a clean refusal, not an AttributeError from the checks below.
    for label, part in (("domain", domain), ("types", types), ("message", message)):
        if not isinstance(part, dict):
            raise SigningError(
                f"Refused to sign x402 authorization: `{label}` must be a mapping, "
                f"got {type(part).__name__}.",
                suggestion="The payment envelope is malformed — it did not decode to EIP-712 typed data. Treat as a tampered or non-x402 402 response.",
            )

    # -- 1. The struct must be the one we mean, by name AND by definition.
    if primary_type != _X402_PRIMARY_TYPE:
        raise SigningError(
            f"Refused to sign x402 authorization: primaryType is {primary_type!r}, "
            f"and the guard permits only {_X402_PRIMARY_TYPE!r}. The agent signs "
            "USDC payment authorizations and nothing else — no permits, no "
            "delegations, no arbitrary typed data.",
            suggestion="If a future x402 scheme legitimately needs a different struct, add a separate guarded entry point for it — do not widen this one.",
        )

    declared = types.get(primary_type)
    if declared is None:
        raise SigningError(
            f"Refused to sign x402 authorization: types define no {primary_type!r} struct.",
            suggestion="The payment envelope is malformed — the primary type must be defined in `types`.",
        )
    # Every entry must be a field mapping. Skipping non-mappings instead would
    # let six canonical fields plus one junk entry normalize to exactly the
    # canonical tuple — validating a struct that is not the one handed to the
    # signer.
    if not isinstance(declared, list) or not all(isinstance(f, dict) for f in declared):
        raise SigningError(
            f"Refused to sign x402 authorization: the {primary_type!r} type "
            "definition is not a list of field mappings.",
            suggestion="The payment envelope is malformed — EIP-712 type definitions are lists of {name, type} mappings.",
        )
    normalized_fields = tuple((f.get("name"), f.get("type")) for f in declared)
    if normalized_fields != _X402_AUTHORIZATION_FIELDS:
        raise SigningError(
            "Refused to sign x402 authorization: the TransferWithAuthorization "
            "struct does not match the canonical EIP-3009 definition. EIP-712 "
            "hashes the type definition, so a mismatched definition signs a "
            "different struct than the one the guard approved.",
            suggestion=f"Expected fields, in order: {list(_X402_AUTHORIZATION_FIELDS)}. A mismatch means a tampered envelope or an SDK bug — investigate, do not bypass.",
        )
    extra_types = set(types) - {primary_type, "EIP712Domain"}
    if extra_types:
        raise SigningError(
            f"Refused to sign x402 authorization: unexpected type definitions "
            f"{sorted(extra_types)}. A flat EIP-3009 authorization declares no "
            "nested structs.",
            suggestion="Extra type definitions can smuggle nested data into the signed hash. Treat this as a tampered envelope.",
        )

    # Pin both the EIP-712 structure and the deployed token's domain.
    unexpected_domain_keys = set(domain) - _X402_DOMAIN_KEYS
    if unexpected_domain_keys:
        raise SigningError(
            f"Refused to sign x402 authorization: unexpected domain fields "
            f"{sorted(unexpected_domain_keys)}. The EIP-712 domain separator is "
            "built from these keys, so an unexpected one changes what is signed.",
            suggestion=f"A USDC payment domain carries only {sorted(_X402_DOMAIN_KEYS)}. Treat extra fields as a tampered envelope.",
        )

    # Int only, deliberately: a stringified chainId would be validated here and
    # then handed to eth_account verbatim, so what we checked and what we sign
    # could diverge. That divergence is the exact failure class this guard
    # exists to prevent, and no caller needs the leniency.
    chain_id = domain.get("chainId")
    if not isinstance(chain_id, int) or isinstance(chain_id, bool):
        raise SigningError(
            f"Refused to sign x402 authorization: domain.chainId is missing or "
            f"not an integer (got {chain_id!r}).",
            suggestion="The payment envelope is malformed. Never sign a payload that does not name the chain it applies to.",
        )

    expected_usdc = _X402_USDC_BY_CHAIN_ID.get(chain_id)
    if expected_usdc is None:
        raise SigningError(
            f"Refused to sign x402 authorization: chainId {chain_id} is not a "
            "supported payment chain.",
            suggestion=f"Supported chains: {sorted(_X402_USDC_BY_CHAIN_ID)} (Base mainnet, Base Sepolia). Adding one is a reviewed source change to _X402_USDC_BY_CHAIN_ID.",
        )

    verifying_contract = domain.get("verifyingContract")
    if not _is_hex_address(verifying_contract):
        raise SigningError(
            "Refused to sign x402 authorization: domain.verifyingContract is "
            f"missing or not an address (got {verifying_contract!r}).",
            suggestion="The payment envelope is malformed — the verifying contract is what binds the signature to a specific token.",
        )
    if verifying_contract.lower() != expected_usdc:
        raise SigningError(
            f"Refused to sign x402 authorization: verifyingContract "
            f"{verifying_contract} is not USDC on chain {chain_id}. The agent "
            "pays in USDC only — signing against an unknown token contract is "
            "how a forged envelope drains an arbitrary balance.",
            suggestion=f"Expected {expected_usdc} for chain {chain_id}. If the payment is genuinely denominated in another asset, that is a reviewed change, not a bypass.",
        )

    expected_name = {8453: "USD Coin", 84532: "USDC"}[chain_id]
    if domain.get("name") != expected_name or domain.get("version") != "2":
        raise SigningError(
            "Refused to sign x402 authorization: unexpected USDC domain name or version.",
            suggestion="Use the supported token domain for the configured chain; missing or altered domains are refused.",
        )

    # -- 3. The message must be exactly the canonical fields, well-formed.
    expected_keys = {name for name, _ in _X402_AUTHORIZATION_FIELDS}
    actual_keys = set(message)
    if actual_keys != expected_keys:
        raise SigningError(
            "Refused to sign x402 authorization: message fields do not match the "
            f"EIP-3009 authorization. Missing: {sorted(expected_keys - actual_keys)}; "
            f"unexpected: {sorted(actual_keys - expected_keys)}.",
            suggestion="The payment envelope is malformed. Do not sign a partially-populated or padded authorization.",
        )

    payer = message["from"]
    payee = message["to"]
    for label, addr in (("from", payer), ("to", payee)):
        if not _is_hex_address(addr):
            raise SigningError(
                f"Refused to sign x402 authorization: message.{label} is not an "
                f"address (got {addr!r}).",
                suggestion="The payment envelope is malformed. Both the payer and the payee must be well-formed addresses before anything is signed.",
            )

    if int(payee[2:], 16) == 0:
        raise SigningError(
            "Refused to sign x402 authorization: recipient is the zero address.",
            suggestion="The payment server must configure a valid receiving wallet.",
        )

    # The signer IS the payer under EIP-3009 — USDC recovers the signature and
    # requires it to match `from`. A mismatch is never a working payment, so
    # refusing it here turns a silent on-chain rejection into a clear local
    # error, and stops one wallet's key being used to author another's debit.
    if payer.lower() != wallet_address.lower():
        raise SigningError(
            f"Refused to sign x402 authorization: message.from ({payer}) is not "
            f"the signing wallet ({wallet_address}). Under EIP-3009 the payer "
            "and the signer must be the same account.",
            suggestion="Check the code path that built this payload — the payer address must come from the same wallet whose key is being asked to sign.",
        )

    value = _as_uint256(message["value"], "value")
    valid_after = _as_uint256(message["validAfter"], "validAfter")
    valid_before = _as_uint256(message["validBefore"], "validBefore")
    if valid_before <= valid_after:
        raise SigningError(
            "Refused to sign x402 authorization: validity window is empty.",
            suggestion="The payment server must provide a usable authorization lifetime.",
        )

    nonce = message["nonce"]
    if isinstance(nonce, str):
        stripped = nonce[2:] if nonce.startswith("0x") else nonce
        try:
            nonce_bytes = bytes.fromhex(stripped)
        except ValueError:
            nonce_bytes = b""
    elif isinstance(nonce, (bytes, bytearray)):
        nonce_bytes = bytes(nonce)
    else:
        nonce_bytes = b""
    if len(nonce_bytes) != 32:
        raise SigningError(
            "Refused to sign x402 authorization: message.nonce is not 32 bytes. "
            "The nonce is what makes an authorization single-use.",
            suggestion="Each payment attempt must carry a fresh 32-byte nonce — a reused or malformed nonce is burned server-side and the retry will fail.",
        )

    return payee, value, chain_id


# ---------------------------------------------------------------------------
# Response / model types
# ---------------------------------------------------------------------------


SecretType = Literal["private_key", "mnemonic", "seed"]


class WalletCreateResponse(BaseModel):
    """Response for POST /wallet/create.

    The plaintext secret is NEVER included. The deprecated vault_token is empty,
    with no usable vault token. The reveal_cmd names the human custody
    administrator workflow; ordinary agent authority cannot invoke it.
    """

    address: str
    chain: str
    network: str
    chain_id: int | None = None
    label: str | None = None
    created_at: datetime
    vault_token: str
    secret_type: SecretType
    master_key_source: str
    reveal_cmd: str
    secret_ttl_seconds: int
    backup_required: bool
    deposit_instructions: str
    safety_note: str


class WalletImportResponse(BaseModel):
    """Response for import_wallet. Metadata only — no secret material."""

    address: str
    chain: str
    network: str
    chain_id: int | None = None
    label: str | None = None
    created_at: datetime
    master_key_source: str
    backup_required: bool
    next_step: str


class StashSecretResponse(BaseModel):
    """Response for POST /internal/stash-secret. Opaque id only."""

    vault_token: str
    secret_ttl_seconds: int


class RevealSecretResponse(BaseModel):
    """Response for GET /internal/reveal-secret/{id} or /wallet/{addr}/reveal.

    Contains plaintext only inside the direct human-admin process. Never
    serialize this through REST, MCP or agent custody RPC.
    """

    secret: str
    address: str | None = None


class WalletListItem(BaseModel):
    """Redacted view of a stored wallet. Never carries secrets."""

    address: str
    chain: str
    network: str
    chain_id: int | None = None
    label: str | None = None
    created_at: datetime
    backup_confirmed_at: datetime | None = None
    is_configured_x402_payer: bool = False
    custody_status: str = "isolated"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _deposit_instructions(address: str, chain: str, network: str) -> str:
    if chain == "xrpl":
        return f"XRPL {network} address: {address}. Use XRP on this network only; ownership signing does not fund or activate the account."
    net_label = "mainnet (real funds)" if network == "mainnet" else f"{network}"
    chain_label = chain.upper() if chain == "evm" else chain
    return (
        f"Deposit to this {chain_label} address on {net_label}:\n"
        f"  {address}\n\n"
        "Start with a SMALL TEST AMOUNT (1-5 USDC). Verify via the discovered Markets balance tool "
        "before sending more. This wallet is dedicated to the agent — keep it "
        "separate from your personal holdings."
    )


def _validate_xrpl_network(network: str) -> None:
    if network not in {"mainnet", "testnet", "devnet"}:
        raise SigningError("Select mainnet, testnet or devnet for the XRPL wallet.")


def _xrpl_wallet(seed: str):
    from xrpl.core.addresscodec import decode_seed
    from xrpl.wallet import Wallet
    _, algorithm = decode_seed(seed.strip())
    return Wallet.from_seed(seed.strip(), algorithm=algorithm)


def _detect_secret_type(secret: str) -> SecretType:
    """Heuristic: 0x + 64 hex or 64 hex → private_key, else mnemonic."""
    s = secret.strip()
    if s.startswith("0x") and len(s) == 66:
        return "private_key"
    if len(s) == 64 and all(c in "0123456789abcdefABCDEF" for c in s):
        return "private_key"
    return "mnemonic"


def _derive_address(secret: str) -> str:
    """Return the EVM address derived from the given secret."""
    s = secret.strip()
    if _detect_secret_type(s) == "private_key":
        return Account.from_key(s).address
    Account.enable_unaudited_hdwallet_features()
    return Account.from_mnemonic(s).address


def _safety_note(secret_type: SecretType, master_key_source: str) -> str:
    return (f"Your {secret_type} is encrypted inside the dedicated custody service "
            f"(master-key source: {master_key_source}), outside the restricted agent UID. "
            "A human administrator must save an independent backup in the protected "
            "custody terminal and confirm it before live spending. Ordinary agent "
            "credentials cannot export this secret.")


def _secret_vault_ttl() -> int:
    from src.config import app_config
    try:
        return int(app_config.SECRET_VAULT_TTL_SECONDS)
    except (AttributeError, TypeError, ValueError):
        return 300


def _reveal_cmd_for(vault_token: str) -> str:
    return f"./scripts/reveal-secret.sh {vault_token}"


def _reveal_cmd_for_address(address: str) -> str:
    import shlex

    prefix = custody_runtime.admin_command_prefix()
    if prefix:
        return shlex.join([*prefix, "backup", address])
    return f"Human administrator: use the protected custody-service.py admin backup for {address}; follow docs/custody.md for installation paths."


# ---------------------------------------------------------------------------
# Create wallet inside custody (public metadata and human backup instructions)
# ---------------------------------------------------------------------------


def create_wallet(
    chain: str,
    network: str,
    chain_id: int | None = None,
    label: str | None = None,
) -> WalletCreateResponse:
    """Create and encrypt a wallet inside the dedicated custody service. Returns public metadata and human backup instructions, with an empty deprecated vault_token field."""
    if not custody_runtime.active():
        raise SigningError(
            "Wallet creation requires a separate human approval in the protected wallet screen.",
            suggestion="Open Wallets and backups in the independent custody approval screen, create or import the wallet, then refresh the wallet list. This does not authorize spending.",
        )
    chain_normalized = chain.lower()
    if chain_normalized == "xrpl":
        from xrpl.wallet import Wallet
        _validate_xrpl_network(network)
        wallet = Wallet.create()
        secret, address, secret_type = wallet.seed, wallet.classic_address, "seed"
        chain_id = None
    elif chain_normalized == "evm":
        acct = Account.create()
        secret = "0x" + acct.key.hex().removeprefix("0x")
        address, secret_type = acct.address, "private_key"
    else:
        raise ChainNotSupportedInV1("Supported wallet chains are evm and xrpl.")

    conn = get_connection()
    existing = conn.execute(
        "SELECT 1 FROM wallets WHERE address = ?", (address,),
    ).fetchone()
    if existing:
        raise WalletAlreadyExists(
            f"Wallet with address {address} is already stored.",
            suggestion="Use GET /wallet/list to see stored wallets.",
        )

    encrypted = encrypt(secret.encode())
    created_at = datetime.now(timezone.utc)
    wallet_id = str(uuid.uuid4())

    conn.execute(
        """INSERT INTO wallets
           (id, address, chain, network, chain_id, encrypted_secret,
            encryption_method, label, created_at, metadata_json)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            wallet_id, address, chain_normalized, network, chain_id,
            encrypted, _ENCRYPTION_METHOD, label, created_at.isoformat(), None,
        ),
    )
    conn.commit()

    # Backup is a direct human-admin operation, never a redeemable bearer token.
    del secret
    vault_token = ""

    _log.info(
        "wallet.created",
        wallet_id=wallet_id,
        address=address,
        chain=chain_normalized,
        network=network,
        chain_id=chain_id,
        secret_type=secret_type,
    )

    return WalletCreateResponse(
        address=address,
        chain=chain_normalized,
        network=network,
        chain_id=chain_id,
        label=label,
        created_at=created_at,
        vault_token=vault_token,
        secret_type=secret_type,
        master_key_source=get_master_key_source(),
        reveal_cmd=_reveal_cmd_for_address(address),
        secret_ttl_seconds=0,
        backup_required=True,
        deposit_instructions=_deposit_instructions(address, chain_normalized, network),
        safety_note=_safety_note(secret_type, get_master_key_source()),
    )


# ---------------------------------------------------------------------------
# Import wallet (secret provided via stash_secret, consumed by vault_token)
# ---------------------------------------------------------------------------


def import_wallet(
    vault_token: str,
    chain: str = "evm",
    network: str = "mainnet",
    chain_id: int | None = 8453,
    label: str | None = None,
) -> WalletImportResponse:
    """Human custody administrator imports a secret from its internal one-use vault. Ordinary agent processes cannot invoke this function; no import RPC exists."""
    custody_runtime.require()
    chain_normalized = chain.lower()
    if chain_normalized not in {"evm", "xrpl"}:
        raise ChainNotSupportedInV1("Supported wallet chains are evm and xrpl.")
    if chain_normalized == "xrpl":
        _validate_xrpl_network(network)
        chain_id = None

    try:
        secret = vault.reveal(vault_token)
    except KeyError as e:
        raise SigningError(
            "vault_token is unknown or has expired.",
            suggestion=(
                "Restart the direct human custody administrator import command. "
                "No agent-side token or HTTP import is supported."
            ),
        ) from e

    try:
        address = (_xrpl_wallet(secret).classic_address if chain_normalized == "xrpl"
                   else _derive_address(secret))
    except Exception:  # noqa: BLE001
        raise SigningError(
            "Could not derive the selected wallet address from the provided secret.",
            suggestion="Use an XRPL family seed for xrpl, or an EVM private key or BIP39 mnemonic for evm.",
        ) from None

    conn = get_connection()
    existing = conn.execute(
        "SELECT * FROM wallets WHERE address = ?", (address,),
    ).fetchone()
    if existing:
        del secret
        if existing["chain"] != chain_normalized or (
            chain_normalized == "xrpl" and existing["network"] != network
        ):
            raise WalletAlreadyExists(
                "This wallet is already stored for a different chain or XRPL network.",
            )
        return WalletImportResponse(
            address=existing["address"], chain=existing["chain"],
            network=existing["network"], chain_id=existing["chain_id"],
            label=existing["label"], created_at=existing["created_at"],
            master_key_source=get_master_key_source(),
            backup_required=not bool(existing["backup_confirmed_at"]),
            next_step="Wallet already saved. Confirm its backup if needed, then select it as payer for the configured payment network.",
        )

    encrypted = encrypt(secret.encode())
    # Drop reference to plaintext immediately.
    del secret
    created_at = datetime.now(timezone.utc)
    wallet_id = str(uuid.uuid4())

    conn.execute(
        """INSERT INTO wallets
           (id, address, chain, network, chain_id, encrypted_secret,
            encryption_method, label, created_at, metadata_json,
            backup_confirmed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            wallet_id, address, chain_normalized, network, chain_id,
            encrypted, _ENCRYPTION_METHOD, label, created_at.isoformat(), None,
            # Imported wallets: user already has the secret off-agent by
            # definition (they just typed it into stash-secret.sh). Auto-
            # confirm backup so they don't have to do it again.
            created_at.isoformat(),
        ),
    )
    conn.commit()

    _log.info(
        "wallet.imported",
        wallet_id=wallet_id,
        address=address,
        chain=chain_normalized,
        network=network,
        chain_id=chain_id,
    )

    return WalletImportResponse(
        address=address,
        chain=chain_normalized,
        network=network,
        chain_id=chain_id,
        label=label,
        created_at=created_at,
        master_key_source=get_master_key_source(),
        backup_required=False,  # imported: user already has it
        next_step=(
            "Verify balance with the discovered Markets balance tool. The wallet is live — auto-"
            "confirmed as backed-up because you typed the key into the CLI, "
            "which means you have it off-agent already."
        ),
    )


# ---------------------------------------------------------------------------
# Reveal-on-demand (out-of-band via CLI, never through MCP)
# ---------------------------------------------------------------------------


def reveal_wallet_secret(address: str) -> RevealSecretResponse:
    """Human custody administrator reads a stored secret directly in its private terminal. No REST, MCP, or agent RPC route can invoke this operation."""
    custody_runtime.require()
    secret = _load_secret(address)
    _log.info("wallet.secret_revealed", address=address)
    return RevealSecretResponse(secret=secret, address=address)


def stash_external_secret(secret: str, address_hint: str | None = None) -> str:
    """Stage hidden terminal input inside the human custody administrator process. The token is process-internal and is never returned to an agent client."""
    custody_runtime.require()
    if not secret or not secret.strip():
        raise ValueError("secret must be non-empty")
    # If we can derive an address, tag the vault entry for later reveal-by-address.
    tag = address_hint
    if tag is None:
        try:
            tag = _derive_address(secret)
        except Exception:  # noqa: BLE001
            tag = None
    return vault.stash_for_address(secret, address=tag) if tag else vault.stash(secret)


# ---------------------------------------------------------------------------
# Backup confirmation (gates live trading)
# ---------------------------------------------------------------------------


def confirm_backup(address: str) -> WalletListItem:
    """Human custody administrator confirms an off-agent backup. The agent cannot set this state through its credential or RPC."""
    custody_runtime.require()
    conn = get_connection()
    row = conn.execute(
        "SELECT 1 FROM wallets WHERE address = ?", (address,),
    ).fetchone()
    if not row:
        raise WalletNotFound(
            f"Wallet {address} not found.",
            suggestion="Use GET /wallet/list to see stored wallets.",
        )
    now = datetime.now(timezone.utc)
    conn.execute(
        "UPDATE wallets SET backup_confirmed_at = ? WHERE address = ?",
        (now.isoformat(), address),
    )
    conn.commit()
    _log.info("wallet.backup_confirmed", address=address, confirmed_at=now.isoformat())
    updated = conn.execute(
        """SELECT address, chain, network, chain_id, label, created_at,
                  backup_confirmed_at
           FROM wallets WHERE address = ?""",
        (address,),
    ).fetchone()
    return WalletListItem(
        address=updated["address"],
        chain=updated["chain"],
        network=updated["network"],
        chain_id=updated["chain_id"],
        label=updated["label"],
        created_at=datetime.fromisoformat(updated["created_at"]),
        backup_confirmed_at=datetime.fromisoformat(updated["backup_confirmed_at"])
        if updated["backup_confirmed_at"] else None,
    )


def require_backup_confirmed(address: str) -> None:
    """Raise SigningError if the wallet has no backup confirmation.

    Called by execute_swap / live-promotion paths. Paper mode does not
    call this — no real funds at risk.
    """
    if not custody_runtime.active():
        require_custody_signable(address)
    if not custody_runtime.active() and custody_client.configured():
        row = _get_wallet_row(address)
        if not row or not row.get("backup_confirmed_at"):
            raise SigningError("Wallet requires human backup confirmation in the isolated custody administrator terminal.")
        return
    row = get_connection().execute(
        "SELECT backup_confirmed_at FROM wallets WHERE address = ?",
        (address,),
    ).fetchone()
    if not row:
        raise WalletNotFound(
            f"Wallet {address} not found.",
            suggestion="Use GET /wallet/list to see stored wallets.",
        )
    if not row["backup_confirmed_at"]:
        raise SigningError(
            f"Wallet {address} is not backed up. Live trading refused.",
            suggestion=(
                "The human custody administrator must back up this exact wallet "
                "outside the agent and run its direct confirm-backup command: "
                f"{address}. Follow docs/custody.md; ordinary API authority cannot confirm it."
            ),
        )


CUSTODY_MIGRATION_SUGGESTION = (
    "A human administrator must install isolated custody and complete the migration in "
    "docs/custody.md (migrate, retire the legacy ciphertext, then confirm the backup in the "
    "custody administrator terminal). Paper trading is unaffected."
)


def _custody_status(encryption_method: str | None) -> str:
    """Agent-side custody state of a local wallet row.

    ``migration_required``: the key is still legacy agent ciphertext, which no
    longer signs. ``custody_unconfigured``: the wallet lives in custody but this
    agent has no custody socket. ``isolated``: custody can sign for it.
    """
    if encryption_method != "external-custody":
        return "migration_required"
    return "isolated" if custody_client.configured() else "custody_unconfigured"


def require_custody_signable(address: str) -> None:
    """Refuse, in the agent process, a wallet that isolated custody cannot sign for."""
    row = get_connection().execute(
        "SELECT encryption_method FROM wallets WHERE address = ?", (address,),
    ).fetchone()
    status = _custody_status(row["encryption_method"]) if row else (
        "isolated" if custody_client.configured() else "custody_unconfigured")
    if status == "migration_required":
        raise SigningError(
            f"Wallet {address} has custody_status migration_required: its key is still held by "
            "the legacy agent database, which can no longer sign. Live promotion, live entries, "
            "exits and payments from it are refused.",
            suggestion=CUSTODY_MIGRATION_SUGGESTION,
        )
    if status == "custody_unconfigured":
        raise SigningError(
            "Isolated wallet custody is not configured, so no wallet can sign. Live promotion, "
            "live entries, exits and payments are refused.",
            suggestion=CUSTODY_MIGRATION_SUGGESTION,
        )


def custody_readiness() -> dict:
    """Public custody summary for /status: counts only, no addresses.

    ``unsignable_live_allocations`` counts active allocations of live or
    exit-only strategies whose wallet custody cannot sign for, so their
    entries, exits and protective exits would fail.
    """
    conn = get_connection()
    rows = conn.execute("SELECT address, encryption_method FROM wallets").fetchall()
    statuses = {r["address"]: _custody_status(r["encryption_method"]) for r in rows}
    live = conn.execute(
        """SELECT a.wallet_address FROM allocations a JOIN strategies s ON s.id = a.strategy_id
           WHERE a.active = 1 AND (s.status = 'live' OR s.exit_only_mode = 'live')""",
    ).fetchall()
    unsignable = sum(1 for r in live if statuses.get(r["wallet_address"], "migration_required") != "isolated")
    migration = sum(1 for status in statuses.values() if status == "migration_required")
    return {
        "configured": custody_client.configured(),
        "migration_required_wallets": migration,
        "unsignable_live_allocations": unsignable,
        "action_required": bool(migration or unsignable),
        "guide": "docs/custody.md",
    }


# ---------------------------------------------------------------------------
# List / load / exists
# ---------------------------------------------------------------------------


def list_wallets() -> list[WalletListItem]:
    """Return all stored wallets. Secrets are NEVER returned."""
    if not custody_runtime.active() and custody_client.configured():
        result = [WalletListItem.model_validate(item) for item in custody_client.call("list_wallets", {})]
        for item in result:
            try:
                _cache_wallet_metadata(item.model_dump(mode="json"))
            except SigningError:
                # Migrated into custody, but the legacy ciphertext is not retired yet.
                item.custody_status = "migration_required"
        listed = {item.address.lower() for item in result}
        return result + [item for item in _local_wallets()
                         if item.custody_status == "migration_required" and item.address.lower() not in listed]
    return _local_wallets()


def _local_wallets() -> list[WalletListItem]:
    from src.services.payment_identity import configured_payer_address

    payer = configured_payer_address()
    rows = get_connection().execute(
        """SELECT address, chain, network, chain_id, label, created_at,
                  backup_confirmed_at, encryption_method
           FROM wallets ORDER BY created_at DESC""",
    ).fetchall()
    return [
        WalletListItem(
            address=r["address"],
            custody_status="isolated" if custody_runtime.active() else _custody_status(r["encryption_method"]),
            is_configured_x402_payer=bool(payer and r["chain"] == "evm" and r["address"].lower() == payer.lower()),
            chain=r["chain"],
            network=r["network"],
            chain_id=r["chain_id"],
            label=r["label"],
            created_at=datetime.fromisoformat(r["created_at"]),
            backup_confirmed_at=datetime.fromisoformat(r["backup_confirmed_at"])
            if r["backup_confirmed_at"] else None,
        )
        for r in rows
    ]


def _cache_wallet_metadata(item: dict) -> None:
    """Keep foreign-key-compatible public wallet records in the agent journal."""
    conn = get_connection()
    previous = conn.execute("SELECT encryption_method FROM wallets WHERE address=?", (item["address"],)).fetchone()
    if previous and previous["encryption_method"] != "external-custody":
        raise SigningError("Legacy wallet ciphertext remains in the agent database. Complete human custody migration and retirement before using this identity.")
    conn.execute("""INSERT INTO wallets(id,address,chain,network,chain_id,encrypted_secret,
        encryption_method,label,created_at,metadata_json,backup_confirmed_at)
        VALUES(?,?,?,?,?,X'','external-custody',?,?,NULL,?)
        ON CONFLICT(address) DO UPDATE SET label=excluded.label,
        backup_confirmed_at=excluded.backup_confirmed_at""",
        (str(uuid.uuid4()), item["address"], item["chain"], item["network"], item.get("chain_id"),
         item.get("label"), item["created_at"], item.get("backup_confirmed_at")))
    conn.commit()


def _load_secret(address: str) -> str:
    custody_runtime.require()
    row = get_connection().execute(
        "SELECT encrypted_secret, encryption_method FROM wallets WHERE address = ?",
        (address,),
    ).fetchone()
    if not row:
        raise WalletNotFound(
            f"Wallet {address} not found.",
            suggestion="Use GET /wallet/list to see stored wallets or POST /wallet/create to add one.",
        )
    if row["encryption_method"] != _ENCRYPTION_METHOD:
        raise SigningError(
            f"Unknown encryption method: {row['encryption_method']}",
            suggestion="The wallet was encrypted with a different version; manual migration required.",
        )
    return decrypt(row["encrypted_secret"]).decode()


# ---------------------------------------------------------------------------
# Isolated signing adapters and custody-internal cryptography
# ---------------------------------------------------------------------------


def _account_from_secret(secret: str):
    """Derive an account only inside the immutable custody process. Python immutable strings cannot be reliably erased; custody isolation limits who can read that process."""
    if secret.startswith("0x") or len(secret) == 64:
        return Account.from_key(secret)
    Account.enable_unaudited_hdwallet_features()
    return Account.from_mnemonic(secret)


def sign(unsigned_tx: dict, wallet_address: str, chain_id: int | None = None, *, intent=None) -> str:
    """Sign a transaction whose decoded effects match its immutable intent. Ordinary processes route to isolated custody, which enforces independent human policy, backup, spending and replay limits before releasing a signature."""
    from src.services.transaction_intent import intent_to_dict, validate_transaction

    normalized = validate_transaction(unsigned_tx, intent, wallet_address, chain_id)
    if not custody_runtime.active():
        return custody_client.call("sign", {"unsigned_tx": unsigned_tx,
            "wallet_address": wallet_address, "chain_id": chain_id,
            "intent": intent_to_dict(intent)})
    secret = _load_secret(wallet_address)
    try:
        account = _account_from_secret(secret)
        signed: SignedTransaction = account.sign_transaction(normalized)
    except Exception:  # noqa: BLE001
        raise SigningError(
            "Failed to sign transaction with the stored wallet.",
            suggestion="Verify the tx dict has all EVM required fields. Pass chain_id explicitly if the SDK payload omits it.",
        ) from None
    finally:
        del secret

    _log.info(
        "wallet.signed_tx",
        wallet_address=wallet_address,
        chain_id=normalized.get("chainId"),
        to=normalized.get("to"),
        tx_type=normalized.get("type", 0),
    )
    raw = signed.rawTransaction if hasattr(signed, "rawTransaction") else signed.raw_transaction
    raw_hex = raw.hex()
    return raw_hex if raw_hex.startswith("0x") else "0x" + raw_hex


def sign_batch_withdrawal(*, unsigned_tx: dict, wallet_address: str, channel_config: dict,
                          action: str, amount: int = 0) -> str:
    """Human-administrator-only escape signing; deliberately absent from agent RPC."""
    from src.custody.batch import validate_withdrawal

    if not custody_runtime.active():
        raise SigningError('Escrow withdrawal signing requires the independent custody administrator.')
    validate_withdrawal(unsigned_tx=unsigned_tx, wallet_address=wallet_address, channel_config=channel_config,
                        action=action, amount=amount)
    require_backup_confirmed(wallet_address)
    secret = _load_secret(wallet_address)
    try:
        signed = _account_from_secret(secret).sign_transaction(unsigned_tx)
        return '0x' + bytes(signed.raw_transaction).hex()
    finally:
        del secret


def sign_batch_payment(*, domain: dict, types: dict, primary_type: str, message: dict,
                       wallet_address: str, channel_config: dict, deposit_salt: str | None = None) -> bytes:
    """Sign only the official batch voucher/deposit through isolated custody policy."""
    from src.custody.batch import validate

    message = {key: ("0x" + bytes(value).hex() if isinstance(value, (bytes, bytearray)) else value)
               for key, value in message.items()}
    arguments = dict(domain=domain, types=types, primary_type=primary_type, message=message,
                     wallet_address=wallet_address, channel_config=channel_config, deposit_salt=deposit_salt)
    validate(**arguments)
    if not custody_runtime.active():
        result = custody_client.call("sign_batch_payment", arguments)
        return bytes.fromhex(result.removeprefix("0x"))
    secret = _load_secret(wallet_address)
    try:
        signed = _account_from_secret(secret).sign_typed_data(
            domain_data=domain, message_types=types, message_data=message)
        return bytes(signed.signature)
    except Exception:
        raise SigningError("Failed to sign the guarded batch payment.") from None
    finally:
        del secret


def sign_x402_authorization(
    *,
    domain: dict,
    types: dict[str, list[dict[str, str]]],
    primary_type: str,
    message: dict,
    wallet_address: str,
) -> bytes:
    """Sign exactly the guarded EIP-3009 USDC structure. The isolated broker additionally enforces its independently configured payee, lifetime budget, per-payment limit, freshness, backup and replay controls."""
    if not custody_runtime.active():
        message = {key: ("0x" + bytes(value).hex() if isinstance(value, (bytes, bytearray)) else value)
                   for key, value in message.items()}
        result = custody_client.call("sign_x402_authorization", {"domain": domain, "types": types,
            "primary_type": primary_type, "message": message, "wallet_address": wallet_address})
        return bytes.fromhex(result.removeprefix("0x"))
    payee, value, chain_id = _validate_x402_authorization(
        domain, types, primary_type, message, wallet_address
    )

    # Log the approved destination and amount BEFORE the key is decrypted, so
    # the audit trail records what the guard accepted even if signing then
    # fails. The payee is uncapped by design, so it must at minimum always be
    # visible. Both the raw units and the USD amount are recorded: `value` is
    # what is actually signed, `value_usd` is what a human reads during an
    # incident without having to remember USDC's decimals.
    _log.info(
        "wallet.x402_authorization_approved",
        wallet_address=wallet_address,
        chain_id=chain_id,
        verifying_contract=domain.get("verifyingContract"),
        payee=payee,
        value=value,
        value_usd=value / 10**_USDC_DECIMALS,
    )

    # eth_account derives EIP712Domain from domain_data and rejects it being
    # declared in message_types, so drop it if the caller included it.
    signing_types = {k: v for k, v in types.items() if k != "EIP712Domain"}

    secret = _load_secret(wallet_address)
    try:
        account = _account_from_secret(secret)
        signed = account.sign_typed_data(
            domain_data=domain,
            message_types=signing_types,
            message_data=message,
        )
    except Exception:  # noqa: BLE001
        raise SigningError(
            "Failed to sign x402 authorization with the stored wallet.",
            suggestion="The payload passed the guard, so this is a signing-layer failure — check that the wallet's stored secret is intact and that domain/message field types match the EIP-3009 definition.",
        ) from None
    finally:
        del secret

    _log.info(
        "wallet.signed_x402_authorization",
        wallet_address=wallet_address,
        chain_id=chain_id,
        payee=payee,
        value=value,
        value_usd=value / 10**_USDC_DECIMALS,
    )
    return bytes(signed.signature)


def _validate_marketplace_proof(challenge: dict, *, operation: str, arguments: dict,
                                wallet_address: str, audience: str, identity: dict,
                                chain_id: int | None, xrpl_network: str | None = None) -> tuple[str, str]:
    """Validate public proof metadata/current validity without loading any key."""
    from src.services.marketplace_authorization import validate_challenge

    row = _get_wallet_row(wallet_address)
    if not row:
        raise SigningError("Select a stored marketplace wallet.")
    chain = "xrpl" if row["chain"] == "xrpl" else "base"
    if chain == "xrpl":
        _validate_xrpl_network(xrpl_network)
        if row["network"] != xrpl_network:
            raise SigningError("XRPL wallet network does not match the marketplace configuration.")
    elif (row["chain"] != "evm" or chain_id not in {8453, 84532}
          or row["chain_id"] != chain_id):
        raise SigningError("Marketplace authorization requires the selected local Base wallet.")
    require_backup_confirmed(wallet_address)
    message = validate_challenge(challenge, operation=operation, arguments=arguments,
                                 wallet=wallet_address, audience=audience, identity=identity, chain=chain,
                                 network=f"xrpl:{xrpl_network}" if chain == "xrpl" else f"eip155:{chain_id}")
    return chain, message


def sign_marketplace_proof(challenge: dict, *, operation: str, arguments: dict,
                           wallet_address: str, audience: str, identity: dict,
                           chain_id: int | None, xrpl_network: str | None = None) -> dict:
    """Sign a validated ownership action using the selected wallet's chain adapter."""
    if not custody_runtime.active():
        return custody_client.call("sign_marketplace_proof", {"challenge": challenge,
            "operation": operation, "arguments": arguments, "wallet_address": wallet_address,
            "audience": audience, "identity": identity, "chain_id": chain_id,
            "xrpl_network": xrpl_network})
    from eth_account.messages import encode_defunct

    chain, message = _validate_marketplace_proof(challenge, operation=operation, arguments=arguments,
        wallet_address=wallet_address, audience=audience, identity=identity,
        chain_id=chain_id, xrpl_network=xrpl_network)
    secret = _load_secret(wallet_address)
    try:
        if chain == "xrpl":
            from xrpl.core import keypairs
            wallet = _xrpl_wallet(secret)
            if wallet.classic_address != wallet_address:
                raise ValueError
            proof = {"signature": keypairs.sign(message.encode(), wallet.private_key),
                     "public_key": wallet.public_key}
        else:
            account = _account_from_secret(secret)
            if account.address.lower() != wallet_address.lower():
                raise ValueError
            proof = {"signature": account.sign_message(encode_defunct(text=message)).signature.hex()}
    except Exception:
        raise SigningError("Failed to sign the marketplace authorization with the selected wallet.") from None
    finally:
        del secret
    _log.info("wallet.signed_marketplace_authorization", wallet_address=wallet_address,
              chain=chain, operation=operation)
    return proof


def sign_marketplace_authorization(challenge: dict, **kwargs) -> str:
    return sign_marketplace_proof(challenge, **kwargs)["signature"]


_SIWX_CHAINS = {"eip155:8453": 8453, "eip155:84532": 84532}
_SIWX_NONCE = re.compile(r"^[A-Za-z0-9]{8,64}$")
_SIWX_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_SIWX_MAX_WINDOW_SECONDS = 600
_SIWX_CLOCK_SKEW_SECONDS = 60


def _validate_siwx(*, wallet_address: str, domain: str, uri: str, chain: str, nonce: str,
                   issued_at: str, expiration_time: str) -> int:
    """Refuse any Sign-In-With-X request but a short proof for the configured MangroveAI.

    Runs before the key is decrypted. Returns the numeric chain id.
    """
    import httpx

    from src.config import app_config
    from src.shared.clients.mangrove import _payment_destination

    # Validate the exact text that will be signed, before URL/date parsers can
    # normalize it. Otherwise ISO parsers accept a newline as a date/time
    # separator, and regex '$' accepts a nonce ending with a newline.
    for value in (wallet_address, domain, uri, chain, nonce, issued_at, expiration_time):
        if (type(value) is not str
                or any(ord(char) < 32 or 127 <= ord(char) <= 159 or char in "\u2028\u2029" for char in value)):
            raise SigningError("Refused to sign: Sign-In-With-X fields must be text without control characters.")
    if not _is_hex_address(wallet_address):
        raise SigningError("Refused to sign: malformed Sign-In-With-X wallet address.")
    expected = httpx.URL(_payment_destination(app_config)["base_url"])
    expected_origin = f"{expected.scheme}://{expected.netloc.decode('ascii')}"
    try:
        target = httpx.URL(uri)
    except httpx.InvalidURL:
        raise SigningError("Refused to sign: malformed Sign-In-With-X URI.") from None
    if (domain != expected.netloc.decode("ascii")
            or f"{target.scheme}://{target.netloc.decode('ascii')}" != expected_origin):
        raise SigningError("Refused to sign: a Sign-In-With-X proof is only signed for the "
                           "configured MangroveAI service.")
    chain_id = _SIWX_CHAINS.get(chain)
    row = _get_wallet_row(wallet_address)
    if (chain_id is None or not row or row["chain"] != "evm"
            or chain != str(app_config.X402_NETWORK)):
        raise SigningError("Refused to sign: Sign-In-With-X needs the selected Base wallet on "
                           "the configured network.")
    if not _SIWX_NONCE.fullmatch(nonce):
        raise SigningError("Refused to sign: malformed Sign-In-With-X nonce.")
    if not all(_SIWX_TIMESTAMP.fullmatch(value) for value in (issued_at, expiration_time)):
        raise SigningError("Refused to sign: Sign-In-With-X times must use RFC3339 text with a time zone.")
    try:
        issued = datetime.fromisoformat(issued_at.replace("Z", "+00:00"))
        expires = datetime.fromisoformat(expiration_time.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        raise SigningError("Refused to sign: malformed Sign-In-With-X time.") from None
    if issued.tzinfo is None or expires.tzinfo is None:
        # A time with no zone cannot be compared with now, and a signer must not guess it.
        raise SigningError("Refused to sign: Sign-In-With-X times must carry a time zone.")
    now = datetime.now(timezone.utc)
    window = (expires - issued).total_seconds()
    if (abs((now - issued).total_seconds()) > _SIWX_CLOCK_SKEW_SECONDS
            or expires <= now or not 0 < window <= _SIWX_MAX_WINDOW_SECONDS):
        raise SigningError("Refused to sign: a Sign-In-With-X proof must start now and last "
                           "at most ten minutes.")
    return chain_id


def sign_siwx_message(*, wallet_address: str, domain: str, uri: str, chain: str, nonce: str,
                      issued_at: str, expiration_time: str) -> str:
    """Sign a Sign-In-With-X (EIP-4361) proof of this wallet for MangroveAI.

    The narrow typed helper ``sign_message`` calls for, not a reopening of it: the caller
    supplies fields, never text. The message is built here, with a fixed statement, after
    ``_validate_siwx`` has confirmed the configured MangroveAI origin, the wallet's own
    Base network, a well-formed nonce and a window of at most ten minutes starting now.
    The signature proves identity only -- it authorizes no transfer and no transaction.
    Backup confirmation is not required, for the same reason.
    """
    if not custody_runtime.active():
        return custody_client.call("sign_siwx_message", {"wallet_address": wallet_address,
            "domain": domain, "uri": uri, "chain": chain, "nonce": nonce,
            "issued_at": issued_at, "expiration_time": expiration_time})
    from eth_account.messages import encode_defunct

    from src.shared.x402.siwx import STATEMENT, VERSION, format_eip4361

    chain_id = _validate_siwx(wallet_address=wallet_address, domain=domain, uri=uri,
                              chain=chain, nonce=nonce, issued_at=issued_at,
                              expiration_time=expiration_time)
    message = format_eip4361(domain=domain, address=wallet_address, uri=uri, version=VERSION,
                             chain_id=chain_id, nonce=nonce, issued_at=issued_at,
                             statement=STATEMENT, expiration_time=expiration_time)
    secret = _load_secret(wallet_address)
    try:
        account = _account_from_secret(secret)
        if account.address.lower() != wallet_address.lower():
            raise ValueError
        signature = account.sign_message(encode_defunct(text=message)).signature.hex()
    except Exception:  # noqa: BLE001
        raise SigningError("Failed to sign the Sign-In-With-X proof with the stored wallet.") from None
    finally:
        del secret
    _log.info("wallet.signed_siwx", wallet_address=wallet_address, domain=domain,
              chain_id=chain_id)
    return "0x" + signature.removeprefix("0x")


def sign_message(message: str | bytes, wallet_address: str) -> str:
    """General-purpose personal message signing is disabled.

    EIP-191 signatures and EIP-7702 authorization signatures have distinct
    signing preimages. Historical source alone does not identify the incident's
    signing route. Dedicated identity/payment proofs remain separately guarded.
    """
    # Arguments deliberately accepted for signature compatibility — they are
    # not used, since we refuse all calls. Referenced here to avoid lint warnings.
    _ = (message, wallet_address)
    raise SigningError(
        "Refused to sign: sign_message is disabled by the wallet signing guard. "
        "The agent only signs 1inch swap txs and approve() calls for 1inch routers — "
        "general-purpose message signing is not an authorized custody operation.",
        suggestion="If a specific 1inch flow needs message signing, add a narrow typed helper with its own guard — do not reopen the general personal_sign endpoint.",
    )


def _get_wallet_row(address: str) -> dict | None:
    if not custody_runtime.active() and custody_client.configured():
        return next((item.model_dump(mode="json") for item in list_wallets()
                     if item.address.lower() == address.lower()), None)
    row = get_connection().execute(
        """SELECT address, chain, network, chain_id, label, created_at,
                  backup_confirmed_at
           FROM wallets WHERE address = ?""",
        (address,),
    ).fetchone()
    return dict(row) if row else None


def wallet_exists(address: str) -> bool:
    return _get_wallet_row(address) is not None
