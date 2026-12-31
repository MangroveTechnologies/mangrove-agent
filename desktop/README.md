# Mangrove desktop — batch 6 candidate

Tauri 2 + React/TypeScript with the approved top navigation and Mangrove logo.
Wallet & limits now has an editable Wallet → Budget → Escrow → Review flow.
Confirmed backups have no redundant confirmation button. Status messages link
to relevant screens; a healthy wallet has no generic protected-window button.
Creation, import, secret backup display and backup confirmation use in-app
protected dialogs on Wallets. Empty network profiles open this page automatically. Real wallet selection uses the existing
custody selection protocol, with context-token checks and agent acknowledgement.
Original-request review/recovery and verified channel selection are now available
in History and Escrow. See [batch 6 acceptance](BATCH6-ACCEPTANCE.md) for the
remaining installation and live acceptance gates.

## Local acceptance

Nothing is installed, committed, or connected to real funds. Default builds,
including release builds, use sample data only. Close the previous preview and
open the rebuilt `src-tauri/target/debug/bundle/macos/Mangrove Wallet Preview.app`.
For development run `./scripts/run-wallet-preview.sh` from the repository root.
The script detects the workspace-local Rust toolchain.

1. Overview: Mangrove logo, wallet 12 USDC, tool credit 4.5 USDC, remaining budget
   7.5 USDC. The existing lifetime custody limit is 10, including 2.5 already spent.
2. Wallets: both sample wallets say Backup confirmed; neither shows Confirm
   backup. Only the other wallet offers Use for payments. No generic protected
   window button appears in a healthy status notification.
3. Wallet & limits → Continue: enter 17. Continue refuses: maximum verified funds
   are 16.5 (12 in wallet + 4.5 escrow). Enter 4: existing reservations require at
   least 4.5. Enter 12: continue. Typing stays focused through status refreshes.
4. Choose no new deposit → Review setup: budget 12, deposit 0. Details explain
   lifetime limit 14.5 = 2.5 already spent + 12 remaining. Cancel changes leaves
   balances and approved limit untouched.
5. Enter budget 9, then Add funds and deposit 5: review refuses because existing
   escrow 4.5 + deposit 5 exceeds 9. Enter budget 12 and deposit 5: review shows
   planned wallet 7 and planned escrow 9.499999, including the 0.000001 funding fee.
6. Simulate budget approval: acknowledgement precedes the separate exact deposit
   screen. Wallet money stays unchanged until Simulate deposit approval. Then
   check status; overview/Refresh shows wallet 7 and tool credit 9.499999. These
   are sample state changes only, discarded when the preview process is closed.
7. Refresh failure, expired accounting, reviewed escrow, wallet switching, and
   the 70-second no-balance-poll check remain available in Next refresh. A failed
   read never becomes zero or permits approval. Zero funds guides funding first.
8. Resize and keyboard-test the screens. Close/reopen resets sample data. No
   Docker, custody service, or Python wallet restart is needed.

Run `npm run build`, `npm test`, and `npm run typecheck` in this directory.
Run `cargo test --manifest-path src-tauri/Cargo.toml` and the same command with
`--features installed-custody` to verify both debug configurations reject live
custody, including every setup decision.

## Budget semantics and custody boundary

Remaining budget includes existing escrow but excludes verified past charges.
Custody translates it to its existing lifetime total: actual spent + remaining
budget. It never resets signing usage, direct exposure, commitments, or holds.
The maximum is verified wallet cash + existing escrow; the minimum retains
existing commitments and independent signing exposure. Unknown accounting,
unresolved holds, pending deposits, or a restricted selected channel prevent
this new budget flow. No zero substitution is permitted.

Preparing a review and approving it explicitly reread authoritative funds and
revalidate the existing policy. These are user-triggered checks, not idle balance
polls. The exact saved summary and review digest bind the budget, wallet, network,
service, channel, funds, and lifetime total. Changed terms require new review.
Acknowledgement and funding remain separate. Funding approval binds the original
request identifier and revision, including the contract, recipient, token,
expiry, withdrawal delay, and funding charge. Uncertain outcomes use the original
request; no blind repeat or replacement is issued.

The optional `installed-custody` feature remains **prepared, not installed or
live-tested**. It refuses every debug build and requires a root-owned immutable
macOS executable, Python runtime, launcher, and policy in a release build. The
launcher reuses the authenticated human socket and existing custody methods.
Windows UI portability does not imply Windows custody support.

Eight native commands are allowlisted to the local main window: `desktop_mode`,
`read_snapshot`, `refresh_balances`, `open_protected_ui`, `wallet_setup`, `wallet_action`, `wallet_manage`, `private_wallet_action`.
The setup command is a closed typed enum (read, prepare, approve, cancel, retry,
exact deposit), never arbitrary RPC. Payloads use bounded stdin; only allowlisted
public review data returns through public commands. A separate private command
carries import input and recovery output only within the protected app. The
WebView has no filesystem, shell, HTTP, or generic signing API. Requests are serialized, with no automatic retry of
approval calls. CSP excludes remote application content.

The legacy Python dashboard, its theme and wallet picker have been removed.
Protected operations live in `human_approvals.py`; in-app private operations
use the headless `desktop_wallet.py` adapter. Legacy administrator fallback
helpers retain `private_ui.py`. The service and public
desktop adapters do not import Tk. The protected `custody-approval.py` startup
entry opens only the installed Tauri bundle and refuses a missing/unsafe bundle.
The old administrator dashboard command and one-file layout patch are retired.
Native startup acceptance and release signing/notarization remain required.



## Batch 5 local wallet-management checks

Default builds still cannot contact installed custody. All new local wallet
operations change sample metadata only; no keys are generated or accepted.

1. Wallets → Create wallet → Cancel: no new wallet and no selected-wallet change.
2. Create wallet → Create sample wallet: Wallet 3 appears with Backup needed.
   Existing balances and the selected payment wallet remain unchanged.
3. View recovery phrase: the preview explains the separate private surface and
   displays no real phrase. Escape/Cancel closes it. Confirm backup requires its
   independent-backup checkbox. After confirmation, the button disappears.
4. Use for payments: the new wallet shows verified zero balances and zero budget.
   Wallet & limits guides funding first. No previous wallet funds carry across.
5. Set Next refresh to Funds received in wallet, then Refresh balance. It shows
   12 USDC cash and zero escrow. Set a budget and review a deposit using batch 4.
6. Switch back to the original wallet: its balances return; acknowledgement is
   briefly pending before readiness. Unfinished approvals still prevent switching.
7. Import wallet opens a sample-only explanation with no key/phrase field. After
   the backup acknowledgement, Import sample wallet adds an empty sample wallet.
   Backup confirmation remains a separate action. Double clicks create only one.
8. Reviewed/restricted escrow offers review, not new funding. Waiting-for-agent
   and failed-sync states never claim readiness. Status polling does not repeat
   balance reads. Wallet dropdown remains enlarged; logo stays left of Overview.

## Private surfaces and remaining migration

`wallet_action` carries public selection and acknowledgement only. Its legacy
private operations fail closed. `private_wallet_action` is a separate typed
protocol for create, import, backup and confirm. Only the bundled main window
of a release installed-custody build can invoke it. The native bridge checks
root-owned code/runtime/policy and uses bounded anonymous stdin/stdout pipes to
the fixed headless Python adapter. The adapter authenticates the enrolled human
UID and rechecks active chain and wallet ownership. No private data is passed
through argv, files, public snapshots, agent endpoints or the remote backend.
The existing custody service continues to generate, store and use wallet keys.

Import is masked, has autocomplete/spellcheck disabled, and clears on submit,
blur, cancellation and unmount. Backup requires a separate explicit action,
starts masked, and clears after 60 seconds, blur or close. Late private results
are discarded after focus/profile changes. No clipboard copy feature is offered.
Developer tools remain disabled. `tauri.protected.conf.json` sets
`contentProtected` to `true` for the installed wallet window, including private
input and recovery display.
These controls do not guarantee erasure of immutable strings from JavaScript,
Python or native IPC memory, or protection against a compromised human account.
The protected WebView is now part of the trusted secret-handling boundary.
There is no remote content, telemetry or secret logging in this path. Public
snapshots continue to reject secret fields. Preview builds offer sample actions
only, and cannot invoke live private commands. Uncertain mutations are never
retried automatically; check the inventory before submitting another action.

Network and wallet ownership are rechecked at submission. `guided_select_checked`
validates the displayed selection token under custody's dispatch lock before
using the existing selection, pending-approval, and acknowledgement guards.
Selection requests a balance read once; idle status reads do not fetch balances.
Wallet lists exclude wallets on another network or with unknown network metadata.

Installed acceptance must be completed by the human in the protected app.
Synthetic tests do not exercise real keys. Legacy Tk helpers remain for existing
independent administrator fallback workflows; the Tauri wallet never launches them.

The two focused private-dialog tests can run without installed custody:

```bash
MANGROVE_NATIVE_UI_TEST=1 PYTHONPATH=server /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 -m unittest discover -s server/tests/native -p test_desktop_private.py -v
```

Run that command from the repository root. It opens temporary test windows and
uses fake controllers and an invalid synthetic secret marker. No interaction is
required; import masking/confirmation/single submission and masked recovery
reveal are checked automatically. A Python build with Tk and desktop access is
required; the server's Homebrew Python virtual environment may not include Tk.

### Optional development controls

The normal window shows only the logo and main navigation above the page.
The scenario selector and balance-read counter are hidden by default and excluded
from production builds. For synthetic scenario testing, run
`VITE_PREVIEW_CONTROLS=1 npm run desktop:dev` from this directory.
The local preview remains identified in its window title and footer; hiding test
controls does not connect it to real custody.

### Notifications and restricted Claude launcher

The status banner can be dismissed for its current wallet and status. A changed
wallet, acknowledgement token, error, or notification brings the current banner
back; dismissing never changes custody readiness. Open Claude appears at the right
of the navigation bar and requires an acknowledged, backed-up wallet with current
verified tool credit and no blocking reasons. Each click rechecks context and
custody readiness before the existing immutable restricted-Terminal launcher runs.
Sample mode only simulates the handoff and never opens a real Terminal.

### Accounting expiry does not trigger wallet refresh

Refresh scheduling uses custody's stable selection token, not presence in the
verified channel inventory. Expired accounting removes channels from that inventory
but does not change the selected wallet/channel. Idle expiry and receipt renewal
must not fetch balances or advance Wallet checked. Accounting remains unverified
until a fresh receipt arrives; payment and launch checks still fail closed.
Regression coverage simulates expiry over more than five minutes and verifies
that an explicit refresh still adds exactly one balance read.

Background status reads do not disable Open Claude for an already eligible wallet.
An actual wallet switch or explicit balance refresh still waits for completion,
and an unacknowledged/ineligible wallet remains disabled. The launcher revalidates
custody context at click time. Tests cover eligible → empty → eligible switching.

## Complete release packaging

Normal guided fresh installation and code update build the protected Tauri app
from the exact clean Git revision, before administrator authorization or service
changes. This requires npm, Rust, and macOS build tools on the build host. npm
uses the package lock and Cargo uses `--locked`; a failed build cannot replace the
installed application. Setup checks these tools before packaging and reports the
specific missing or broken prerequisite. It preserves working PATH and explicit
Rust home settings, recognizes Homebrew Node locations and the user's Cargo bin,
and can reuse the workspace `.mangrove-build-tools` toolchain used by the preview.
Resolved settings apply only to unprivileged build subprocesses; login files and
the administrator installation environment are not changed.

When prerequisites are missing or broken, guided setup lists the exact official
URLs, pinned versions and SHA-256 hashes and requires `INSTALL TOOLS` in the human
macOS Terminal before downloading or installing anything. Node 22.24.0 and Rust
1.100.1 are installed without sudo under `~/.mangrove-build-tools` in private,
versioned directories. Downloads use HTTPS and must match the hashes in source
before extraction or execution. Rust uses its standalone installer, with no
additional installer downloads or shell profile changes. Completed managed tools
take precedence for this build only; existing installations are not overwritten.
An exclusive installation lock prevents concurrent installs. Newly installed
Node/npm and Rust commands each get a bounded 180-second first-start version
check; ordinary checks allow 30 seconds. Neutral progress appears every 15 seconds
while a check is pending. A slow launch does not prove macOS scanning is responsible.

Failed downloads, installers and nonzero version checks remove their temporary
files. If a completed, checksum-verified installation reaches the version-check
timeout, setup preserves its directory with a private `.pending-validation` marker.
The next run rechecks all commands with the first-start grace before using that
candidate; a timeout is never treated as validation. Completed tools are reused
without another download or approval. Slow existing tools stop with retry guidance
instead of requesting replacement installation. Rerun `scripts/setup.sh` from the
same checkout; do not remove the tools to retry a slow check.

Missing Apple Command Line Tools opens Apple's installer after that same approval
and stops setup. Complete the system dialog, then rerun `scripts/setup.sh`; setup
checks completion before continuing. No prerequisite failure reaches custody
installation or service updates. CI and other direct archive builders do not
install tools automatically. Both guided paths use `scripts/wallet_release.py` to validate the
bundle identity, executable, protected release configuration, executable digest,
and private-dialog resources. Root staging revalidates the approved artifact
before creating accounts or stopping services. Verification metadata stays beside
the app, so it does not modify signed bundle resources.

Local uncommitted candidates still use `wallet-local-update.py`; rebuild the
protected app before packaging. Its release probe exits without opening a window
or contacting custody. Source archives alone and preview/debug builds cannot
satisfy release validation. Developer ID signing, notarization, native fresh
installation, and installed upgrade/rollback acceptance remain release gates.
The current release workflow does not distribute a signed, notarized prebuilt
wallet. This source-build setup still requires developer tools; automatic tool
discovery does not replace that production distribution work.

History pages are scoped to the selected wallet and network before the storage
limit, and use stable row cursors to reach older original requests. Reviewing a
deposit resolves its exact original identifier directly. History also shows
installation-wide audit delivery counts. Human retry preserves the signed event
and resumes eligible delivery failures; conflicts, malformed local events, and
changed configuration remain blocked for independent review.

## Deposit recovery and Claude handoff

Opening the restricted Claude Terminal checks the protected human identity,
selected wallet context, backup, current agent acknowledgement, positive active
allowance, positive per-payment permission and fresh usable selected-channel
credit. Missing/expired accounting, exhausted permission, restricted/reserved
credit and submitted-only deposits fail closed. Wallet cash may be zero when
usable escrow is positive. Opening Claude does not authorize a payment; every
paid call independently rechecks custody and backend admission.

For provisional credit, the backend-signed accounting must admit the channel
and carry inclusion evidence no older than 60 seconds. The custody launch gate
also rechecks the original approved deposit transaction against the canonical
chain and checks receipt/selection freshness again afterward. This check runs
both before opening Terminal and in Terminal preflight; direct invocation of
the handoff cannot skip it. UI plan labels never authorize launch.

Setup failure diagnostics are allowlisted public codes and messages. The Escrow
page distinguishes a saved pending request from confirmed credit. Canonically
included deposits show finalizing; provisional admission still requires current
verified evidence and the backend feature flag.

Recovery of an unlinked deposit first reads the exact retained agent journal
entry for the saved channel, wallet, chain, amount and funding mode. It redelivers
the original review ID without modifying ciphertext, nonce, deadline, approval
or holds. Expired approvals remain expired and require explicit human handling;
no automatic renewal, cancellation or replacement is performed by this path.
Duplicate prepared notifications cannot regress an already-linked operation,
and late phase-bound errors cannot overwrite a newer phase. After installing,
use the original setup’s recovery control and review its returned status.

### Cooperative escrow returns

The protected Escrow screen offers a separate exact review and human approval
for returning unused USDC to the original payment wallet. Custody retains the
original intent, channel, amount, approval digest, transition history and refund
ID across restarts. The agent may progress that approved operation but cannot
mark it complete: custody verifies the exact finalized refund and USDC transfer
independently. New spending on that channel pauses immediately at approval;
other channels retain their own policy checks.

Normal pending finality is checked at most once per minute for a two-hour
window. Five consecutive failures or expiry of that window moves the request to
explicit review. Recover original return renews observation of the same request;
it does not create another refund or erase holds. Unsigned draft reviews can be
cancelled immediately. Before custody acknowledges a prepared refund, the human
may request cancellation: custody first fences that acknowledgement, then the
agent durably records a cancellation tombstone before the channel restriction
is released. Original unsigned rows and ciphertext remain stored in a cancelled state; the
separate cancellation fence retains its timestamp.
After prepared acknowledgement, local agent assertions cannot cancel the return;
its identity, evidence and holds remain until verified completion. SQLite migration
029 atomically rebuilds the same refund columns to accept the cancelled state,
adds the cancellation-fence table and updates the pending-refund index without
removing original records. It is safe to repeat after interruption and runs through
the normal agent migration workflow.

Historical returns initiated through the terminal still use their original
terminal recovery workflow. The independent on-chain escape withdrawal also
remains an administrator workflow with gas and withdrawal-delay requirements;
native escape signing is not implemented. These limitations are shown in the
wallet rather than silently creating replacement operations.
