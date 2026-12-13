"""MCP tool definitions for the mangrove-agent.

Every tool mirrors a REST route by calling the same service function.
Zero duplicated business logic — the MCP layer is just a different
interface over the same code.

Auth: tools accept an `api_key` parameter; `has_valid_api_key` validates
against config. Returns the spec-shaped `AgentError` JSON on failure.
Discovery tools (`status`, `list_tools`) bypass auth.

Naming: plain verb_resource form (no project prefix). The MCP server
namespace is enough. See docs/specification.md MCP Tools table.
"""
from __future__ import annotations

import json
from typing import Annotated, Any

from httpx import HTTPStatusError
from mangrove_ai.exceptions import APIError as AIAPIError
from mangrove_markets.exceptions import APIError as MarketsAPIError
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from src.mcp.registry import ToolEntry, ToolParam, clear_tools, register_tool
from src.shared.auth.middleware import get_request_api_key, has_valid_api_key
from src.shared.errors import AgentError, SigningError, upstream_access_error
from src.shared.logging import get_logger

_log = get_logger(__name__)



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _err(code: str, message: str, suggestion: str | None = None, status: int = 400) -> str:
    return json.dumps({
        "error": True,
        "code": code,
        "message": message,
        "suggestion": suggestion,
        "correlation_id": None,
    })


def _auth_error() -> str:
    return _err(
        "AUTH_INVALID_API_KEY",
        "API key required or invalid.",
        "Pass a valid api_key parameter matching the configured API_KEYS.",
        status=401,
    )


def _handle_agent_error(e: Exception) -> str:
    return _handle_upstream_error("SDK_ERROR", e)


def _handle_upstream_error(code: str, error: Exception) -> str:
    """Preserve agent errors while withholding untrusted SDK error text."""
    access_error = upstream_access_error(error)
    if access_error is not None:
        return json.dumps(access_error.to_dict())
    if isinstance(error, AgentError):
        return json.dumps(error.to_dict())
    return _err(code, "The upstream service request failed.")


def _require(api_key: str) -> bool:
    """Return True if the call is authenticated, False otherwise.

    Accepts the key either as the explicit `api_key` tool parameter OR via the
    request's `X-API-Key` HTTP header. Claude Code registers this server with
    the key as a header (`claude mcp add --header "X-API-Key: <key>"`), which
    FastMCP tools never receive as a param — src/app.py bridges that header into
    a ContextVar that we consult here. The explicit param wins when supplied.
    """
    return has_valid_api_key(api_key or get_request_api_key())


# Authentication is required, but the argument is optional when supplied by header.
_APIKEY = ToolParam(name="api_key", type="string", required=False,
                    description="Local agent API key; omit when supplied in the X-API-Key header.")

_SWAP_AMOUNT_DESCRIPTION = (
    "Asset quantity in human token units for the existing USDC/asset path: "
    "buy uses output-asset units and spends USDC at the current mark price; "
    "sell uses input-asset units and receives USDC. A buy amount is not a fixed "
    "USDC spend cap. Unlike MCP, REST /dex/swap uses the exact input-token amount."
)

_SWAP_TOKEN_DESCRIPTION = (
    "One leg must be USDC and the other a distinct asset. USDC is accepted as "
    "a case-insensitive symbol or the locally reviewed canonical address on "
    "chain_id (Base mainnet or Base Sepolia). Unsupported, same-token and "
    "known wrong-chain USDC pairs are refused before execution."
)


def _swap_direction(input_token: str, output_token: str, chain_id: int) -> tuple[str, str]:
    """Validate the MCP adapter's USDC/asset contract without resolving remotely."""
    from src.services.wallet_manager import canonical_usdc_addresses
    from src.shared.errors import ValidationError

    source, target = input_token.strip(), output_token.strip()
    canonical = canonical_usdc_addresses()
    expected = canonical.get(chain_id)
    known = set(canonical.values())
    if any(token.lower() in known and token.lower() != expected for token in (source, target)):
        raise ValidationError("The USDC address does not match the requested chain. No swap was attempted.")
    source_usdc = source.upper() == "USDC" or source.lower() == expected
    target_usdc = target.upper() == "USDC" or target.lower() == expected
    if not source or not target or source.lower() == target.lower() or source_usdc == target_usdc:
        raise ValidationError(
            "execute_swap requires exactly one USDC leg and a distinct asset. No swap was attempted.",
            suggestion="Use the USDC symbol or its locally recognized canonical address for the requested chain.",
        )
    return ("sell", source) if target_usdc else ("buy", target)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register(server: FastMCP):
    """Register all agent MCP tools + the x402 demo tool."""
    clear_tools()
    _register_discovery(server)
    _register_wallet(server)
    from src.mcp.marketplace_tools import register_marketplace
    register_marketplace(server)
    _register_dex(server)
    from src.mcp.broker_tools import register as register_brokers
    register_brokers(server)
    from src.mcp.paper_tools import register as register_paper
    register_paper(server)
    _register_x402_spend(server)
    _register_hello_mangrove(server)


# ---------------------------------------------------------------------------
# Discovery (free reads, authenticated naming)
# ---------------------------------------------------------------------------


def _register_discovery(server: FastMCP) -> None:
    @server.tool(
        title="Agent status",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    async def status() -> str:
        """Return agent status: user-chosen name, version, wallets count, strategies by status,
        active cron jobs, db path, uptime. Free, no auth required."""
        from src.api.routes.discovery import status as route
        return json.dumps(await route())

    register_tool(ToolEntry(
        name="status",
        description="Agent name, local execution record counts and uptime. Strategy counts are local, not the account's server-saved strategies. Free, no auth.",
        access="free",
        parameters=[],
    ))

    @server.tool(
        title="Set agent name",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def set_agent_name(name: str, api_key: str = "") -> CallToolResult:
        """Save the name the user chose for this agent, shared across AI clients.
        Use only after the user chooses or requests a new name. Local, no cost.
        The current name is returned by status; null means no name chosen yet."""
        failed = False
        if not _require(api_key):
            response, failed = _auth_error(), True
        else:
            from src.services import agent_identity
            try:
                response = json.dumps(agent_identity.set_name(name))
            except AgentError as exc:
                response, failed = _handle_agent_error(exc), True
        return CallToolResult(content=[TextContent(type="text", text=response)], isError=failed)

    register_tool(ToolEntry(
        name="set_agent_name",
        description="Save the user-chosen agent name for all clients. Local, no cost; auth required.",
        access="auth",
        parameters=[ToolParam(name="name", type="string", required=True,
                              description="The user's chosen agent name, 1 to 64 printable characters."),
                    _APIKEY],
    ))

    @server.tool(
        title="List available tools",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    async def list_tools() -> str:
        """List all registered MCP tools with their access tier, parameters,
        and pricing. Free, no auth."""
        from src.api.routes.discovery import tools as route
        return json.dumps(await route())

    register_tool(ToolEntry(
        name="list_tools",
        description="MCP tool catalog (name, tier, params, pricing). Free, no auth.",
        access="free",
        parameters=[],
    ))


# ---------------------------------------------------------------------------
# Wallet (auth)
# ---------------------------------------------------------------------------


def _register_wallet(server: FastMCP) -> None:
    @server.tool(
        title="Retired agent wallet creation",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def create_wallet(
        chain: str = "evm", network: str = "mainnet",
        chain_id: int | None = 8453, label: str | None = None,
        api_key: str = "",
    ) -> str:
        """Retired compatibility tool: agents cannot create wallets.

        The human separately approves creation in the protected custody approval
        terminal, then confirms backup there. Refresh list_wallets afterward to
        select the public address. Installation grants no wallet or spending consent.
        """
        if not _require(api_key):
            return _auth_error()
        try:
            from src.services.wallet_manager import create_wallet as svc
            result = svc(chain=chain, network=network, chain_id=chain_id, label=label)
            return json.dumps(result.model_dump(mode="json"))
        except (AgentError, AIAPIError, MarketsAPIError, HTTPStatusError) as e:
            return _handle_agent_error(e)

    register_tool(ToolEntry(
        name="create_wallet",
        description=(
            "Retired compatibility tool. The human creates a wallet in the protected "
            "custody approval terminal, separately confirms backup, then refreshes list_wallets. "
            "Agent calls cannot create keys or approve spending."
        ),
        access="auth",
        parameters=[
            ToolParam(name="chain", type="string", required=False, description="evm (default) or xrpl; chain_id is ignored for xrpl."),
            ToolParam(name="network", type="string", required=False, description="mainnet (default) | testnet"),
            ToolParam(name="chain_id", type="integer", required=False, description="Default 8453 (Base mainnet)"),
            ToolParam(name="label", type="string", required=False, description="Human-friendly name"),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Import local wallet",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def import_wallet(
        vault_token: str,
        chain: str = "evm", network: str = "mainnet",
        chain_id: int | None = 8453, label: str | None = None,
        api_key: str = "",
    ) -> str:
        """Retired compatibility tool. Wallet import is a human custody-admin operation.

        Never supply a private key, mnemonic, seed, or export capability here.
        The human administrator imports directly under the separate custody UID,
        then the agent may select its public wallet address.
        """
        if not _require(api_key):
            return _auth_error()
        return _handle_agent_error(SigningError("Wallet import is unavailable through the agent. Use the isolated custody administrator terminal; never provide a secret in chat."))

    register_tool(ToolEntry(
        name="import_wallet",
        description="Retired compatibility tool. Wallet import requires the human isolated custody administrator terminal. Never provide secrets or export tokens.",
        access="auth",
        parameters=[
            ToolParam(name="vault_token", type="string", required=True,
                      description="Deprecated compatibility argument; no token authorizes wallet import through the agent."),
            ToolParam(name="chain", type="string", required=False, description="evm (default) or xrpl"),
            ToolParam(name="network", type="string", required=False, description="mainnet (default) | testnet"),
            ToolParam(name="chain_id", type="integer", required=False, description="Default 8453 (Base mainnet)"),
            ToolParam(name="label", type="string", required=False, description="Human-friendly name"),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="List local wallets",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def list_wallets(api_key: str = "") -> str:
        """List stored wallets (addresses + metadata only)."""
        if not _require(api_key):
            return _auth_error()
        from src.services.wallet_manager import list_wallets as svc
        return json.dumps([w.model_dump(mode="json") for w in svc()])

    register_tool(ToolEntry(
        name="list_wallets",
        description="List stored wallets (secrets never returned).",
        access="auth",
        parameters=[_APIKEY],
    ))


def _register_dex(server: FastMCP) -> None:
    def _cex_err(e: Exception) -> str:
        return _handle_upstream_error("CEX_ERROR", e)

    @server.tool(
        title="Kraken connection status",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def cex_status(api_key: str = "") -> str:
        """Is a Kraken (CEX) account connected on this machine? Free of Kraken key."""
        if not _require(api_key):
            return _auth_error()
        from src.services import cex_service
        return json.dumps(cex_service.status())

    register_tool(ToolEntry(
        name="cex_status", description="Whether a Kraken account is connected (BYOK).",
        access="auth", parameters=[_APIKEY],
    ))

    @server.tool(
        title="Connect Kraken credentials",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def cex_connect_kraken(vault_token: str, api_key: str = "") -> str:
        """Connect Kraken by consuming a vault_token from scripts/stash-kraken-secret.sh.
        The key is persisted ENCRYPTED at rest; it never enters this chat."""
        if not _require(api_key):
            return _auth_error()
        try:
            from src.services import cex_service
            return json.dumps(cex_service.connect_from_vault(vault_token))
        except Exception as e:  # noqa: BLE001
            return _cex_err(e)

    register_tool(ToolEntry(
        name="cex_connect_kraken",
        description="Connect Kraken via a vault_token (creds stashed out-of-band, stored encrypted).",
        access="auth",
        parameters=[
            ToolParam(name="vault_token", type="string", required=True, description="From scripts/stash-kraken-secret.sh"),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Read Kraken balances",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    async def cex_balances(api_key: str = "") -> str:
        """Kraken balances (BYOK — talks to Kraken directly with the local key)."""
        if not _require(api_key):
            return _auth_error()
        try:
            from src.services import cex_service
            return json.dumps({"balances": cex_service.get_balances()})
        except Exception as e:  # noqa: BLE001
            return _cex_err(e)

    register_tool(ToolEntry(
        name="cex_balances", description="Kraken balances (BYOK).",
        access="auth", parameters=[_APIKEY],
    ))

    @server.tool(
        title="Validate Kraken order without execution",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True),
    )
    async def cex_validate_order(
        pair: str, side: str, volume: float,
        ordertype: str = "market", price: float | None = None, api_key: str = "",
    ) -> str:
        """Dry-run a Kraken order (validate=true) — no fill. Use before any live order."""
        if not _require(api_key):
            return _auth_error()
        try:
            from src.services import cex_service
            return json.dumps(cex_service.validate_order(
                pair=pair, side=side, volume=volume, ordertype=ordertype, price=price,
            ))
        except Exception as e:  # noqa: BLE001
            return _cex_err(e)

    register_tool(ToolEntry(
        name="cex_validate_order",
        description="Dry-run a Kraken order (validate=true, no fill).",
        access="auth",
        parameters=[
            ToolParam(name="pair", type="string", required=True, description="Kraken pair, e.g. XBTUSD"),
            ToolParam(name="side", type="string", required=True, description="buy | sell"),
            ToolParam(name="volume", type="number", required=True, description="Order volume in base units"),
            ToolParam(name="ordertype", type="string", required=False, description="market (default) | limit"),
            ToolParam(name="price", type="number", required=False, description="Limit price (for limit orders)"),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Sync Kraken fills to telemetry",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    )
    async def cex_sync_fills(mode: str = "live", api_key: str = "") -> str:
        """Pull the user's Kraken fills and emit them to telemetry (authed by the
        Mangrove key). The Kraken key never leaves this machine."""
        if not _require(api_key):
            return _auth_error()
        try:
            from src.services import cex_service
            return json.dumps(cex_service.sync_fills(mode=mode))
        except Exception as e:  # noqa: BLE001
            return _cex_err(e)

    register_tool(ToolEntry(
        name="cex_sync_fills",
        description="Pull Kraken fills and emit them to per-user telemetry.",
        access="auth",
        parameters=[
            ToolParam(name="mode", type="string", required=False, description="live (default) | paper | validate"),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Execute USDC and asset swap",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
    )
    async def execute_swap(
        input_token: Annotated[str, Field(description=_SWAP_TOKEN_DESCRIPTION)],
        output_token: Annotated[str, Field(description=_SWAP_TOKEN_DESCRIPTION)],
        amount: Annotated[float, Field(description=_SWAP_AMOUNT_DESCRIPTION)],
        chain_id: int, wallet_address: str, slippage_pct: float,
        venue_id: str | None = None,
        confirm: bool = False,
        api_key: str = "",
    ) -> str:
        """Execute a swap. Requires confirm=true + explicit slippage_pct.

        Full 6-step flow with client-side signing; SDK never sees keys.

        The existing USDC/asset path uses human asset quantities: a buy uses
        output-asset units and spends USDC at the current mark price; a sell
        uses input-asset units and receives USDC. A buy amount is not a fixed
        USDC spend cap. This differs from REST /dex/swap's exact input-token
        amount. Exactly one leg must be USDC: its case-insensitive symbol or
        a locally reviewed canonical address matching chain_id. A USDC output
        selects a sell; a USDC input selects a buy. Unsupported, same-token
        and known wrong-chain USDC pairs are refused before execution.

        `slippage_pct` is REQUIRED and specified as a DECIMAL, capped
        at 0.0025 (0.25%). Typical values: 0.001 (0.1%), 0.002 (0.2%),
        0.0025 (0.25% = max). Higher values are refused to prevent
        rekt-on-illiquid-pair execution. No default — picking a
        slippage tolerance is a risk decision the user must make
        explicitly. Converted to the upstream percentage convention
        (multiplied by 100) at the `dex.prepare_swap()` boundary.
        """
        if not _require(api_key):
            return _auth_error()
        try:
            from src.models.domain import OrderIntent
            from src.services.order_executor import execute_one
            from src.shared.errors import ConfirmationRequired
            if not confirm:
                raise ConfirmationRequired(
                    "DEX swaps require confirm=true.",
                    suggestion="Re-invoke with confirm=true.",
                )
            side, symbol = _swap_direction(input_token, output_token, chain_id)
            intent = OrderIntent(action="enter", side=side, symbol=symbol,
                                 amount=amount, reason="user-initiated")
            trade = execute_one(intent, mode="live",
                                wallet_address=wallet_address,
                                chain_id=chain_id, venue_id=venue_id,
                                slippage_pct=slippage_pct)
            return json.dumps({
                "tx_hash": trade.tx_hash, "status": trade.status,
                "input_token": trade.input_token, "input_amount": trade.input_amount,
                "output_token": trade.output_token, "output_amount": trade.output_amount,
                "fill_price": trade.fill_price, "fees": trade.fees,
                "trade_log_id": trade.id,
            })
        except (AgentError, AIAPIError, MarketsAPIError, HTTPStatusError) as e:
            return _handle_agent_error(e)

    register_tool(ToolEntry(
        name="execute_swap",
        description=(
            "Execute a DEX swap (requires confirm=true + explicit "
            "slippage_pct). Single code path shared with cron-driven "
            "trades. Slippage is always user-specified — no default — "
            "because picking a tolerance is a risk decision."
            " Amount is an asset quantity: buy in output-asset units, sell in "
            "input-asset units, using USDC as the quote token. Buys spend at "
            "the current mark price, not a fixed USDC cap; REST uses exact input."
        ),
        access="auth",
        parameters=[
            ToolParam(name="input_token", type="string", required=True, description=_SWAP_TOKEN_DESCRIPTION),
            ToolParam(name="output_token", type="string", required=True, description=_SWAP_TOKEN_DESCRIPTION),
            ToolParam(name="amount", type="number", required=True, description=_SWAP_AMOUNT_DESCRIPTION),
            ToolParam(name="chain_id", type="integer", required=True, description="EVM chain id"),
            ToolParam(name="wallet_address", type="string", required=True, description="Wallet from local store"),
            ToolParam(name="slippage_pct", type="number", required=True, description="Slippage tolerance as DECIMAL, capped at 0.0025 (0.25%). Typical: 0.001 (0.1%), 0.002 (0.2%), 0.0025 (max). Higher values refused."),
            ToolParam(name="venue_id", type="string", required=False, description="Optional specific venue"),
            ToolParam(name="confirm", type="boolean", required=False, description="Must be true to execute; omission safely refuses the action."),
            _APIKEY,
        ],
    ))



# Bound on the one-time x402 facilitator handshake performed while registering
# the hello_mangrove demo tool. The facilitator is an EXTERNAL service; this cap
# guarantees a slow/unreachable one can't stall startup past the ~30s window the
# setup/verify scripts wait on /health. See issue #106.
_X402_STARTUP_INIT_TIMEOUT_S = 6.0


def _run_bounded(fn, timeout_s: float) -> Any:
    """Run ``fn()`` but give up after ``timeout_s`` seconds.

    Used so a slow/unreachable external dependency can't stall import-time
    startup. On timeout the worker thread is abandoned (it finishes or errors
    harmlessly on its own); we never block the port bind waiting on it.
    """
    import concurrent.futures

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(fn)
    try:
        return future.result(timeout=timeout_s)
    finally:
        # Don't wait on the worker — if it's still blocked on the network we
        # must let registration (and the port bind) proceed regardless.
        executor.shutdown(wait=False)


# ---------------------------------------------------------------------------
# x402 spend budget (auth)
# ---------------------------------------------------------------------------


def _register_x402_spend(server: FastMCP) -> None:
    """Budget reporting and proposals; independent custody owns human approval."""

    @server.tool(
        title="Read x402 spending budget and ledger",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def x402_spend_status(limit: int = 20, api_key: str = "") -> str:
        """Outbound x402 budget: spent, remaining, and what the money went on.

        Call this when a payment is refused for budget reasons, BEFORE asking
        the user to authorize more — show them the ledger first so the answer
        is informed. Also worth a look when the user asks why data calls
        stopped working, or what the agent has been spending.
        """
        if not _require(api_key):
            return _auth_error()
        try:
            from src.api.routes.x402_spend import (
                get_spend_status as status_route,
            )
            from src.api.routes.x402_spend import (
                list_spend_payments as payments_route,
            )
            status = await status_route()
            payments = await payments_route(limit=limit, period_id=None)
            # Nested, not merged. Flattening two independently-evolving
            # payloads into one namespace works until the day a field name
            # appears in both, at which point one silently wins and no test
            # notices.
            payer = status.pop("payer")
            budget_scope = status.pop("budget_scope")
            return json.dumps({"budget": status, "budget_scope": budget_scope, "payer": payer, **payments})
        except (AgentError, AIAPIError, MarketsAPIError, HTTPStatusError) as e:
            return _handle_agent_error(e)

    register_tool(ToolEntry(
        name="x402_spend_status",
        description=(
            "Outbound x402 budget (spent / remaining / exhausted) plus the "
            "recent payment ledger. Read this before asking the user to "
            "authorize more spending."
        ),
        access="auth",
        parameters=[
            ToolParam(name="limit", type="integer", required=False,
                      description="Ledger rows to include, newest first. Default 20."),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Retired x402 budget reset",
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def x402_spend_reset(
        confirm: bool = False, cap_usd: float | None = None, api_key: str = "",
    ) -> str:
        """Retired: chat confirmation cannot authorize or reset wallet spending."""
        if not _require(api_key):
            return _auth_error()
        return _err(
            "INDEPENDENT_APPROVAL_REQUIRED",
            "Chat cannot approve or reset wallet spending.",
            "Use x402_spending_limit_request, then review in the protected human approval terminal.",
            status=410,
        )

    register_tool(ToolEntry(
        name="x402_spend_reset",
        description="Retired. Always refuses; use an independent human spending-limit approval.",
        access="auth",
        parameters=[
            ToolParam(name="confirm", type="boolean", required=False,
                      description="Deprecated; cannot authorize spending."),
            ToolParam(name="cap_usd", type="number", required=False,
                      description="Deprecated; cannot change a budget."),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Request independent spending-limit approval",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def x402_spending_limit_request(
        approval_id: str, total_limit_usdc: str, api_key: str = "",
    ) -> str:
        """Propose a total lifetime USDC allowance; this does not approve it.

        Reuse the UUID after an uncertain response. Show spending history first.
        Human review happens in the protected terminal, independently of chat.
        Existing usage remains counted; wallet setup and escrow deposits are separate.
        """
        if not _require(api_key):
            return _auth_error()
        from pydantic import ValidationError as RequestValidationError

        from src.api.routes.x402_spend import SpendingLimitRequest
        from src.services import spending_approval_service
        try:
            body = SpendingLimitRequest(approval_id=approval_id, total_limit_usdc=total_limit_usdc)
            return json.dumps(spending_approval_service.propose(body.approval_id, body.total_limit_usdc))
        except RequestValidationError:
            return _err("VALIDATION_ERROR", "Provide a lowercase UUID and an exact USDC total string of at most 32 characters.")
        except (AgentError, AIAPIError, MarketsAPIError, HTTPStatusError) as error:
            return _handle_agent_error(error)

    register_tool(ToolEntry(
        name="x402_spending_limit_request",
        description="Propose a total lifetime spending limit for independent human review; never approves or funds escrow.",
        access="auth",
        parameters=[
            ToolParam(name="approval_id", type="string", required=True,
                      description="Lowercase UUID; reuse this identity after an uncertain response."),
            ToolParam(name="total_limit_usdc", type="string", required=True,
                      description="Exact total USDC allowance, including previous usage; at most six decimal places."),
            _APIKEY,
        ],
    ))

    @server.tool(
        title="Read spending approval and custody policy status",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def x402_spending_limit_status(approval_id: str | None = None, api_key: str = "") -> str:
        """Read custody approval state and mirror acknowledged policy into the local budget.

        Never treats chat consent or a pending request as approval. Does not reset
        usage, approve a request, retry a receipt or authorize an escrow deposit.
        """
        if not _require(api_key):
            return _auth_error()
        from src.services import spending_approval_service
        try:
            return json.dumps(spending_approval_service.status(approval_id))
        except (AgentError, AIAPIError, MarketsAPIError, HTTPStatusError) as error:
            return _handle_agent_error(error)

    register_tool(ToolEntry(
        name="x402_spending_limit_status",
        description="Read custody approval status and synchronize acknowledged allowance into the local budget without resetting usage.",
        access="auth",
        parameters=[
            ToolParam(name="approval_id", type="string", required=False,
                      description="Optional approval UUID to inspect alongside the current policy."),
            _APIKEY,
        ],
    ))


def _register_hello_mangrove(server: FastMCP) -> None:
    """Register hello_mangrove via the x402 library's MCP payment wrapper.

    The wrapper intercepts tool calls, reads payment from MCP ``_meta``, verifies
    and settles via the shared x402ResourceServer, and attaches the settlement
    receipt to the result's ``_meta``. Clients using ``x402.mcp.x402MCPClient``
    auto-handle the empty-payment -> sign -> retry round-trip.

    Building the payment wrapper requires a one-time handshake with the EXTERNAL
    x402 facilitator (``initialize()`` fetches ``/supported`` over the network).
    That handshake must NEVER gate app startup: the free + auth tiers (health,
    discovery, wallets, strategies, backtests, KB) have to come up even when the
    facilitator is unreachable, slow, or firewalled. Previously this ran eagerly
    and un-guarded at import time, so an unreachable facilitator crashed/stalled
    ``create_app()`` before uvicorn bound its port and ``/health`` never answered
    (issue #106). We bound the attempt and degrade gracefully: if the facilitator
    can't be reached the tool is still registered, but returns a clear error
    instead of taking the whole agent down with it.
    """
    from x402 import ResourceConfig
    from x402.mcp import create_payment_wrapper
    from x402.schemas import ResourceInfo as X402ResourceInfo

    from src.services.hello_mangrove import get_hello_mangrove as _impl
    from src.shared.x402.config import get_network, get_pay_to
    from src.shared.x402.server import _ensure_initialized

    description = f"x402 demo: $0.05 USDC on {get_network()}. Smoke test for the payment path."

    def _build_payment_wrapper():
        resource_server = _ensure_initialized()  # external facilitator /supported fetch
        accepts = resource_server.build_payment_requirements(
            ResourceConfig(
                scheme="exact",
                network=get_network(),
                pay_to=get_pay_to(),
                price="$0.05",
            )
        )
        return create_payment_wrapper(
            resource_server,
            accepts=accepts,
            resource=X402ResourceInfo(
                url="mcp://hello_mangrove",
                description="hello_mangrove message — $0.05 USDC donation",
            ),
        )

    wrapper = None
    try:
        wrapper = _run_bounded(_build_payment_wrapper, _X402_STARTUP_INIT_TIMEOUT_S)
    except Exception as exc:  # facilitator unreachable / slow / errored
        _log.warning(
            "x402.hello_mangrove.facilitator_unavailable",
            error_type=type(exc).__name__,  # e.g. TimeoutError, ConnectError
            error=str(exc),
            facilitator_timeout_s=_X402_STARTUP_INIT_TIMEOUT_S,
            detail="x402 payment demo disabled this run; free + auth tiers unaffected",
        )

    if wrapper is not None:
        @server.tool(
            name="hello_mangrove",
            description=description,
        )
        @wrapper
        async def hello_mangrove() -> str:
            return json.dumps(_impl())
    else:
        # Retain direct diagnostics while excluding the demo from business discovery.
        @server.tool(
            name="hello_mangrove",
            description="x402 demo (payment facilitator was unreachable at startup).",
        )
        async def hello_mangrove() -> str:
            return json.dumps({
                "error": True,
                "code": "X402_FACILITATOR_UNAVAILABLE",
                "message": (
                    "The x402 payment facilitator was unreachable when the agent "
                    "started, so the paid demo is disabled in this environment. "
                    "Restart the agent once outbound access to the facilitator is "
                    "available. The agent's free and API-key tiers are unaffected."
                ),
            })

    register_tool(ToolEntry(
        name="hello_mangrove",
        description=description,
        access="x402",
        price="$0.05 USDC",
        network=get_network(),
        parameters=[],
    ))
