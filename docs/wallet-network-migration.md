# Switching the installed wallet network

Base Mainnet (`8453`) and Base Sepolia (`84532`) use the same OS accounts but
different protected profiles. Switching does not move money, copy keys, relabel
a wallet, reset an allowance, or approve a payment. Each profile retains its own
wallets, signing journal, approvals, escrow history and agent workspace. Returning
to a network restores that profile, including prior usage.

The app labels balances with the protected network. Unknown balances remain
**Not verified**, never an assumed zero. A Sepolia wallet holding 9 test USDC says
nothing about its mainnet balance. A new mainnet profile initially has no wallet;
create or import one privately in the human UI and refresh its balance.

## Preconditions

Install a reviewed release containing `scripts/custody-network.py` first. Ordinary
setup compares the local network configuration with the protected profile and
proposes an explicit, human-approved migration when they differ. Editing a config
alone does not switch a running wallet. Uncommitted development builds
use the existing `wallet-local-update.py` packaging/install flow. Never elevate a
mutable checkout script.

Configure/start the backend with `V402_NETWORK` and `X402_BATCH_RPC_URL` matching
the target chain. The migration fetches fresh signed service metadata from the
existing protected URL and verifies the existing receipt pin and exact chain.
It cannot rotate the pin, change the destination, or silently accept changed
terms for an existing profile.

Production and dev (`X402_MANGROVE_ENVIRONMENT=prod` or `dev`) permit only Base
Mainnet. A `local` service starts on Base Sepolia (`eip155:84532`); for local
mainnet testing, set `X402_NETWORK` to `eip155:8453`;
set the backend's `V402_NETWORK` to the same value. The protected service
environment and destination cannot be changed by this migration. Production
and dev independently reject testnet payments even if a client changes its configuration.

Switching from Sepolia to Mainnet pauses the complete Sepolia profile after the
daemon stops and releases its state lock. Testnet balances, stale accounting,
pending approvals, audit delivery and unresolved escrow remain in that profile;
they do not block the independently stored mainnet profile. No record is marked
settled, cancelled or reconciled by this switch. The registry records that the
paused profile needs reconciliation when resumed. Target databases and key paths
must be separate, including for an existing saved mainnet profile.

Leaving an active mainnet profile still requires resolving its pending approvals,
audit delivery, funding plans and outstanding escrow first. Returning to Sepolia
requires an explicit local installation and a matching Sepolia backend.
Recovery resumes from the original records; never clear usage, delete state or
replace an uncertain deposit. The inactive profile's custody worker is paused.

## Normal setup

After installing the updated software, run normal setup without sudo in the
enrolled human's Terminal. For your local backend:

```bash
./scripts/setup.sh --auth x402 --local-backend
```

Setup opens the independent administrator window and identifies which Mac
password is required. Review the networks/backend and type `SWITCH TO MAINNET`
to authorize the switch. Production users omit `--local-backend` and use mainnet.
Mainnet uses real funds. Wallet creation, spending and deposits remain separately
approved. For a local installation, to return, configure/start the
backend and agent on Sepolia, rerun setup, and confirm `SWITCH TO SEPOLIA`.

Setup selects the matching protected profile's restricted workspace. New profiles
use `MangroveAgent-mainnet` or `MangroveAgent-sepolia` under the existing agent
account; the original workspace remains intact. Credentials and private state are
not copied between profiles. An existing workspace with the wrong network is
refused rather than overwritten.

## Recovery and acceptance

Migration stops custody, takes its daemon lock, checks the applicable pause policy and writes
a durable journal before configuration changes. Partial publication blocks daemon
startup. Desktop/setup readers refuse a pending migration. Software updates and
network changes share an installation lock.

After interruption, rerun the same network command. Recovery completes the approved
transition without restoring any database snapshot. The journal is removed only
after the target service passes public readiness. Never remove it manually.

Tests cover metadata mismatches, interrupted publication, retained profile state,
pending work and network-specific token balance reads. They do not establish live
mainnet settlement or native administrator installation acceptance.
