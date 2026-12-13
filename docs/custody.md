# Isolated wallet custody

Wallet creation and signing use a separate OS identity. The agent holds public
wallet metadata and calls a Unix-domain socket. Its `API_KEYS` credentials do not
authorize export, import, or backup confirmation. `MANGROVE_API_KEY` remains a
separate credential for outbound managed-service requests and grants no local
custody authority. Setting `AUTH_ENABLED=false` refuses privileged local access.
Paper trading and managed-service API-key access do not require custody.

Both old reveal endpoints, secret stash, wallet import, and backup confirmation
return HTTP 410. The compatibility `import_wallet` MCP tool refuses the operation.
Creation returns an empty deprecated `vault_token` and TTL zero, rather than an
export capability. The old agent-side stash/reveal/confirm helpers refuse without
collecting a secret or calling an export endpoint.

## Required operating-system boundary

The custody process runs as a dedicated non-root UID, distinct from the agent
and every general coding client. Its state directory is owned by that UID with
mode 0700. The installation, Python runtime, importable dependencies, service
definition and policy must be root owned and unwritable by the agent. Startup
checks those ownership and permission requirements, rejects extended ACL grants
that mode bits alone would miss, uses Python `-I`, rejects
Linux capabilities, and authenticates the peer UID of each socket connection.
The client independently verifies the socket's owner and server peer UID.
Framing rejects duplicate JSON keys, oversized messages and slow clients that
exceed the total receive deadline.

The agent must have no sudo/root privileges, Docker or other host-container
control, debugging access to custody, or ability to modify its launcher,
environment, policy or dependencies. A client running under an administrator's
unrestricted desktop identity does not meet this requirement. A separate process
under that same identity, a bearer key beside its config, and an agent-controlled
container do not provide the boundary. Host root and a compromised host kernel
remain trusted. A host administrator must verify privilege paths; checking group
membership alone cannot establish their absence.

Linux and macOS have supported peer-identity implementations. Other operating
systems fail closed. macOS deployments need a root-managed Python 3.11+ runtime;
a user-owned Homebrew interpreter fails the ownership checks. macOS installer
defaults are `/Library/MangroveCustody/{app,configuration,state,run}`; Linux
defaults use `/opt`, `/etc`, `/var/lib` and `/run`. Use real protected paths
rather than `/var` symlinks on macOS. Native
macOS ownership and service behavior require deployment acceptance on that host;
Linux acceptance does not establish macOS enforcement. No default installation
silently enables local in-process signing.

## Administrator installation

### Guided fresh installation on macOS

The maintained macOS entry point is `scripts/setup-custody-macos.py` in this
repository. Run it from the reviewed checkout in a human administrator terminal.
Keep that terminal outside the coding client. Do not grant a coding app macOS
administration permission, authenticate administrator operations in its
integrated terminal, or give it an administrator password. Installing the service
does not remove the privileges of an already-running coding client.
It checks prerequisites, creates a non-login `_mangrove_custody` role account
when missing, invokes the locked-dependency installer, installs and starts the
launchd service, and verifies that the restricted agent UID can list public
wallet metadata while the administrator's ordinary UID is rejected. It never
creates/imports/migrates a wallet, reads a backup, or grants signing authority.

First create a **standard**, non-administrator `mangrove-agent` login using macOS
Users & Groups, or the following command. Enter passwords only at the hidden
terminal prompts, never as command arguments or in chat:

```bash
sudo /usr/sbin/sysadminctl -addUser mangrove-agent -fullName "Mangrove Agent" -shell /bin/zsh -password -
```

Use the installed Python.org framework executable, for example Python 3.12:

```bash
/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 -I scripts/setup-custody-macos.py check --python /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 --protect-python-framework
sudo /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 -I scripts/setup-custody-macos.py install --python /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12 --protect-python-framework
```

`check` is read-only. `--protect-python-framework` explicitly permits `install`
to make that shared Python framework version root-owned and remove group/other
write access, including from its `Versions` parent. Other Python versions are
not changed. Omit the flag when the runtime is already protected. External
symlinks, extended ACLs, non-framework runtimes and unsafe ancestors are refused;
this tool does not download or select a Python runtime for the administrator.
Use `--agent-user` and `--custody-user` for existing custom accounts.

This entry point is for a fresh installation. Existing destination paths or a
service definition cause a refusal, preserving private state. If installation
is interrupted, inspect the partial state before repair; rerunning is not an
upgrade or rollback operation. Recoverable lifecycle work is tracked in
[issue #280](https://github.com/MangroveTechnologies/mangrove-agent/issues/280).

After the installation check passes, run **both** the coding client and payment
agent as the restricted login, configure the public socket/UID printed by the
installer, and complete the independent migration/backup/signing-policy steps
below. A service installation check is not funded-payment acceptance or proof
that an existing desktop client's privileges have been removed.

### Connect the restricted payment client without elevation

The service installation and the ordinary payment-agent installation are separate.
Use a checkout owned by the restricted agent user, with its own configuration and
database. Do not copy the administrator checkout's credentials, wallet database,
master key, or recovery checkpoint into it. Existing legacy wallets remain in the
original installation until the independent migration below is complete.

A separate macOS desktop login is one option. A human can also open a login shell
for the standard account with `su - mangrove-agent`, entering that account's
password privately, then launch both the agent and CLI coding client from that
shell. This does not change an already-open desktop coding client's identity.
Never use administrator elevation to launch the coding client. Group checks are
only one part of the host privilege review described above.

In the restricted user's checkout, configure the existing setup flow, connect
the installed service, and start the ordinary agent. This example reserves 9082
for the new instance; keep another running instance on its existing port:

```bash
python3 scripts/setup_support.py configure --auth x402 --yes --url http://127.0.0.1:9082
python3 scripts/connect-custody.py --policy /Library/MangroveCustody/configuration/policy.json
BARE_PORT=9082 ./scripts/setup.sh --auth x402 --yes --no-mcp --skip-tour
```

The first command uses the standard setup configuration logic and generates local
authentication without printing credentials. The connector requires the actual
caller to match the protected policy's agent UID, verifies the root-owned policy
and real socket peer, and lists public wallet metadata before writing only
`CUSTODY_SOCKET` and `CUSTODY_UID`. It refuses another identity, a different saved
custody service, a non-x402 access mode, unsafe file permissions, and an
unavailable/refusing service. Add `--check` to inspect without changing config.
It never runs administrator commands or modifies custody policy, accounts,
software, wallets, or spending authority.

`--yes` defers wallet onboarding and payments; it does not approve either.
Inspect the displayed payment network before continuing. For Codex CLI, use
`.venv/bin/python3 scripts/client_session.py codex` from that same restricted
shell, with the client's own sign-in. Do not copy another user's client auth
files. The next wallet operation and eventual paid request remain separate,
explicit actions after backup and protected spending-policy approval.

### Manual installation on Linux or macOS

Create a restricted agent OS user and a separate non-login custody OS user using
the host's account-management tools. Run the coding client and agent service as
the restricted agent user. Keep administrator authentication outside that client.
Then run the installer from a reviewed source checkout as host administrator:

```bash
sudo python3 scripts/install-custody.py --custody-user mangrove-custody --agent-user mangrove-agent
```

On Linux, this installs into `/opt/mangrove-custody`, creates private state at
`/var/lib/mangrove-custody`, a read-only-to-agent socket directory at
`/run/mangrove-custody`, and root-owned configuration at `/etc/mangrove-custody`.
Existing paths are rejected rather than overwritten. It installs the locked
dependencies from `server/requirements-custody.lock` with
`pip --require-hashes --only-binary :all:`: only wheels whose SHA-256 is listed
in the reviewed lock install, and no source distribution is built, so no build
dependency is fetched without a hash. The lock holds only the custody runtime:
the distributions custody code imports directly, listed in
`scripts/hash_custody_lock.py`, and their dependencies, at the versions pinned in
`server/requirements.lock`. The agent's HTTP server (`uvicorn`), MCP, scheduler,
Solana and test dependencies are not installed into custody. `scripts/hash_custody_lock.py`
regenerates the file from those pins, each release's PyPI dependency metadata
and the wheel hashes PyPI publishes; CI regenerates it with `--verify` and fails
on any difference. It also generates service definitions, but starts no service and grants
no spending authority. Choose protected platform-specific paths with
`--destination`, `--state-dir`, `--socket-dir` and `--config-home` when needed.
Do not put writable agent state inside the immutable installation.

Review the generated policy and sibling `config/custody-config.json`. The latter
selects reviewed service origins/network for narrow identity proofs; it contains
no inbound HTTP server or usable export credential. The installer explicitly
pins `X402_MANGROVE_ENVIRONMENT` to the reviewed catalog default for a local
installation (currently `prod`); the private runtime label `custody` is not a
service environment. The protected administrator may choose another reviewed
environment and origin for their deployment. This lookup does not make a network
request. Do not copy the ordinary
agent's credentials into it. Its database/master-key paths must point into the
private custody state directory.

On Linux, install the generated service definition and start it:

```bash
sudo install -o root -g root -m 0644 /etc/mangrove-custody/mangrove-custody.service /etc/systemd/system/mangrove-custody.service
sudo systemctl daemon-reload
sudo systemctl enable --now mangrove-custody
```

On macOS, install the generated `io.mangrove.custody.plist` into
`/Library/LaunchDaemons` as root:wheel, mode 0644, then use
`sudo launchctl bootstrap system /Library/LaunchDaemons/io.mangrove.custody.plist`.
Service managers supply the protected launch environment. Do not let an agent
launch custody with caller-controlled loader variables such as `LD_PRELOAD` or
`DYLD_INSERT_LIBRARIES`. Python isolation alone does not neutralize the dynamic
loader before interpreter startup.

Set the ordinary agent's JSON configuration to the generated public socket path
and numeric custody UID:

```json
{"CUSTODY_SOCKET":"/run/mangrove-custody/agent.sock","CUSTODY_UID":10002}
```

Use the actual generated UID. Restart the ordinary agent and list wallets. Its
SQLite journal receives metadata-only `external-custody` rows to retain allocation
foreign keys. It stores no wallet ciphertext. Wallet listings report
`custody_status`: `isolated` when custody can sign, `migration_required` for a
legacy wallet whose key is still agent ciphertext (not yet migrated, or migrated
but not yet retired), and `custody_unconfigured` when the agent has no custody
socket. The free `status` tool and `GET /api/v1/agent/status` carry a `custody`
block with `configured`, `migration_required_wallets`,
`unsignable_live_allocations` and `action_required`.

### Upgrading an existing installation

Legacy agent-held wallets cannot sign after this upgrade, including protective
exits on open live positions. Until custody is installed and each wallet is
migrated, retired and its backup confirmed again, the agent refuses live
promotion, live entries and exits, and x402 payments from those wallets with a
`migration_required` or "custody is not configured" error that names this
guide. Before upgrading, flatten live DEX positions or plan to complete the
migration below promptly, and check the `custody` block of `status` afterwards.

## Human backup and import

The human administrator runs these commands in a private terminal outside any
agent-controlled PTY or terminal recorder. The OS privilege transition is the
authorization boundary. A terminal check or typed confirmation by itself cannot
identify a human or prevent recording.

For a Linux installation using the default paths and account name, replace
`WALLET_ADDRESS` with the selected public address:

```bash
sudo -u mangrove-custody /opt/mangrove-custody/.venv/bin/python -I /opt/mangrove-custody/scripts/custody-service.py admin --config /etc/mangrove-custody/policy.json backup WALLET_ADDRESS
sudo -u mangrove-custody /opt/mangrove-custody/.venv/bin/python -I /opt/mangrove-custody/scripts/custody-service.py admin --config /etc/mangrove-custody/policy.json confirm-backup WALLET_ADDRESS
sudo -u mangrove-custody /opt/mangrove-custody/.venv/bin/python -I /opt/mangrove-custody/scripts/custody-service.py admin --config /etc/mangrove-custody/policy.json import --chain evm --network testnet --chain-id 84532
```

For macOS with the guided installer's paths and `_mangrove_custody` account:

```bash
sudo -u _mangrove_custody /Library/MangroveCustody/app/.venv/bin/python -I /Library/MangroveCustody/app/scripts/custody-service.py admin --config /Library/MangroveCustody/configuration/policy.json backup WALLET_ADDRESS
sudo -u _mangrove_custody /Library/MangroveCustody/app/.venv/bin/python -I /Library/MangroveCustody/app/scripts/custody-service.py admin --config /Library/MangroveCustody/configuration/policy.json confirm-backup WALLET_ADDRESS
sudo -u _mangrove_custody /Library/MangroveCustody/app/.venv/bin/python -I /Library/MangroveCustody/app/scripts/custody-service.py admin --config /Library/MangroveCustody/configuration/policy.json import --chain evm --network testnet --chain-id 84532
```

These commands require the administrator installation above. If its interpreter,
launcher, policy, or account does not exist, complete installation first; running
the repository's script with an ordinary Python interpreter does not install custody.
For custom installation paths or account names, use the administrator's actual
installed values. `POLICY` in older setup output was a placeholder, not a filename.

Setup checks the running agent's custody status before wallet selection or
recovery. Agent wallet creation now refuses: use the separately enrolled human
approval terminal documented in [human approvals](human-wallet-approvals.md),
then return to setup to select the public address. If custody is unconfigured, it preserves existing wallets and setup
checkpoints and defers wallet setup without a mutation. A saved wallet marked
`migration_required` must complete migration and legacy retirement before backup
or payer selection; an old backup flag alone does not make it signable. An EVM
address may be used on either Base network, but its balances and custody permissions
are network-specific. A saved address is not evidence that an uncertain creation
request produced that wallet.

Backup deliberately displays the selected secret after confirmation. Save it in
an independent secure backup, clear terminal scrollback, then confirm. Import
reads hidden input directly in the custody process and returns only the address;
XRPL family seeds use `--chain xrpl`. No secret, import handoff or export token is
passed through the ordinary agent, HTTP, MCP, process arguments or environment.
Software custody requires the human to protect these backups; these keys are
exportable by that separately authorized human, unlike non-exportable hardware
keys. Python strings cannot be reliably erased from a running process.

## Independent signing policy

The root-owned `policy.json` denies signing by default. A human administrator
must authorize each wallet and destination independently of agent request fields.
Changing ordinary app config, `confirm=true`, an intent's claimed amount, or the
agent's x402 budget cannot widen custody policy. Restart custody after reviewing
and changing this file; an exact retry is bound to the policy version under which
it was signed and cannot release a cached signature after policy changes.

Each `swap_rules` entry specifies `wallet_address`, `chain_id`, `input_token`,
`output_token`, `router`, `allowed_executors`, `max_amount`, `lifetime_amount`,
`min_rate_numerator`, `min_rate_denominator`, `max_routing_fee_bps`, `max_gas`,
`max_fee_per_gas`, `max_total_fee_wei`, `lifetime_total_fee_wei`, and `max_native_value`. Token amounts and
rate ratios use atomic on-chain units. The floor means
`minimum_output * denominator >= input_amount * numerator`; select it from an
independently reviewed minimum acceptable exchange rate. An arbitrary quote
returned to the agent cannot lower this floor. A missing executor whitelist or
routing fee authorization refuses that swap. The routing-fee field bounds the
reviewed quote allowance; it is not a measurement of fees hidden in opaque
executor data. The independently approved output floor remains mandatory.

Approval signatures target the expected token, exact finite amount, approved
router and zero native value. Swap signatures decode canonical 1inch V5/V6
generic `swap` calldata and bind chain, wallet, assets, input, minimum output and
recipient to the immutable intent. Unknown or optimized selectors are refused;
pool-path decoding needs separately verified support. The supported chain set
does not include Base Sepolia router transactions because no canonical deployment
was established there. Testnet wallet creation, identity and USDC x402 signing
remain supported. Fee/gas bounds are checked against both the validator's static
ceilings and the independent policy. Approval and swap lifetime input budgets
are separate counters; maximum gas costs also consume a shared per-wallet/chain lifetime fee budget before signing. A finite allowance remains usable on chain until consumed
or revoked. Policy changes cannot revoke signatures or token approvals already
released.

The `x402` rule specifies `wallet_address`, `chain_id`, `payees`,
`max_payment_micro_usd`, `lifetime_micro_usd`, and `max_validity_seconds`. It
accepts only the guarded deployed USDC EIP-3009 structure, current short validity
windows and explicitly approved recipients. The custody cap is separate from
the agent's reporting-period budget. Resetting that ordinary budget does not
reset protected custody usage. Custody has no remote budget-reset operation.

SIWX requires `siwx_origins`, `identity_chains`, and `identity_wallets`, and still
passes the fixed EIP-4361 proof validator. Marketplace proofs require a recent
exact human approval of the complete challenge, wallet, identity, audience,
operation and arguments. Save the public proof request as JSON, have the human
review it, and run `admin ... approve-marketplace REQUEST.json` in the independent
terminal. Approval lasts ten minutes and authorizes that exact proof only.

Every signing request claims protected usage/nonce state before cryptographic
signing and delivery. Deterministic missing-wallet, backup and argument failures
occur before reservation. A signing exception, or a crash between reservation
and storing the signature, means no signature left custody: the reservation is
refunded and its nonce is free for the next request. At startup the daemon takes
an exclusive lock on its state directory, refuses to start if another daemon
holds it, and then refunds every reservation that has no stored signature, so a
crash cannot hold budget for a nonce that is never retried. On shutdown it
ignores further SIGTERM and SIGINT, lets a request that is already signing
finish journaling, starts no further request, and only then releases the lock,
so a successor never refunds a signature that is about to be returned. Use
SIGKILL only if a stuck shutdown must be forced. A stored signature
was returned only after it was journaled, so stored signatures stay counted.
Exact successful retries return the stored signature without signing or
spending twice; after a policy change, the cached request must pass the current
policy before it is returned.

The daemon reads each client's request in its own thread, with a ten-second read
deadline and at most eight clients at once; a ninth client receives a busy
refusal. Policy checks and signing run one request at a time, so a silent or
slow client cannot block other clients.

A transaction that was signed but never mined (a broadcast failure, an RPC
rejection or a mempool drop) does not strand its nonce. A different transaction
for the same wallet, chain and nonce, such as a re-quoted swap, a gas-bumped
replacement or a protective exit, is signed when it passes the swap policy on
its own. Only one transaction per sender nonce can be included on chain, so the
nonce is charged per budget scope at the largest amount signed there: a
replacement pays only its excess over that amount, and every charge is checked
against the lifetime caps. The custody service does not query the chain; a
replacement for an already mined nonce cannot be included and costs nothing
beyond its charge. For x402, SIWX and marketplace proofs, a different request at
a nonce that already released a signature is refused. The protected
SQLite journal records operation, request digest, policy digest and outcome,
without plaintext secrets or export tokens. Cached signatures are spendable
material and remain inside private custody state. This journal is protected
against the agent UID, not against custody/host-administrator compromise.

## Existing wallet recovery and migration

Do not delete an existing master key, database or backup to install custody. A
human administrator first stops the old agent and preserves a coherent SQLite
snapshot, including checkpointed WAL contents. Transfer a snapshot and its
original Fernet master key into custody-owned mode-0600 files inside protected
custody state. For OS-keychain installs the human must obtain the original key
through their existing recovery process; the migration does not guess a key or
read the user's keychain. Keep the snapshot outside the agent's readable paths.

Run the human command against those protected copies:

```bash
sudo -u mangrove-custody /opt/mangrove-custody/.venv/bin/python -I /opt/mangrove-custody/scripts/custody-service.py admin --config /etc/mangrove-custody/policy.json migrate --legacy-db /var/lib/mangrove-custody/legacy.db --legacy-master-key /var/lib/mangrove-custody/legacy.key
```

Migration validates every decrypted wallet identity, reencrypts with the custody
master key, preserves metadata, commits atomically, and writes
a private receipt containing addresses and hashes of original ciphertext. Rows
already marked `external-custody` hold no agent ciphertext; migration skips
them, prints `Skipped ADDRESS: already_external_custody` for each, and lists
them in the receipt. A skipped row whose address is not a well-formed address
for its chain is reported as `invalid_address` with control characters escaped,
never printed raw. Any other unexpected encryption method stops the migration
before a wallet is written. A
same-snapshot retry verifies already migrated identities and resumes receipt
creation without overwriting them. Backup confirmations are not carried over,
because ordinary agent authority could set the legacy flag: verify each wallet's
backup with `admin ... backup ADDRESS`, then run `admin ... confirm-backup ADDRESS`.
Until then the wallet cannot sign. Verify address listing and human backup from
custody before retiring the original active database. Funds and approved network
limits are never inferred or automatically authorized from legacy balances.

With the old agent still stopped, the independent root administrator moves its
coherent active database into a private protected root/custody-owned staging
directory. Its former agent-readable path must no longer contain the wallet
ciphertext. Preserve any needed journal/WAL data while staging; do not finalize
an incoherent copy. The finalizer refuses a database under agent-writable
ancestors or a symlink. Finalize this protected staged database:

```bash
sudo python3 /opt/mangrove-custody/scripts/custody-retire-legacy.py --legacy-db /var/lib/mangrove-custody/retiring-agent.db --receipt /var/lib/mangrove-custody/migration-receipt.json --custody-uid 10002
```

The finalizer reads the private receipt through a verified file descriptor under
protected ancestors, compares every active original wallet ciphertext hash,
replaces only wallet ciphertext with metadata markers, and performs secure-delete,
checkpoint and vacuum operations. It preserves the shared original master key
because OAuth/venue credentials may still depend on it. Restore the resulting metadata-only database to the original agent state path
with its restricted agent ownership, using host-administrator file tools that
do not follow an agent-controlled destination with elevated write authority.
Configure the socket, restart the agent and verify metadata and constrained
signing before considering that active installation migrated.

Review and relocate old database copies, old master-key backups, OS/filesystem
snapshots and prior transcripts separately. Rewriting the active database cannot
prove historical copies erased. Migration does not recover trust in a key that
another party already copied, revoke existing authorizations or remove installed
EIP-7702 delegation. Treat a known compromised identity separately and do not
fund it merely because this software was installed.

## Verification

The acceptance harness builds an immutable installation, starts real custody and
HTTP/MCP processes under different Linux users, and generates disposable unfunded
wallets. It verifies signatures by recovering their public addresses. It exercises
export denials, protected files, captured terminals, malformed requests, policy
limits, restarts, expiry, and migration of a synthetic legacy database. The runtime
container has no network access or host mounts:

```bash
docker build -f scripts/custody-security.Dockerfile -t mangrove-custody-security .
docker run --rm --network none mangrove-custody-security
```

CI runs this harness separately from the Python test suite. On macOS, run
`python -m pytest server/tests/unit/test_custody_acl.py` to exercise real extended
ACL grants on disposable files. These checks do not establish launchd deployment,
the privileges of an existing host account, or successful funded chain execution.
Validate those properties on the intended installation before funding it.

Client-hook acceptance is separate from custody acceptance. Verify the actual
client has loaded and trusted the hooks, then test with invalid all-zero key-shaped
sentinels. Inspect the client output and retained telemetry without supplying a real
wallet secret. A blocked prompt or post-tool decision cannot erase content a host
already recorded. See [client hook support](clients.md#wallet-boundary-and-hook-support).

## Remote client recovery journal initialization

The remote custody client needs its own local encryption key for durable payment
journals. This is separate from custody's wallet signing keys. After database
migrations and before workers start, the agent initializes this key only for a
new store with no existing encrypted or unknown adjacent state. Concurrent
startups serialize through SQLite and publish the key without overwriting one.

Migration 026 retains initialization history even when the journals are empty.
A missing key after initialization, existing ciphertext without its key,
unknown state, or symlinked storage stops startup; it never authorizes a
replacement key. Restore the original recovery material. Existing keys and
ciphertext are preserved. Payment preflight and decryption remain read-only.

Known setup logs, PID/fingerprint files, the PID-only setup lock, the empty private
user-owned recovery guard (regular file with a single hard link), and persisted
APScheduler job definitions do not prevent first initialization. They do not
exempt other encrypted data or unknown files. Unconfigured clients and the
custody process itself do not run this initialization path. It creates no wallet,
signature, spending approval, deposit, or payment.

## Bounded receipt and accounting transport

`src.custody.receipt_transport` supplies the approval, audit, and accounting
callers. The transport itself grants no authority; the callers enforce independent
human approval, signed acknowledgments, and wallet/channel accounting scope.
Callers remain responsible for protected destination selection, signing, and
verification of receipt signatures and scope before using any response.

The helper runs with isolated Python, a minimal environment, closed inherited
file descriptors, and a fixed script path. Request data travels over stdin,
not command-line arguments. It imports no wallet or application configuration.
The parent enforces an absolute deadline (at most 30 seconds), kills and reaps
a timed-out helper, and closes its pipes. Inactivity timeouts alone would not
bound slow DNS, headers, or a continuously trickling response.

POST requests and responses are limited to 16 KiB. Accounting GET is restricted
to `/api/v1/x402/channel-status` with one exact challenge and a bounded SIWX
header; its response limit is 440 KiB. HTTPS is required except on loopback.
Redirects, environment proxies, encoded responses, and oversized bodies are
not accepted as a way to continue a request. Non-success responses are returned
to the caller for signature verification; an HTTP status alone is not approval.

## Public refusal diagnostics

Signing refusals return an allowlisted `CUSTODY_*` reason and, when the request
can be encoded, a SHA-256 diagnostic ID. For requests that reach the signing
policy, this ID matches the protected audit record. The response never contains
the request arguments or internal exception text.
The client displays only fixed local messages and validates the diagnostic ID;
unknown codes retain the generic signing-error response. Peer authentication
still precedes request processing, and unauthorized peers receive no diagnostic.

The protected audit database adds a nullable `reason_code` column on startup.
Existing audit entries and financial journals are retained. A refusal records
its public code after transaction rollback, preserving released signatures,
reservations, nonce protection and spending limits.
These diagnostics do not grant approval or enable additional RPC operations.

## Reviewed USDC bindings

Custody's fixed USDC chain/token bindings live in `src.custody.usdc`, independently
of application configuration. Batch validation uses that module directly; the
existing `wallet_manager.canonical_usdc_addresses()` interface remains available
and returns a copy of the same reviewed mapping. Only Base mainnet (8453) and
Base Sepolia (84532) are included. Configuration cannot add a chain or substitute
a token, and a token from the wrong chain is still refused. This refactor does
not change signing, approval, network-selection or spending behavior.

## Signed public audit contract

`src.custody.audit_protocol` defines the shared public event format used by the
custody client and backend. It validates exact envelope fields, canonical IDs,
allowed action/outcome pairs, bounded public details, the intended service
origin, device/public-key binding, and an Ed25519 signature over a versioned
domain. Unknown fields, including secret-bearing details, are refused even
when the envelope has a valid device signature.

A device signature identifies the enrolled device key; it does not prove human
approval or OS-user identity and does not authorize spending. This contract
module alone creates no identity key or authority. `audit_sync` now captures
public human-action events in a durable outbox and the daemon reconciliation
worker delivers them when the protected policy enables audit. Receipt acknowledgments and enrollment use distinct signing
domains so those signatures cannot stand in for audit events.

## Human authority and scoped accounting

See [human approvals](human-wallet-approvals.md) for the installed human terminal,
separate UID/socket enrollment, signed approval activation and preserved spending
history. Agent create/reset interfaces refuse; the independently authenticated
human reviews exact terms. Existing backup/import administration remains usable.

Allocation accounting retains gross signature history and wallet/channel-scoped
commitments. Pending deposits, uncertain signatures and unknown external escrow
remain held. Verified accounting cannot itself release signing exposure or grant
permission. The daemon retries previously approved receipts and public audit
events without requiring a desktop app or repeating the human action.

## Guided funding and durable recovery

The independently enrolled human can use `custody-human.py --config <policy.json>`
with `guided-status`, `guided-balance`, and `guided-select <address>` to inspect
and select a backed-up wallet. `guided-plan --total <micro-USDC> --funding
<micro-USDC>` proposes exact allowance and deposit amounts; it does not approve
or move funds. Read the full returned plan before `guided-approve <plan-id>`.
The terminal displays the current plan and asks for explicit confirmation; custody
checks its review digest again. Use `guided-cancel <plan-id>` or
`guided-retry <plan-id>` to act on the same durable plan.

The restricted agent resumes only approved work and reports public status.
Selection acknowledgments, allowance activation and exact deposit review remain
separate guards. For a pending escrow request, `escrow-approve <request-id>`
and `escrow-reject <request-id>` display the exact request and bind the action
to its revision. Approval is not proof that funds moved. Uncertain submissions
retain their original identities and holds; expiry requires reconciliation.

Setup observes guided status when supported and retains the legacy workflow
otherwise. It does not grant human approval. See
[x402 payment uncertainty](x402-payment-uncertainty.md) for recovery behavior.
The authority-correction and funding-provenance helper scripts use the existing
macOS policy path; run them only from the independently enrolled human session.
Desktop approval UI remains separate follow-up work. Human-only verification
tools are described in [funding verification](funding-verification.md).
