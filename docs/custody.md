# Isolated wallet custody

Wallet creation and signing use a separate OS identity. The agent holds public
wallet metadata and calls a Unix-domain socket. Its `API_KEYS` credentials do not
authorize export, import, or backup confirmation. `MANGROVE_API_KEY` remains a
separate credential for outbound managed-service requests and grants no local
custody authority. Setting `AUTH_ENABLED=false` refuses privileged local access.
Paper trading and managed-service API-key access do not require custody.

Both old reveal endpoints, secret stash, wallet import, and backup confirmation
return HTTP 410. The compatibility `import_wallet` MCP tool refuses the operation.
Human custody creation returns public metadata; the agent creation API refuses
authority and cannot generate keys. The old agent-side stash/reveal/confirm helpers refuse without
collecting a secret or calling an export endpoint.

## Guided approval update

See [human wallet approvals](human-wallet-approvals.md) for the current desktop
flow, reviewed installer staging, server receipts and native acceptance checklist.
Agent-side wallet creation is now retired alongside import/backup operations;
creation happens only in the separately enrolled human desktop or administrator
session. The new human socket does not grant authority to the agent UID.

## Guided Payments screen

The independent human approval window has four setup tabs:

1. Select the wallet. Creation/import and backup stay separate from spending.
2. Enter the total allowance; the screen shows how much has already been used
   and how much would remain. Increasing the allowance does not erase usage.
3. Funding: enter the amount and review wallet/escrow balance cards. The balance
   is checked on entry; use **Refresh balance** after adding funds. There is no
   timed balance polling. The last-check time, wallet,
   network and token contract identify the reading. Unavailable is distinct from zero.
4. Review: inspect the wallet, network, receiver, allowance and deposit terms,
   then approve the allowance and exact funding separately. Confirmation stays
   on this tab. A server acknowledgment activates the allowance; independent chain
   verification confirms funding. An uncertain deposit retains its original identity.

Completed tabs can be revisited before authorization. Wallet creation/import and
backup management are reached from Wallet. Approval-history recovery is in the
Activity menu rather than the primary setup actions.
The app opens on **Wallet overview**. With no wallets, it shows a centered
**Manage wallets** action instead of balance cards or accounting warnings.
Manage wallets hides the empty table and backup section until a wallet exists;
Wallet & limits shows a disabled explanatory wallet placeholder. Compact panels
accept trackpad/wheel scrolling over their cards and labels. Backup access uses
one **View recovery phrase** action with masked reveal/copy controls. Wallets
imported using only a private key retain that original backup format; the app
does not invent a recovery phrase or derive a second secret for display.

The header's **Wallet overview** button is available from every setup step, even
before setup is complete. Opening it does not approve or submit anything. Use
**Manage wallet & limits** to return to setup.
Approval status is monitored quietly; unchanged results do not redraw the screen
or reset its scroll position. Balance refresh preserves entered amounts. Chain
checks required for an actual approval remain enforced independently.

**Refresh balance** also requests fresh signed escrow accounting directly from
the configured service, even with Claude and other agent clients closed. Custody
uses its existing policy-checked sign-in identity for this read-only request;
it does not prepare a deposit, collect a payment, or release a hold. A matching
fresh receipt is reused without another sign-in request. The receipt must pass
the pinned signature, wallet, network, service, challenge, and accounting checks.

The desktop checks balances on opening, explicit refresh, wallet/channel changes,
and funding completion, not on an idle timer. Local status reads and wallet
acknowledgement continue without renewing accounting. A new paid batch request
obtains signed accounting during its channel-status check and passes it to
custody before signing; approved funding progress can also refresh accounting.
Fresh signed accounting automatically restores an eligible
existing channel when the current channel is unusable. A working channel stays
selected; otherwise the largest available channel is chosen (channel ID breaks
ties). Active setup drafts and pending approvals defer recovery. No deposit or
spending permission is created. **Escrow channels** remains an optional manual
inspection and selection control. Custody rechecks wallet, network, service,
authorizers, token and withdrawal terms; reviewed or withdrawing channels cannot
be selected. The previous setup is archived and a new agent acknowledgment is
required. Existing charges, reservations, spending limits and signatures remain
unchanged. Every new batch signature must match the acknowledged wallet and
channel; exact recovery of previously signed requests remains available.

Verified balances on channels under review remain shown as allocated escrow,
with their restriction stated separately. If a held channel has no verified
accounting, the screen labels the known subtotal as partial and retains the
missing channel's hold. Signed accounting expires after sixty seconds: the
escrow card retains the same-scope last checked amount with **refresh to verify**.
A neutral notice replaces the current-status banner; cached amounts cannot
enable Claude, approvals or signatures. Switching wallet, channel or policy
clears this display cache. A failed refresh is reported separately from the independently
checked wallet balance. Use **Refresh balance** again to verify the figures;
there is no automatic repeated sign-in or paid call.

Retry or decline actions appear only when applicable to the current step. The
agent can request a change but cannot click these approvals or bypass server
payment enforcement. Closing the window hides it; already-approved background
synchronization can continue. Ordinary setup selects the reviewed service.
`./scripts/setup.sh --local-backend` is a development-only route to a local
backend, not a production onboarding requirement.

## Updating an existing guided macOS installation

Use the normal interactive entry point from the enrolled human account:

```bash
./scripts/setup.sh
```

For x402 on macOS, setup recognizes the managed installation even when its
`CUSTODY_SOCKET` is already configured. After consent it opens the independent
Terminal to review any code update, starts the restricted agent, and opens or
reveals the wallet app. No separate wallet-launch command is needed. The
restricted account only reconnects to its existing service; it never opens the
administrator handoff. Custom socket paths remain untouched, and a mismatched
managed endpoint or enrolled identity requires inspection rather than replacement.
Unattended setup and API-key/OAuth setup retain their existing behavior.

Rerun normal interactive setup from a clean, committed checkout. When its
revision differs from the protected installed version, the independent Terminal
shows both revisions and the archive SHA-256 and asks the human to type
`UPDATE`. Administrator authorization follows. Declining keeps the current
version. The root process verifies a protected copy of exactly that archive;
it never executes the writable checkout as administrator.

The update stops custody and its approval window, waits for the custody state
lock, then replaces application code and the protected client template. It
preserves wallet state, signing keys, identities, installed configuration,
receipt pins, permissions, pending requests and spending history. The existing
Python environment stays in place; a changed custody dependency lock refuses
this update and requires a separately reviewed runtime upgrade. A public
readiness check must pass before the update is recorded as complete.

For a reviewed local candidate whose custody lock differs, the local installer
reports the dependency changes before requesting administrator access. Use its
`install --candidate PATH --sha256 DIGEST --upgrade-dependencies` option only
after reviewing that exact candidate. It requires both `INSTALL` and the separate
`UPGRADE RUNTIME` confirmation in the enrolled human Terminal. It builds a new
environment from hash-pinned wheels with the existing protected Python framework,
runs dependency and synthetic identity checks, and only then stops custody and
switches the code and environment together. It does not replace the system Python
framework, reset accounts, change networks, or touch wallet state. Build failures
leave the running service in place. Interrupted switches and failed readiness
restore both the old code and environment while retaining durable wallet events.
No manual `sudo pip install`, lockfile downgrade, or custody deletion is needed.

Startup publishes a small `startup-status.json` in the custody-owned socket
directory. It contains only the process ID, timestamp and allowlisted stage/error
codes, never exception messages, configuration, wallet records or keys. Failed
update readiness prints the current startup codes before rollback, together with
a bounded socket failure category. This record is diagnostic only: a successful
authenticated socket request remains required for readiness. Stale, linked or
invalid diagnostic files are ignored.

A durable journal allows interrupted code swaps to recover. Failed readiness
restores the previous code and installation record, never an older wallet
state snapshot. Replaced code and configuration are retained in root-private
`/Library/MangroveCustody/code-backups`; these are not wallet backups. Old public
source templates remain available to update the restricted workspace. That
public source-history directory is explicitly readable/traversable under the
installer's private umask. Before stopping services, the updater checks source
read access as the actual restricted account. This does not open access to
wallet state or private code backups. The
workspace update preserves local configuration, data and its virtual environment,
and refuses edited tracked files or conflicting local files for manual merging.
It does not silently discard user work. The normal human session reopens the
approval window after successful installation or completed rollback.

These update and recovery paths have synthetic tests. Actual privileged macOS
upgrade, restart and interrupted-update acceptance still require a human-run
native test; no test result alone establishes that installation worked on a
particular machine. Windows is not supported by this OS identity implementation.

### Correcting the escrow authority before first funding

Older service metadata incorrectly advertised the payment recipient as the
escrow authorizer. These are distinct roles: the receiver gets settled payments;
the authorizer signs channel claims and cooperative refunds. The backend must
first serve the same authorizer in signed setup metadata and deposit terms.

For an already installed Mac, install the corrected committed agent code through
normal setup and its human `UPDATE` prompt. Then run this in an independent human
Terminal (not a coding client terminal, and without `sudo`):

```bash
/Library/MangroveCustody/app/.venv/bin/python -I \
  /Library/MangroveCustody/app/scripts/custody-authority-correction.py
```

The command fetches fresh signed metadata, checks the existing receipt pin,
and shows the old and corrected authority, wallet, network, unchanged limits,
and original deposit amount. Type `CORRECT` only after reviewing those terms.
This renews the same allowance against the corrected authority; it does not
approve a deposit. Return to Wallet approvals for the separate exact deposit
review. If synchronization is interrupted, rerun the same command to resume the
same recorded approval.

This narrow recovery refuses signed or uncertain batch operations, approved
deposits, pending allowance decisions, and existing funds or withdrawals in the
old or corrected channel. It preserves wallet keys, usage, old receipts, the
original setup ID and amount, and matching unsigned deposit IDs. It stores the
human-approved signed metadata in custody's protected enrollment record; root
routing and the server public-key pin are not changed. Funded channels require
their original refund/withdrawal recovery, not this correction.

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

## Setup preflight

`GET /api/v1/agent/wallet/setup-status` requires the ordinary local API key and
returns public setup metadata. An optional `address` selects a wallet to inspect;
otherwise it inspects the configured payer. The agent authenticates the custody
socket and asks its new `readiness` operation for an unsigned snapshot under the
daemon's dispatch lock. The operation never loads a key, signs, reserves budget,
consumes an approval, or contacts a remote service.

The response separates service availability, wallet backup/migration state,
identity permission, payment-policy configuration, remaining protected payment
limits and policy revision. `payment_policy: configured` means matching wallet
and network limits exist; it does not authorize a transaction or establish that
a particular recipient, channel, amount or validity window is permitted. Every
signature still passes the existing policy checks. `funds_checked: false` is
explicit: escrow inventory is a later authenticated remote lookup, not part of
this unsigned inspection. The current payment usage scope remains shared; these
changes do not reset it or introduce new wallet budgets.

Setup authenticates its local connection independently of custody availability,
so an unavailable signer does not prevent the guide from explaining the missing
step. Wallet onboarding checks service readiness before offering mutations;
legacy wallets are directed to human migration. Escrow onboarding checks backup,
identity permission and payment-policy limits before requesting an identity
signature. Reruns preserve the network, payer, budgets and pending-operation
identities. Fresh wallet-mode configuration follows the MangroveAI service environment: production and dev select Base Mainnet only; a local backend starts on Base Sepolia and may explicitly select Base Mainnet for testing. An older
custody daemon without the inspection operation needs an administrator upgrade;
setup does not fall back to assuming it is ready.

This preflight does not provision accounts, install or upgrade custody, verify
every host privilege path, or create an independent approval session. The
administrator installation and migration requirements below still apply.

## Administrator installation

### Start from setup.sh on macOS

Run `./scripts/setup.sh` interactively and select wallet/x402 access. When the
default custody installation is missing, setup offers to open its guided
installer in a separate macOS Terminal window. The original setup stays open
until that specific administrator attempt reports completion; no completion answer
is required. A previous ready installation cannot complete a new attempt. After
success, read-only checks verify the requested installed revision, custody service
and running approval app (with up to 30 seconds for startup). A failed, cancelled
or closed administrator window promptly ends the parent wait and releases its owned
setup lock, even while the error window is waiting for Return. If Terminal never
starts the helper, the parent stops after 60 seconds. The full wait is bounded at
30 minutes.

Ctrl-C in the original window stops waiting **only**; the independent administrator
installation continues. Finish or cancel that administrator window before retrying
`./scripts/setup.sh` from the same checkout. A live independent installer blocks a
second attempt, even if its original parent has exited. Do not delete lock files
or stop unrelated processes. The administrator Terminal displays the configured
local agent URL only after restricted startup succeeds; reruns retain its port.
A rerun automatically removes a verified dead setup owner's lock. It can also
stop a legacy orphaned, unprivileged setup waiter when the exact checkout, user,
process start time and helper command match and no administrator setup window
is running. It never signals an agent server, Claude, custody service, another
checkout, or an active installation. Unverifiable or actively working sessions
remain locked with a specific message; there is no process-name-wide kill.

The original setup never requests administrator
credentials or elevates. Wallet decisions continue in the independent approval
window after the restricted agent starts.
`--yes`, non-interactive setup, Docker, API-key and OAuth access do not provision
custody or open an administrator window.

The guided installation shows a compact success summary only after the service
and both socket peer checks pass. Routine noninteractive installer and package
output is retained in a root-owned, mode-0600 log under `/var/log/`, with its path
shown in Terminal. Failures point to that log and do not report success. Password
prompts remain directly on the human Terminal and are never captured in this log.
The following restricted-account prompt identifies which password is needed;
after login, progress messages explain workspace preparation and first startup.

Password prompts name the account and purpose before macOS reads any input:
the administrator password authorizes software installation; a new
`mangrove-agent` password is created once and reused for restricted-agent startup
and **Open Claude**. Existing accounts keep their passwords. The non-login
`_mangrove_custody` service does not request a user password. Native password entry
stays hidden; Return submits it and Ctrl-C cancels. Claude account sign-in is a
separate step after the restricted-account login.

The local candidate updater now hands off to restricted-agent startup after
verifying the installed revision and clearing the administrator ticket. It only
reports both components ready after that startup succeeds. If login or startup
is interrupted, it distinguishes installed software from the incomplete agent
handoff and prints the resume command; it does not undo or repeat wallet actions.

In that independent human window, review the source revision and public service
destination, then type `INSTALL`. Production is the default with no environment
selection prompt. Local developers opt in with `scripts/setup.sh --auth x402
--local-backend`, which selects `http://127.0.0.1:5013/api/v1`. The guided installer:

1. Downloads the checksum-pinned Python.org 3.13 runtime if missing, checks its
   package signature, and protects that framework before running Python as root.
2. Creates the standard `mangrove-agent` login if missing, using the hidden system
   password prompt. It creates a missing `/Users/mangrove-agent` home with mode
   `0700` and that account's ownership, and verifies existing homes without
   replacing their contents. Existing account passwords are never reset. The existing
   macOS custody installer creates the separate non-login custody account,
   installs the protected service, starts launchd and checks socket identities.
3. Prepares a root-owned template from the clean committed source. Git-ignored
   files, local credentials, wallets, databases and recovery checkpoints are not
   copied. Dirty tracked source or missing committed installer files are refused.
4. Revokes the administrator terminal's sudo ticket and switches with `su` to
   the restricted account, asking for that account's password. The restricted
   process prepares `~/MangroveAgent`, generates its own local API credentials,
   connects custody, and starts the ordinary agent on an available loopback port
   from 9082 through 9102 without wallet prompts. Existing saved ports are preserved. It does not approve a wallet action or a payment.
5. Opens the independent approval app after restricted startup succeeds, then
   exits the administrator setup. Its dedicated idle single-tab Terminal window
   closes automatically. Errors remain visible; other tabs/windows are not closed.
   The agent processes independently approved setup requests in the background,
   so the installer Terminal is not needed for allowance or funding completion.

Fresh production guided installation selects Base Mainnet and keeps payments disabled
until the human reviews initial permissions in the separate approval window.
Validated public MangroveAI service metadata is carried into the protected
application. Setup mirrors the approved payment mode only after custody verifies
the server acknowledgment. Wallet selection, signing permissions, budgets,
deposits and secret migration are not approved by installing. Backup/import,
spending permissions and each deposit remain separate human decisions.

Rerunning `setup.sh` from the original checkout reopens the same managed
installation and restricted workspace. A newer committed revision offers the
reviewed code update described above, preserving configuration and private
state. A custom custody socket is never silently replaced. Installations
without this guide's completion record and interrupted initial installations
still require administrator inspection. The restricted workspace is a source
snapshot, not a Git checkout. Its protected snapshot adapter shares private
configuration and startup logic with `setup-payment-wallet.py`; manifest-based
updates retain the original workspace and journals. Your original checkout and
any legacy wallets remain intact. The interactive restricted CLI offers Observe
wallet setup or Finish later. It reads status without driving payment progress;
the background worker owns execution of already-approved operations.

The separate Terminal must be controlled by the human, outside the coding
client. Opening a window or checking a TTY cannot prove human independence, and
this does not remove privileges from an already-running desktop coding client.
After reviewing wallet setup, choose **Continue in Claude**, or **Open Claude**
in Wallet overview. Both stay disabled until custody verifies setup and the agent
acknowledges the selected wallet. The app displays **Wallet setup required**,
**Switching wallet**, or **Waiting for agent**, then **Using wallet ADDRESS**.
The installed desktop rechecks that selection before opening Terminal,
asks for the `mangrove-agent` account password, starts the restricted agent, and
runs the existing constrained `chat.sh` launcher. Claude uses that account's own
sign-in; the first launch may require login. Claude Code must be installed and
available to that account. A failed launch stays in Terminal with a diagnostic;
it never falls back to running Claude as the desktop user. The button does not
approve spending, submit a deposit, or expose custody secrets.

Wallet selection is shared across the agent, including already-open Claude
sessions; it is not a separate wallet per chat. Each new paid request checks the
selected wallet, and custody checks again before producing a new payment
signature. Exact signed-request recovery keeps its original evidence and replay
checks. A switch does not transfer allowances or release existing holds.

Custody retains each complete human-reviewed enrollment by wallet, network and
service origin. Switching restores that exact enrollment and its existing verified
spending receipt, then waits for agent acknowledgment. It does not approve new
terms, create a deposit, reset lifetime usage, or add wallet allowances together.
Unresolved setup or allowance requests must be resolved before switching. Changes
to the protected base policy still invalidate affected permissions.

Upgrades retain the current single-wallet enrollment. An older enrollment already
overwritten by a previous version cannot be reconstructed from escrow balances or
payment history. That wallet requires one new human permission review in Wallet &
limits; choose no new funding to retain its existing deposit. The UI distinguishes
missing spending permission, missing backup and an exhausted limit. Escrow funds
do not expire after 24 hours: that delay starts when a withdrawal is initiated,
and a separate finalization transaction is required afterward.


An authenticated local notification wakes selection synchronization immediately.
The agent also checks on startup/reconnect and uses a 60-second fallback job.
The local notification wait is bounded at 30 seconds; pending selections get up
to 15 faster retries. Acknowledgments expire after 90 seconds, bind the selection
version and protected policy, and are discarded on custody restart. These local
checks do not change the chain-finality polling interval. Update custody and the
restricted agent together through the protected updater; old clients cannot
acknowledge the new launch/signing gate.

Run the coding client under the restricted account using its own sign-in.
The installer no longer leaves a coding shell open. Open a separate restricted
login when you want to run a coding client; closing the installer does not
change the privileges of an existing desktop client.
The `scripts/client_session.py codex` and `grok` launchers verify the actual
restricted UID, privileged group exclusions, protected policy and custody peer
before exporting the local credential to a new x402 client. For a custom
installation, pass `--custody-policy` with its existing root-owned policy path;
the configured socket and custody UID must match. This preflight does not switch
users or replace the full host privilege review. API-key/OAuth launches retain
their ordinary flow. Use the restricted account's own client sign-in.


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

From the reviewed checkout, run the guided payment setup in that restricted
shell (Python 3.11 or later):

```bash
python3 scripts/setup-payment-wallet.py
```

This installs the exact published source commit in the restricted user's
`~/mangrove-agent`, creates private local authentication, connects the installed
custody service, starts the ordinary agent on a free port starting at 9082, and
opens the wallet wizard. It downloads public source only; it does not copy the
original checkout's credentials, database, master key, or wallet checkpoint.
The source checkout must be committed and published. The new directory is owned
by the restricted user. An existing unrelated directory is refused.

Production and dev installations use Base Mainnet only. A local backend starts
on Base Sepolia. Developer setup follows an installed custody service's protected
network and refuses a saved configuration on a different network. Reruns preserve the existing network, port,
credentials, payer, and budget; a conflicting network argument is refused.
Use `--directory` to name a different new directory directly inside that user's
home. Rerun the same launcher to resume an interrupted setup. It does not
automatically upgrade an existing installation to a different source commit.

The launcher checks the actual process identity and the protected service before
installing anything. It never invokes `sudo`, switches users, requests macOS
administrator permission, or changes custody installation/policy. Wallet
creation, secret import, backup and backup confirmation belong in the independent
human approval app (or protected human administrator terminal fallback). The
restricted CLI never performs those human decisions.
`--prepare-only` starts and verifies the local agent without opening the wallet
wizard or performing any wallet action. Neither mode makes a paid test call or
establishes funding/signing-policy readiness.

For an already-owned checkout, the lower-level connector remains available:

The ordinary macOS login home may retain its standard, non-inheriting
`everyone deny delete` ACL. Setup accepts that exact deny-only rule without
changing it; other home ACLs are refused. The installation directory, private
config, and protected custody paths retain their stricter ACL checks. A failed
setup reports the failed stage without printing credentials or captured command
output.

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

`--yes` alone defers wallet onboarding and payments; it does not approve either.
The guided launcher adds `--wallet-setup` to open the interactive wallet wizard
while skipping unrelated optional setup prompts. It does not approve its actions.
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


### Deposit capacity after verified unused expiry

The deposit-signing ceiling counts completed deposits and outstanding signing
exposure. Custody retains gross signature counters, replay slots, and audit
history. When custody independently proves that an exact authorization expired
unused at a finalized block, that slot no longer consumes deposit-signing
capacity. Setup review, exact approval, and signing use the same net-capacity
calculation. Repeated recovery cannot credit a slot twice, and the retired nonce
cannot be signed or replayed again. An error, timeout, missing server operation,
or client-reported failure alone never restores capacity.

Previously reconciled `expired_unused` records are recognized on upgrade without
resetting counters or changing approved limits. Actual completed deposits remain
counted against the deposit ceiling; this is separate from tool spending.

### Automatic expiry recovery for uncertain guided deposits

Prepared deposit authorizations currently expire 600 seconds after preparation;
this is a client choice bounded by custody's 600-second validation limit, not a
chain default. Signing does not extend a prepared authorization's deadline.

For a guided request in `needs_review` with `SUBMISSION_UNCERTAIN`, the agent
schedules an expiry check from the original saved authorization deadline plus
15 seconds. The ordinary guided worker checks the local schedule, but makes no
expiry RPC before it is due. Attempts are leased durably before network work and
back off by 60, 120, 240, 480, then 900 seconds. A restart does not reset the lease.
The existing original-request lock serializes guided progress.

Both the agent and custody must verify finalized expiry and an unused nonce.
If the local record expires but custody is unavailable, the next due attempt
retries custody reporting. If finality is behind, the nonce is consumed, or any
proof is unavailable, the original commitments remain held. Recovery never
creates a replacement deposit, grants approval, signs, or submits a payment.
Used nonces still require transaction recovery; this expiry worker does not
claim success or non-payment for them. Recovery runs while the restricted agent
is running and resumes from its durable schedule after restart.


### Compact wallet screens

Setup uses a persistent step bar with **Manage wallets** on the right. Create,
import, backup viewing, private-key viewing and backup confirmation are grouped
inside that screen. The overview and setup show compact labeled facts; **View
details** opens the full accounting and review evidence. Partial, stale,
restricted and uncertain states remain visible in the summary.

Review uses **Approve allowance** for a changed lifetime permission, **Review
deposit** for unchanged permission with funding, and **Done** when no change or
funding is requested. **Approve deposit** remains a separate exact confirmation.
**Cancel** appears only when custody reports the saved request can be cancelled;
its original identity is preserved and custody makes the final cancellation check.

Legacy administrator backup windows start masked. **Show/Hide** changes visibility, and an
explicit **Copy** action copies only in the enrolled human desktop process.
The window closes after 60 seconds. Copied content is cleared after 30 seconds
or on close only if the clipboard still contains that value. Clipboard managers
may retain copies; this does not guarantee erasure from other applications.
The agent RPC has no backup or export capability. An imported private-key wallet
has no recovery phrase; its backup is labeled as a private key. Wallet import
also starts masked and offers Show/Hide and Cancel.

### Desktop and private-dialog verification

The Tauri/React wallet owns overview, wallet selection, spending setup, escrow,
history and recovery presentation. The old Python dashboard, theme, picker and
layout-patch command are removed. Its display-only tests were retired; controller,
accounting and financial-hold tests remain, importing their current modules.

The protected Tauri app now handles create/import/backup/confirmation in its own
window. A separate typed private IPC command and bounded local pipe reuse the
authenticated human custody channel; no secret enters public snapshots or agent
APIs. Import is masked and clears after submission or focus loss; recovery starts
masked and clears after one minute or focus loss. The protected WebView is part
of the trusted secret-handling boundary. See `desktop/README.md` for limitations.
The following Tk tests cover retained administrator fallback helpers only.

Run the desktop tests with `npm test` from `desktop/`. Run the remaining synthetic
private-dialog checks on macOS with a supported Tk-enabled Python:

```bash
MANGROVE_NATIVE_UI_TEST=1 PYTHONPATH=server /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 -m unittest discover -s server/tests/native -p 'test_*.py'
```

These native tests open and close only synthetic private dialogs. No real wallet
or custody service is used. Do not interact with the test windows.

### Paid tools while an included deposit finalizes

With the paired backend's `X402_BATCH_PROVISIONAL_FUNDING_ENABLED` feature
explicitly enabled, a successful deposit verified in the canonical chain may
support paid tools before the finalized head reaches it. Submission alone does
not unlock credit. The client and custody independently verify the original
transaction, authorization nonce, wallet, network, amount and channel.

The overview shows **Finalizing**. Each paid call still requires fresh server
readiness and local inclusion evidence (at most 60 seconds old), the existing
human-approved allowance, per-payment limits and serialized channel accounting.
The deposit is counted once. Tool charges accumulate normally; collection waits
for deposit finality. Finality recovery polls the original operation every 60
seconds without creating another deposit or repeating the original tool.

Included funding remains `submitted` in the local deposit ledger, with separate
persistent evidence in migration 028. Custody's allocation remains reserved
until independent finality confirmation. Unknown or stale evidence stops new
credit; conflicting evidence requires reconciliation. Existing charges and
holds are retained, and an included deposit cannot be automatically expired or
replaced to release them.

Roll out the backend migration 131 and compatible backend/client together via
the normal migration and installation flows. The backend flag remains disabled
by default in production. Turning it off stops new provisional admissions while
recovery of existing deposits continues. This reduces the usual finality wait;
it does not eliminate blockchain reorganization risk or guarantee availability
during an RPC outage. Test with a separately approved testnet deposit before a
production rollout.


### Diagnosing a refused payment

Custody returns fixed `CUSTODY_*` reason codes for known signing policy refusals.
The public message never includes raw internal exception text, keys or signatures.
A signing refusal includes a diagnostic ID (the request digest); where policy
signing was reached this matches `audit.digest`, with `audit.reason_code` recording
the fixed reason. Validation failures before policy signing may have no audit row.
Unknown failures remain `CUSTODY_REQUEST_REFUSED`. Older audit rows have no reason
code; updating cannot reconstruct a historical refusal reason.

A ready wallet is not a guarantee that a particular payment will pass channel,
amount, expiry, replay and allocation checks. Diagnose the reported condition;
do not reset reservations, recreate an uncertain deposit, or increase allowance
just to suppress a refusal. The diagnostic schema upgrade preserves signed state
and existing holds. No backend deployment is needed for these local diagnostics.

### Recovering approval history after a local reset

If a wallet already has backend approval history but the local installation has
no matching active approval, the server correctly rejects the stale revision.
For a verified `superseded` approval, **Resume original setup** now reads a
challenge-bound, server-signed head from `/api/v1/wallet-approvals/head` and returns
to a fresh human review. Creating a fresh plan from that conflict performs the
same recovery. This endpoint is free and grants no payment permission.

Custody verifies the independently pinned key, exact wallet/network/origin,
challenge and timestamp. It retains only an ordering anchor bound to the local
policy and active revision. No local approval, balance, usage, reservation or
escrow record is imported or erased. The new review binds that revision; a
separate human approval signs new exact terms. Only a verified `recorded`
acknowledgment activates them. Concurrent server changes still conflict.

Uncertain pending approvals must be resolved first. Unavailable, absent, stale
or invalid server history leaves the original setup intact. The recovery route
is human-only and is not exposed on the agent socket. Keep funding at zero when
only restoring permission to use existing escrow.

Deploy the backend head endpoint first, then update the protected custody app
and restricted agent through the normal installer. No backend schema migration
or new configuration is required; custody adds a local ordering-anchor table on
startup without modifying the signing journal. Local verification should use the
existing selected wallet, Resume original setup, and a new permission-only review.
This fixes approval recovery; it does not bypass accounting or paid-request checks.

### Wallet-scoped allocation accounting

Guided custody allowance accounting is scoped to the wallet and chain. Original
`usage`, `slot_claims`, signatures, deposit proposals, approval receipts and exact
retry identities remain intact. Explicit nonguided administrator signing ceilings
retain their installation-wide semantics; enrollment does not silently widen them.

The additive `allowance_channel_owners` table retains channel ownership derived
from validated channel configurations. Startup backfills it from original custody
deposit proposals and the last custody-verified accounting body. New validated
signing requests and accepted signed accounting retain that evidence before a
wallet switch can replace the current snapshot. Direct-payment and deposit replay
keys already bind wallet and chain. Expired accounting may establish historical
ownership, but never current spendable credit.

Historical exposure without attributable evidence stays reserved against every
wallet as `unattributed_hold_micro_usd`. It is not silently assigned to the selected
wallet, deleted, or treated as a billed charge. Inconsistent ownership or signing
journals fail closed. A verified attribution moves an existing hold to its proven
owner without changing the monetary journal. All channels for that owner remain
included; reviewed funds and uncertain operations are not released by selection.

`guided_status.financial_summary` is a versioned public projection for desktop
clients. It distinguishes wallet cash, selected-channel credit, eligible escrow
across channels, pending tool reservations, restricted escrow, lifetime permission,
commitments and unknown historical holds. Eligible credit uses the existing
verified channel inventory and subtracts billed charges and reservations, not
only collected payments. Unknown or stale values are null, never synthetic zero.
The summary is not permission to pay; every request still passes current custody
and server checks. No refresh schedule or approval workflow changes with this
accounting update.

Spending status advertises accounting version 2. The agent mirrors the corrected
remaining permission once per wallet/approval/accounting version, preserving its
period and payment journal. Deploy the protected runtime and restricted agent
source together through the normal reviewed installer. Existing signed approval
revisions are not rewritten, and no backend schema migration is required. The
SQLite ownership addition is automatic and idempotent; do not edit live state.
Older code ignores the extra table but restores its old cross-wallet accounting
behavior, so rollback must not be mistaken for a successful reconciliation.

Before live acceptance, inspect the installed version and public per-wallet
accounting, switch wallets and verify acknowledgement, then test only an explicitly
authorized payment. A remaining restriction on the selected wallet's own funds or
unattributable history is a separate recovery case, not a reason to raise limits
or clear holds.

### Balance refresh and display readiness

The native display checks balances once on wallet/channel selection and after an
observed deposit confirmation/completion. It no longer reads chain balances on
an idle timer. Refresh balance explicitly checks chain cash and signed accounting;
opening the Funding step uses the existing reading. Approval, wallet acknowledgement,
and pending-transaction status tracking continue independently. Funding preparation
and payment authorization still revalidate their own prerequisites.

After a failed chain refresh, current balance fields remain unavailable. A separate
`last_verified` record retains the prior reading and timestamp for display only;
it cannot satisfy a funding balance check. Switching wallets/channels clears the
old reading. The overview and setup distinguish wallet cash from verified credit
in the selected escrow after charges and pending payments. Expired accounting
shows unavailable credit and asks for Refresh balance, never a guessed zero.
Readiness messages distinguish exhausted permission, empty escrow, reserved payments,
restricted channels and unverified accounting. They are guidance, not authorization.

### Historical read-only Tauri desktop shell (local batch 3)

`desktop/` contains the React/TypeScript interface and Tauri native boundary.
The approved top navigation exposes Overview, Wallet & limits, Escrow, Wallets,
and History. Default builds use labelled synthetic data and cannot connect to
installed custody. Run `scripts/run-wallet-preview.sh` for local acceptance.

Financial mutations, imports and recovery secrets remain in the existing
protected Python screen. The shell has no approval/signing/secret IPC commands.
Its separately gated installed bridge uses the existing isolated human client
and an allowlisted public projection, not an HTTP listener or DB access.
The protected-release path is prepared but neither installed nor live-tested.
See `desktop/README.md` for scope, tests, and deployment restrictions.

### Local desktop batch 4: budget and funding review

The Tauri preview now includes an editable remaining-budget and escrow wizard,
with the Mangrove logo and contextual actions. Backup confirmation is hidden
when already confirmed. See `desktop/README.md` for the local acceptance matrix.
No installation or live authority is enabled by the default preview build.

`guided_budget_plan` translates verified remaining budget into the existing
lifetime allowance, retaining signing usage, commitments, and all holds. Draft
and approval checks bind cash, escrow, actual charges, wallet, channel, service,
and budget into the existing review digest. Unknown actual charges, stale
accounting, unresolved exposure, pending deposits, and reviewed channels refuse
this path. Existing lifetime-limit workflows retain their previous semantics.

The closed desktop setup adapter reuses guided plan/approve/cancel/retry and
exact escrow approval through the authenticated human channel. It exposes no
keys, signatures, generic RPC, or unchecked authorization. Live use remains
behind the immutable installed-release boundary; local acceptance is synthetic.


### Historical local desktop batch 5: wallet management

Wallet creation/import, recovery display and backup confirmation now have focused
private human dialogs launched from the Tauri Wallets page. Secrets never cross
the WebView/native request protocol: private import input and recovery display
stay in the existing protected Python human client. The default local preview
uses synthetic public wallet metadata only, with no secret input or real keys.

Checked wallet selection binds the displayed context token before the existing
pending-plan guards, per-wallet policy activation and agent acknowledgement.
A newly selected wallet receives an explicit balance check; status polling does
not become balance polling. Wrong-network and unknown-network wallets are omitted
from the public list. Confirmed backups have no repeat confirmation action.
All installed-release/role guards remain required; nothing is installed by a
preview build. Advanced escrow/recovery and private Tk surfaces remain until
installed acceptance and the remaining migration are complete.

### Historical external funding reconciliation

An enrolled wallet can have funded escrow without retained custody approval
requests. Signed service balances preserve that funding as external exposure;
they do not recreate human approval. `guided_reconcile_funding` is available
only through the authenticated human socket. It accepts an existing channel,
original public transaction hashes, and the current wallet selection token.
There is no amount override, approval, signature, transfer, or allowance change.

Custody rebinds the channel to fresh signed service accounting and current
protected wallet/network/service terms, then independently checks successful
finalized canonical receipts and exact escrow deposit events. The complete sum
must equal both the retained external allocation and the finalized on-chain
gross channel balance. Missing, partial, conflicting or overlapping local
deposit evidence refuses attribution. All chain reads share one deadline.

Verified provenance is stored separately from approved deposits. Committed
capacity, observed holds, signing journals and channel restrictions are never
reduced or rewritten. Fresh matching accounting can classify that capacity as
verified escrow and display billed charges; expiry, changed funding or local
deposit overlap returns the display to unverified. A reviewed channel remains
reviewed, and commitments above the approved allowance still block payment.

The installed `scripts/custody-reconcile-funding.py` is a human Terminal recovery
entry point, using `--wallet`, `--channel` and one or more `--transaction` values.
Refresh accounting in the wallet app first. Reconcile one channel at a time and
inspect the returned totals. Do not run it through the agent, use it to approve
funding, or substitute service journal status for independent chain evidence.
The source-side `scripts/wallet-funding-diagnostic.py` projects only public
funding fields from a read-only service database transaction; it never fetches
signature-bearing payloads. Neither script is an automatic background repair.

### Discover escrow before activating an allowance

The protected accounting refresh can discover escrow before spending enrollment.
Its internal `sign_accounting_identity` operation requires the installed pinned
service's signed metadata, the exact accounting endpoint and current custody
challenge, the wallet's actual chain, and the existing fixed SIWX message/time
validation. It is not exposed on either signing RPC interface and does not grant
general SIWX or spending permission. Empty base identity allowlists remain empty;
wallet switches and incomplete enrollment do not require broadening them merely
to inspect balances. Signatures remain inside custody and its bounded HTTP helper.

Before proposing its first spending receipt, custody
requires fresh signed accounting for that exact wallet and network; if missing,
it performs one bounded accounting read. Existing imported escrow is therefore
included in the commitment check before approval. An unavailable read leaves
payment permission inactive and preserves the enrollment for human recovery.
No recurring balance polling is introduced.

Refresh failures retain only fixed public diagnostic codes for configuration,
identity creation, transport, response parsing, and receipt verification. Raw
exceptions, proofs, response bodies, and signatures are never copied into status.
An expired display disables review until a successful explicit refresh; a draft
screen states that its budget has not been approved. Refresh does not approve it.

The SIWX client encodes its fixed payload as base64 JSON without importing the
SDK's optional extension registry. That registry eagerly imports unrelated Bazaar
validation, which requires `jsonschema` absent from the minimal custody lock.
Fresh installation and supported code-update readiness exercise this encoder with
synthetic public inputs in the installed interpreter, without keys or network.
Older rollback targets retain their original readiness contract. Wire-format
parity and a runtime with extension imports blocked are regression-tested.

For managed enrolled wallets, allowance proposal, human approval and local
activation after acknowledgement each require fresh wallet-scoped accounting.
The existing commitment checks still run at all three stages. Known commitments
also constrain enrollment review. Explicit legacy administrator policies retain
their existing separate workflow; this does not claim control over deposits
made outside this custody service or an administrator replacing installation
policy/state. Newly discovered external commitments fail closed.

The overview labels cash in escrow as "In selected escrow" and the approved
limit less billed charges as "Unspent allowance". Neither is a promise that a
payment can execute. A blocked wallet shows that status beside its escrow amount,
and the allowance warning states both committed and approved totals.

### Reopening setup from a development checkout

Standard `setup.sh` installs committed source. If an existing protected installation
has a different revision and the checkout contains uncommitted changes, setup
explains the difference and offers `CONTINUE` with the verified installed version
or `CANCEL` (the default). Continuing does not install the checkout changes or
approve spending; the normal restricted-agent login and protected app checks still
run. Development updates use the separately reviewed local-candidate installer.
An interrupted code update cannot use this option to skip recovery.

The parent setup window accepts either the requested checkout revision or the
previously verified installed revision, since the human may decline an update.
It still verifies protected installation state, account identities, socket owners,
and the running custody service and approval app. Fresh installation from a
modified checkout stops with a specific source diagnostic before staging anything.

### Desktop startup after the Tauri migration

The stable human LaunchAgent entry remains `scripts/custody-approval.py`, but now
opens the root-owned `scripts/desktop/Mangrove Wallet.app` bundle through macOS
LaunchServices. It authenticates the human role and validates bundle ownership
before launch. Repeated setup brings the existing app forward; Quit ends the
launcher successfully. A missing or unsafe bundle does not fall back to the
legacy Python dashboard. Wallet creation, import, recovery display and backup
confirmation now run in the same protected Tauri window through a dedicated
human-only local pipe. The ordinary desktop projection never includes keys.
See `desktop/README.md` for the current trust boundary and installed acceptance. The local-candidate updater reopens
this desktop entry after installation and restricted-agent synchronization.

### Installed agent lifecycle

Installed setup/resume and Open Claude serialize startup across the restricted
account's three supported workspaces. They gracefully stop verified older
workspace workers (same OS account, exact app directory, unchanged process start
identity), then reuse the active workspace's matching healthy worker or let setup
restart it when its source/configuration fingerprint changes. Missing PID files do
not hide old workers. A shutdown timeout stops startup without force-killing a
worker. Unrelated processes are not stopped.

Each current installed worker also holds an account-wide lifetime lock before
starting database recovery or background jobs. Custody checks the published
installation revision, workspace and network on agent requests; a process pins
its scope for its lifetime. Legacy metadata connection probes remain available,
but unscoped or stale processes cannot change custody state. This public scope is
coordination, not a spending credential: peer UID verification and protected
payment policy still provide authorization. Human approval uses its independent
channel. No lifecycle step deletes, resets or copies wallet databases, keys,
approvals or pending deposit records. A previously failed funding request still
requires normal recovery; reopening does not create a replacement deposit.

Cancelled funding is reconciled with authenticated custody before the agent
selects a retained deposit for recovery. Only an exact matching protected
cancellation can retire the local request; its encrypted terms and history stay
in place. Expired requests that were never approved and have no signing journal
or reservation are permanently cancelled by custody when their status is
reconciled. Approved or possibly signed requests retain their holds until the
existing finalized-chain expiry checks establish that the nonce was unused.
A cancelled request accidentally attached to a guided plan is detached only after
custody independently rechecks cancellation safety. No reconciliation step
approves or submits a replacement deposit; fresh funding requires fresh review.

Claude launch uses the protected `wallet_launch_check` for both the desktop
handoff and Terminal preflight. The desktop adapter does not reject a cached
financial snapshot before custody can refresh it. Custody refreshes signed
accounting when it is stale or within 15 seconds of expiry, and requests fresh
accounting when included-deposit observations are nearing their validity limit.
The refresh changes no spending limits and submits no payment. Current positive
selected-channel credit, allowance, backup and agent acknowledgement remain
required. Included deposits still undergo exact canonical inclusion verification;
accounting and selection are checked again after chain I/O. Terminal refusals
carry fixed `LAUNCH_*` codes, never raw provider errors or request contents.

Before a different paid request reuses a channel, an explicitly missing prior
voucher can be retired through MangroveAI's `operation-retire` endpoint. A status
404 alone never releases admission. The server verifies the saved voucher and
atomically fences its original operation ID against late execution, returning an
exact zero-charge receipt. Only that matching terminal receipt releases the
client's pending-operation pointer. Signed high-water authority and encrypted
history remain retained. Running, review, unavailable, mismatched and deposit
operations cannot use this path. A retry of the original operation retains the
existing exact-proof replay path. Deploy the backend endpoint before installing
the updated agent; an older backend safely refuses retirement and retains the
pending operation. This recovery does not make a new deposit or run the old tool.


### Recovering an existing wallet on a new installation

Import the same key only through the protected human wallet window, confirm its
backup, then select it. Refresh performs read-only discovery of the wallet's
server-known channels on the protected network. Signed recovery receipts bind
the wallet, network, receiver, escrow contract, challenge, expiry, billed charges,
reservations and known cumulative signing ceiling. Custody independently checks
finalized channel balances before attributing externally funded escrow. Recovery
does not create deposit approvals, replace operations, or restore old spending
permission. The human must approve the new installation's exact remaining budget.
Historical billed amounts remain part of its lifetime limit. A persistent
installation nonce keeps fresh approvals distinct across reinstallations while
retries retain their identity. A signed server revision read establishes ordering
only; it never grants the previous installation's allowance.

An unavailable channel remains visible with unknown balances, not zero. Its known
obligations and retained local evidence remain held. A verified healthy channel
can continue under existing permission; a fresh allowance cannot be approved
while the complete wallet exposure is unknown. Fully known reviewed channels
remain allocated without blocking selection of another verified usable channel.

This is recovery of server-known history, not an exhaustive blockchain event
scan. Keep the old installation and its backup: signatures released locally but
never delivered to the backend cannot be reconstructed from a key import.
Refunding recovered escrow does not prove that such historical vouchers are
revoked. If a later refund changes an external allocation and its retained
evidence no longer explains the balance, custody keeps an explicit review hold;
it does not silently clear the hold or promise safe reuse of that old channel.
Retirement or recovery of that authority requires the original evidence and a
separately reviewed flow. Do not remove the old wallet database or master keys
as a way to repair this state.

Deploy the backend recovery-receipt support first, then update the agent and
protected custody/desktop together. Existing version-one receipts remain
accepted, but cannot establish the new automatic recovery provenance. Verify
recovery and the first separately approved small payment with a test wallet
before a clean-install mainnet acceptance run. No migration deletes wallet,
signature, allowance, or operation history.

### Fresh local installation through setup.sh

A fresh local/development installation can use the normal `scripts/setup.sh`
entry point even when its source contains uncommitted changes. The independent
human Terminal asks for `BUILD LOCAL` before capturing public source and building
its protected desktop bundle in a temporary directory. It excludes ignored and
private state, rejects links and unsafe files, and checks for changes during
capture. It does not reuse an old desktop binary. The final archive hash becomes
its installation revision and is independently checked by root staging. `INSTALL`
and administrator approval are still required; building grants no wallet or
spending permission. Production routing retains the committed-release requirement.

After a deliberate local uninstall, stale managed socket metadata may enter fresh
setup when the installation and service definition are absent. A prior attempt
that created only the expected accounts may resume after identity and home checks;
root independently verifies groups, sudo authority and ownership before reuse.
Existing installed private state remains refused by fresh setup. No account
password, UID or wallet state is reset. Existing installed versions retain the
existing update/recovery flow.

macOS may assign a different UID from the role-account UID requested by setup.
The installer validates the actual unique, non-root custody identity, its
separation from the agent, staff group, non-login shell, /var/empty home, absence
of privileged supplementary groups and lack of sudo authority. Policy and file
ownership use that validated actual UID; no numeric UID is silently rewritten.

For an existing local/development installation, `setup.sh` also offers
`BUILD LOCAL` when the checkout has edits. After building the frozen public
snapshot, it requires a separate `UPDATE` approval and uses the same transactional
code updater and rollback checks. `CONTINUE` retains installed code. Network and
spending-policy changes remain separate; dependency-lock changes still require
the explicitly reviewed runtime-upgrade workflow.

Recovery accounting uses the fixed channel-status endpoint with the current
challenge and optional exact `recovery=1` parameter. Both parent and isolated
HTTP helper validate that same request shape. Other parameters, redirects,
credential forwarding and unbounded responses remain refused. Failed native
recovery checks show the sanitized accounting reference without reporting
unverified escrow as empty.

Fresh-install recovery requires version 2 accounting. A legacy version 1 receipt
can describe channel credit, but cannot complete imported-funding reconciliation.
When the installation has no approved allowance, native refresh replaces a cached
v1 challenge with a fresh recovery request. An older backend returning v1 produces
`ACCOUNTING_RECOVERY_UNSUPPORTED`; it does not silently report successful recovery
or discard the retained allocation. Deploy/restart the recovery-capable backend
before the updated client. Recovery retains past charges and the complete escrow
commitment; a new budget can cover that existing commitment with zero new deposit.

The budget screen performs one read-only refresh on entry or wallet/network
change, preserves edited input across status updates and exposes a manual refresh
for expired evidence. It distinguishes missing permission from excess commitments,
missing funding evidence, unknown obligations and restricted channels. Approval
still rechecks exact reviewed amounts and requires explicit human consent.
