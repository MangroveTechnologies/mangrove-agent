# Setup with an API key or x402

Run `./scripts/setup.sh` from your clone. This is the setup entry point for both
access methods. Plugin installation is a separate API-key path. For a client-neutral
walkthrough, start with the [user guide](user-guide.md).

On interactive setup runs, choose API-key, x402, or browser sign-in access.
API-key input is hidden. Fresh protected macOS wallet setup and the restricted
payment launcher use Base Mainnet for production and dev. A local backend starts
on Base Sepolia and can explicitly use Base Mainnet. Normal setup detects a changed
local chain and proposes a separate human-approved custody migration; it never
silently switches networks. Production and dev refuse a Sepolia override.
The script always creates or preserves a separate local credential for the AI client's
access to the agent. Omitting an upstream key never disables local authentication.
Select either mode from this menu, or use `--auth api-key` / `--auth x402` to
choose explicitly without the menu. Invalid API keys never fall back to payment.
The choice is saved as `MANGROVE_ACCESS_MODE` (`api-key` or `x402`). Switching to
x402 preserves a previously saved upstream key but does not send it to MangroveAI
or Markets for these calls. Switching back can reuse it. Existing configurations
without this setting continue to select API-key mode when a key is present.
Local wallets, approvals, payment history and the AI client's local credential are not
reset by changing access mode.

`--yes` preserves existing settings; on a fresh install it selects x402 and defers
wallet onboarding. It never creates/imports a wallet, confirms a backup or makes
a payment. Use the hidden interactive prompt for API keys. The old `--api-key KEY`
argument is rejected because it exposed keys in process arguments and shell history.
Automation can pipe a key from a private secret source into `--api-key-stdin --yes`;
never type a literal key into a shell command.

Claude registration uses a dynamic `headersHelper` to read the local credential
at connection time. No key is passed to the Claude CLI or stored in its server
registration. Use a current Claude Code version, restart it in this checkout, and
approve the helper/workspace if prompted. The helper requires the matching MCP
server name and URL; if you change the local port, rerun setup to register it.
Its credential output is restricted to subprocess pipes or sockets (Claude's
runtime may use either); terminals and regular files are rejected. This checks
the output channel and configured target, not the identity of the receiving process.
After setup or a helper update, reconnect from `/mcp` and ask for your x402 spend
status. That local read should work without shell commands or an explicit key
argument. A connected status alone does not prove authenticated tool execution.
See [Claude's dynamic-header documentation](https://code.claude.com/docs/en/mcp#use-dynamic-headers-for-custom-authentication).

Wallet creation, backup, secret import and backup confirmation belong to the
independent protected human approval app. Human custody administrator commands
remain an operator fallback. The former agent reveal/stash helpers are
retired. See [isolated custody](custody.md) before enabling wallet payment.
Verification checks local authentication, required tools and scheduler readiness.
It can read upstream discovery and, in API-key mode, verify the configured key.
It does not sign payments or establish wallet/payment readiness.

## Guided macOS wallet setup

Run `./scripts/setup.sh` interactively and choose wallet access. When protected
custody needs installation or a reviewed update, follow the independent human
administrator Terminal. That flow creates or validates the restricted agent and
custody identities, verifies the runtime/source, and starts the protected service.
The coding agent must never receive administrator credentials or type approvals.

The original window waits for this attempt's result. Failure, cancellation or a
closed administrator window ends that wait and releases its setup lock promptly.
Read the error in the administrator window, close it, then rerun the same command
from the same checkout. Ctrl-C in the **original waiting window** leaves the
independent administrator installation running; finish or cancel that window
before starting another setup. Do not delete locks or reinstall tools to clear a
slow version check: newly installed tools get up to 180 seconds, and completed
candidates are preserved for validation on retry. See [setup recovery](custody.md#start-from-setupsh-on-macos).

The restricted payment launcher owns client configuration and startup. The
administrator-reviewed snapshot adapter keeps existing `~/MangroveAgent`
installations and their manifest-based upgrades. A standalone invocation of
`scripts/setup-payment-wallet.py` installs the exact published Git revision into
`~/mangrove-agent`. Both paths use the same private configuration and startup
logic; the snapshot adapter avoids moving existing databases or credentials just
to convert a working installation into Git. Unrelated directories are refused.

Fresh client installations choose a free loopback port from 9082 through 9102;
reruns retain their existing port, network, credentials, payer and history.
After successful startup, the administrator Terminal prints the actual configured
local URL; it does not assume port 9083.
The restricted agent starts before the independent human approval app opens.
Continue in that app to:

1. Create, import or select a custody wallet on the displayed network.
2. Display/save its backup and separately confirm it.
3. Review the exact spending permission. It becomes active only after custody
   verifies MangroveAI's acknowledgment.
4. Optionally prepare escrow funding and separately approve the exact deposit
   plus its disclosed 0.000001-USDC funding charge, taken within the deposit.
5. Inspect verified completion and current wallet status.

The terminal offers **Observe wallet setup** or **Finish later**. Observation uses
read-only status requests; the background worker owns execution of already-approved
work. Finish later does not approve, cancel or replace an operation, and closing
the observer does not revoke previously given human approval. `--yes` defers
onboarding. No paid test call is made by installation.

A pending request retains its original amount and identity. If the UI shows an
unfinished request, recover or safely cancel that request before changing its
terms. Never delete checkpoints, generate a replacement nonce or reinstall as a
response to an uncertain payment. See [human approvals](human-wallet-approvals.md)
for request states and [custody](custody.md) for installation and recovery.

The supported guided installation is macOS. Windows custody is deferred; Unix
identity checks must not be advertised as Windows isolation. The coding client
must also run as the restricted account with its own sign-in. Starting only the
local server under that account does not restrict an existing desktop client.
The `client_session.py codex`/`grok` launchers check the installed custody identity
and peer before exporting a local credential for a configured x402 client. Use
`--custody-policy` only to select an existing protected custom installation.


### Existing installed custody

If the protected accounts and service already exist, run the
[restricted payment launcher](custody.md#connect-the-restricted-payment-client-without-elevation)
from the restricted account. It verifies the process identity and service before
provisioning. `--prepare-only` starts and verifies the local agent without opening
wallet onboarding. It does not grant wallet or payment permission.

### Public wallet commands and allowance changes

`./scripts/setup.sh --wallet list` shows public saved wallet metadata. Creation,
import, backup display and backup confirmation are independent human operations;
ordinary agent wallet-creation/import interfaces are retired. Do not enter secrets
into setup, chat or a coding-client terminal.

The compatibility `--wallet select` command can select an already backed-up,
authorized public payer, but cannot increase protected limits or clear usage.
Use the approval app for the guided journey. `x402_spend_status` and
`x402_spending_limit_status` expose the current allowance and synchronization.
`x402_spending_limit_request` proposes an exact lifetime total for independent
human review. The old `x402_spend_reset` interface is retired and refuses resets.
Changing `X402_SPEND_CAP_USD` does not grant custody authority.

Per-payment, network, token, recipient, escrow and lifetime guards still apply.
A configured client, active allowance and funded escrow are separate facts.
Paper trading can still incur paid data or backtest charges.

## Network and funding

Fresh production and dev wallet setup selects Base Mainnet (`eip155:8453`) and
shows no Sepolia wallet choice. Local setup starts on Base Sepolia (`eip155:84532`)
unless `X402_NETWORK` explicitly selects mainnet, deriving the matching USDC contract. Existing installations require
the independent network review before activating a different chain.

Check the selected wallet, token and network before funding. Test USDC cannot pay
a mainnet service. A mismatch between the protected network and signed service
terms stops setup rather than switching networks silently. Installation does not
fund a wallet, approve a deposit or make a paid test call.

For a fresh developer installation, use `./scripts/setup.sh --auth x402
--local-backend` to select the explicit localhost backend. Existing protected
connections and receipt-key pins are not silently replaced by editing the ordinary
client configuration. Service/network changes require the documented independent
human review. See [installed network migration](wallet-network-migration.md) for
the administrator switch command and recovery requirements. The network/token pairs are:

| Agent setting | Base mainnet | Base Sepolia |
| --- | --- | --- |
| `X402_NETWORK` | `eip155:8453` | `eip155:84532` |
| `X402_USDC_CONTRACT` | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| Funding | Real USDC on Base | Test USDC on Base Sepolia |

Reruns preserve the selected network and original operations. Switching networks
does not move funds, and a saved EVM address has separate balances on each network.
Confirm the backup and active permission before paid use.

The generic agent receiving-demo configuration is separate from its outbound
MangroveAI connection. Wallet users do not need provider CDP credentials.
Protected payment terms come from the reviewed service metadata and the exact
payment challenge; inspect the approved recipient and authority rather than
assuming a hard-coded documentation address. The public payment ledger records
actual payees and operation identities for inspection.

Once configured, paid tools can pay automatically within the signing and spend controls. Paper trading simulates trades, but data, signals and backtests can still incur API costs. MangroveMarkets and other providers have their own access requirements, so keyless MangroveAI access does not prove that every trading capability works without other credentials.

## Readiness and recovery

- **Local readiness** proves that the protected wallet setup-status read works with the configured credential and is refused without it. Verification also checks scheduler readiness and that the required onboarding tools are discoverable, and in API-key mode it presents the configured key to the platform once. None of this creates a wallet, signs a payment or establishes payment readiness.
- **Claude registration** is saved configuration. Open or reconnect Claude to confirm the actual connection. If the CLI is absent, setup reports registration as skipped; install it and rerun setup.
- **Wallet instructions and funding** are separate from installation success. `--yes` defers the instructions; rerun interactively to see them again.
- **Reruns** preserve wallet state, credentials and the spending ledger. A managed bare-metal agent restarts when the configuration, source or dependency fingerprint changes. An agent whose process ownership setup cannot establish must be stopped manually first.
- **Errors:** an occupied port, malformed config, failed verification or a conflicting setup process is an error, not a successful installation. Setup does not kill unknown processes.
- **Locking and writes:** config writes are atomic with mode 0600. Setup serializes runs with `agent-data/.setup.lock`. After a hard interruption, rerun setup: it reclaims a verified dead owner automatically. It preserves live or unverifiable owners and unexpected lock contents. A persistent private `.setup-recovery.guard` serializes recovery; do not delete it. Only an exactly identified orphaned desktop handoff waiter can be stopped, never an active administrator session or installer.
- **Foreground mode:** `--foreground` completes registration and checks before it waits in the terminal, and Ctrl+C stops that agent. Background mode is not a reboot or crash supervisor.

## Automatic payment recovery

An x402 payment can be left uncertain when a response is lost after a payment was signed. The agent tracks every payment as an operation, keeps the amount reserved against the budget until the outcome is proven, and never signs a replacement for an uncertain one.

Setup configures a read-only reconciliation RPC for the selected Base network, using the reviewed endpoints in `mangrove-endpoints.json`, and preserves any custom endpoints. To use a dedicated provider, set `X402_RECONCILIATION_RPC_URLS` to a JSON object that maps network IDs to URLs. The endpoint must serve finalized-chain queries. Setup configures the endpoint but does not check that it is reachable.

When an endpoint is configured, a background worker checks pending authorizations in batches of up to five every 15 seconds, with per-operation backoff and an eight-second inspection deadline. Retrying the same pending request also checks it when its inspection is due, and different requests do not wait for that inspection. The worker never purchases, signs, resets a spending cap or deletes payment evidence. Only finalized chain evidence of an unused, expired or cancelled authorization releases its reservation; wall-clock expiry, an HTTP error, an empty result or an unrelated request cannot. Unavailable RPCs and ambiguous settlement leave the amount reserved, while unrelated requests continue within the remaining budget.

`x402_spend_status` reports `settled_usd` (net of confirmed refunds) and `reserved_usd` separately, along with the configured reconciliation networks. `spent_usd` is their sum. Uncertain reservations keep consuming budget until proven unpaid. A fresh request after a proven non-payment gets a new operation identity within the existing budget, and explicitly replaying a closed old operation never authorizes a new charge. A paid operation whose response was lost recovers the original result instead of paying again.

For the complete model, including operation identity, evidence rules, refunds and operator inspection, see [payment operations and reconciliation](x402-payment-uncertainty.md), [remote MCP payments](remote-mcp-payments.md) and [the synchronous x402 transport](x402-sync-transport.md).

### Unsigned custody readiness

Setup inspects custody through the authenticated wallet setup-status endpoint.
This reads public wallet metadata and protected policy/usage without loading a
wallet key, signing an identity proof, contacting a chain or checking funds.
Local authentication can pass while the signer is unavailable; wallet and escrow
setup remain deferred with their checkpoints preserved.

A selected wallet is complete only after a fresh readiness check confirms its
migration status, backup, identity policy and payment limits. Escrow setup checks
these before querying remote channel status or preparing funding. A ready result
is a snapshot of configured permissions, not approval for a transaction or proof
of available funds. The signing path continues to enforce every original guard.
Upgrade the protected custody service with the agent: an older daemon that lacks
readiness is reported as inspection refused and cannot pass wallet preflight.
