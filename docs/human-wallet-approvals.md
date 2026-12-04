# Guided human wallet approvals

## Shared allowance allocation

Escrow funding allocates part of the active total allowance. A confirmed deposit
is not a tool charge. New standalone funding explicitly charges 0.000001 USDC
within the deposit. For example, a 20-USDC wallet with an 11-USDC allowance can
separately approve a 6-USDC deposit and that charge: after confirmation and
billing, wallet 14, tool charges 0, funding charges 0.000001, escrow allocation
5.999999, unallocated allowance 5. After verified tool charges of 0.10, the
allocation is 5.899999 and unallocated allowance remains 5. Collection does not
charge it again. These examples assume no other existing commitments.

Custody enforces the shared allocation before signing, including direct payments
outside escrow. Pending deposits hold capacity. Pending tools are included in
their escrow allocation, not added a second time. The existing per-payment,
gross lifetime-deposit, signature high-water, network and recipient checks still
apply. Unallocated capacity alone does not override a stricter existing guard.

Actual billed charges come from a fresh, challenge-bound MangroveAI accounting
receipt verified against the enrolled key. Agent reports cannot manufacture
charges or release capacity. Missing/expired billing evidence displays unavailable;
authorized exposure remains separately labeled and retained. The accounting
receipt is not proof that an older signature was revoked. Direct-payment billing
and late billed-charge refunds are not inferred from a batch-only receipt.

Manual balance refresh also attempts finalized-chain reconciliation of returned
escrow. It retains capacity covering old voucher exposure and never resets gross
signature history. A withdrawal request or promised refund is not a return.
Historical records lacking exact finality evidence remain held for recovery.

An unfinished request displays its saved amount with editing locked. Its Wallet
overview button leaves review without cancelling or editing the request. Manage
wallet & limits returns to that original review. Resume shows whether the request
is still blocked, waiting for the agent, awaiting acknowledgment, or ready for
exact deposit review. Preparation errors distinguish configuration readiness from
failure to link an already prepared deposit; neither permits a replacement.

Deposit-review failures now display an allowlisted diagnostic code and a fixed
explanation for the mismatched term, a missing review, a setup-state conflict,
refused delivery, or an unavailable custody connection. Raw exceptions, request
values, signatures and credentials are never included. These diagnostics retain
the original request and existing holds; they do not repair mismatched terms or
authorize a replacement. Older services and unexpected failures retain the
generic explanation rather than guessing a cause. After updating both custody
and the restricted client, Resume original setup refreshes the diagnosis under
the same saved request.

An unfinished request retains its saved amount. The human
may cancel only where custody proves the request is unapproved and unsigned;
custody permanently tombstones its nonce before the client retires its journal
row. A replacement has a new identity and exact review. Approved, signed,
submitted or uncertain operations keep their original recovery path. Finalized
expiry with an unused nonce can release allocation, never wall-clock expiry alone.

If an older unfinished plan has no linked deposit ID, resume preparation of its
original amount first. Once custody has the exact unsigned request, cancel it in
the human app and create the replacement amount. Do not clear the plan or edit a
journal to change 10 to 6. If preparation cannot recover its identity, retain the
plan for recovery; there is no automatic reset of uncertain financial state.

Previously unknown externally funded escrow creates a durable exposure hold.
Later deposits cannot erase that hold. Automatic release of such legacy holds
is not supported without reconciling their original funding evidence. A verified
batch receipt cannot establish actual direct-payment charges or net billed
refunds; those totals remain unavailable rather than displaying an invented zero.
Fresh signed accounting is required before new guided deposits or direct-payment
authorizations. During a backend outage, existing recovery identities are retained
and new allocation fails closed.

## Standalone funding with a disclosed charge

New setup plans fund escrow before client handoff. The human separately approves
(1) the total spending allowance and (2) the exact deposit with a 0.000001-USDC
funding charge taken from that deposit. This is a real charge for funding, not a
tool call. It does not increase the wallet debit beyond the approved deposit.
The dedicated channel-deposit endpoint uses a positive cumulative SDK voucher;
no tool dispatcher runs for this operation.

The SDK voucher signs a channel and cumulative amount, not a charge category.
The human app and normal service enforce fee disclosure; the dedicated backend
endpoint records its purpose. Existing permission to sign ordinary vouchers
remains subject to custody limits. This change does not add a cryptographic
proof of fee-purpose consent for a malicious client bypassing the normal flow.

The approval binds the deposit and fee terms. Custody checks the cumulative
voucher against fresh verified billing plus the one-unit fee, channel rules and
the existing per-payment limit. The backend independently confirms the exact
finalized deposit transaction before recording the fee, atomically and once.
A signed voucher or successful facilitator response alone is not a bill or final
funding confirmation. The agent requires both exact chain evidence and the
matching funding receipt before reporting completion.

Signed accounting separates funding charges from tool charges; its total still
includes both. Custody rejects decreases or inconsistent category totals.
Funding fees consume escrow allocation, not an additional unallocated allowance.
Later tools use available escrow under the unchanged payment guards.

Approval expires ten minutes after preparation. An uncertain submission retains
its original identity, encrypted proof, recovery token and holds. Status recovery
observes that operation without signing again or creating a replacement. An
explicit authenticated not-found response may permit resending the identical
saved proof while its authorization remains valid. Neither a timeout nor an
expiry timestamp proves nonpayment. Finalized-unused recovery does not revoke a
separately signed voucher or erase signing history.

Existing saved first-paid-tool and older zero-price requests retain their mode,
terms and recovery path; upgrades never attach this fee to an earlier approval.
The verification-only diagnostic remains separate, including its retained holds.

Unused escrow does not return automatically after 24 hours. The configured
24-hour withdrawal wait starts when withdrawal is initiated, followed by a
separate finalization transaction. A cooperative refund is another path, subject
to outstanding charges and existing authorization exposure.

Deploy the compatible MangroveAI backend and migrations 128 and 129 through the
normal migration service before updating custody and the restricted client.
Both sides must understand the funding states and categorized accounting.
Local tests do not submit transactions. The earlier Base Sepolia diagnostic
accepted the deposit-plus-fee at CDP verify and contract simulation, but neither
proved live settlement. Controlled live funding remains a separate user test.
This funding charge is not a statement about CDP transaction pricing or gas fees.

## Partial accounting display

A separate unresolved voucher must not hide balances verified for confirmed
funded channels. The UI labels these figures "verified channels only" and the
escrow card "Verified escrow (partial)". Overall accounting remains incomplete;
missing billing is never treated as zero. Stale receipts, mismatched wallets,
unconfirmed channels and channels under review do not supply these subtotals.
Existing authorization holds, allowance commitments and signing history are
unchanged. Display subtotals do not grant additional tool credit or relax payment
checks. Completion of the same setup automatically opens Wallet overview once;
ordinary refreshes do not repeatedly navigate away from the user's screen.

## Local payment recovery storage

The restricted client needs a separate local encryption key for prepared
requests, signatures and recovery tokens. Creating a wallet in custody does not
create that client key. After normal schema migration, remote-client startup
initializes the local key only for a provably empty, never-initialized store,
before any payment worker starts. The launcher's exact log, PID, fingerprint and
PID-only setup lock are allowed. APScheduler's unencrypted `job_state` records
are preserved and do not require a recovery key; other populated binary columns,
unknown files and encrypted state still block initialization. Upgrade tests cover
the four default persisted scheduler jobs as well as fresh startup. State paths resolve from the checkout root, as in `setup.sh`;
manual diagnostics must use that same working directory. The key is published atomically with private
permissions and is never a wallet signing key.

Existing keys are preserved. Missing keys with prior initialization, encrypted
database records or adjacent credential files stop startup for recovery; they
are never replaced. Payment preflight and decryption still cannot generate keys.
The new lifecycle marker migrates automatically through normal agent startup.

## Coordinated update and validation

Deploy the compatible backend accounting observation first, then perform the
human-approved protected custody update and restricted-client update. The normal
agent startup migration adds a terminal cancelled-deposit state without deleting
requests or encrypted payloads. Older client versions that do not understand
this state are not a supported downgrade; retain compatible recovery code.

Native synthetic UI tests and disposable database/socket tests do not establish
funded production acceptance. Before production enablement verify fresh macOS
installation, actual restricted-client startup, update interruption, separately
approved deposit, billed tools, collection, money return and restart recovery.
No installer action grants wallet, allowance or deposit approval.

## Security boundary

The restricted agent, custody service and enrolled human desktop use three
separate OS identities. The human keeps their ordinary desktop account. Setup
creates the agent and custody accounts after independent administrator consent;
users do not create them manually. Coding clients must run in the restricted
agent session. An unrestricted coding client running as the enrolled human can
exercise that human identity; this design does not claim to isolate such a client.

The human app uses installed root-owned Python/code and an administrator-owned
configuration. It connects to a separate Unix socket whose server identity it
verifies. Custody checks the kernel-reported human UID before parsing a request.
The agent socket accepts proposals and status only, never human approvals,
creation, import, backup display or confirmation. No localhost web approval API,
chat Boolean, bearer token or agent-writable policy grants human authority.

## Guided macOS setup

Run the interactive `scripts/setup.sh` in the reviewed committed checkout and
choose wallet access. Production is the default service, with no environment
selection prompt. Developers testing a fresh local installation explicitly run
`scripts/setup.sh --auth x402 --local-backend`; saved explicit connections are
preserved on reruns. Accept opening the separate administrator Terminal. That
window shows the service/network, source revision and hash, server public-key
pin, accounts and storage being installed before asking for INSTALL and OS
credentials. Installation alone grants no wallet/spending authority.
The original setup window observes installation completion automatically; it
checks the requested revision, enrolled identities, sockets and approval-app
readiness. Ctrl-C stops that observer without canceling the independent human
installation. No observer input grants wallet or payment approval.

Root copies the reviewed archive and Python package into protected staging and
verifies the copies before execution. Privileged execution never reopens checkout
Python code. Existing mutable runtimes are rejected; changing their owner is not
proof of provenance. Only the pinned verified fresh package can be hardened.
Custom custody connections are preserved. A service/network mismatch stops before
installation; fresh setup never silently changes from Sepolia to mainnet.

The setup Terminal switches to the restricted agent account and prepares its
workspace through the common restricted payment launcher. Fresh installations
choose an available loopback port from 9082 through 9102; reruns preserve the saved
port. The installed approval app then opens as the enrolled human in their normal
desktop. The human app stays separate. A per-human login job reopens it on future logins;
closing hides it and clears private dialogs, while a new request brings it back.
Explicit Quit stops desktop notifications, not custody synchronization. The restricted
setup offers Observe wallet setup or Finish later and reads public status only;
the background worker owns previously approved progress. It never collects a recovery secret
or creates/imports a wallet. Existing installations without enrolled human
metadata require an explicit upgrade; setup never overwrites private state.
The protected snapshot adapter retains existing workspace paths and uses reviewed
source manifests for updates. It shares configuration/startup with the published
Git launcher rather than migrating live journals into a new checkout. Guided
installation is macOS-only; Windows custody remains deferred.

## Confirmation dialogs

Financial confirmations use a bounded window with a scrollable summary and
always-visible Cancel and approval buttons. Escrow summaries show the exact
amount, wallet, network, recipient, contract, delay and expiry. The full original
request remains available in a separate Technical details tab. Escape or closing
the window cancels the confirmation without approving or rejecting the request.
Approval buttons name the deposit amount; custody still validates the original
request identity, revision and expiry before accepting a human decision.

## Separate human decisions

1. Create or import a wallet in the human app. The default is Base Sepolia.
2. Display/save the backup and separately confirm it. Secrets travel only over
   the authenticated human socket into the human app; they never enter chat,
   the agent API, server audit records, command arguments or exception output.
3. Review initial payment permissions: wallet, network, service, recipient,
   per-payment/total allowance, payment methods and escrow ceilings/withdrawal
   delay. No policy-file editing is needed. Both payment and deposit allowances
   stay zero until the server acknowledges the same approved spending receipt.
4. Select the approved public wallet in setup. Setup mirrors the human-approved
   payment mode/limit without resetting usage or periods.
5. If funding is needed, choose an amount. The prepared exact escrow request
   appears automatically in the human window. Each deposit needs its own review
   and approval, including the disclosed funding charge. New plans submit that same
   deposit ID through the dedicated funding operation;
   rejection, expiry, interruption or unknown outcome never creates a replacement.
   Explicit prepare-only commands do not submit automatically.

Storage supports additional wallet creation/import. Initial payer enrollment
can replace the selected payment wallet only through fresh human review, retains
shared lifetime usage, and refuses to silently replace legacy administrator
payment rules. Trading/router/gas/marketplace permissions are not broadened.

## Later limit changes and recovery

Chat calls `x402_spending_limit_request` with a UUID and exact USDC total. The
human app discovers it automatically; only the human can approve/reject. A total
allowance of 25 USDC with 7 already authorized leaves 18. Increasing it does not
reset spending or deposit funds. Existing per-payment/recipient/channel guards
remain in force. Status is available through `x402_spending_limit_status`.
The old reset endpoint returns 410; the legacy reset MCP tool always refuses.

Custody verifies signed server acknowledgments before activating a change.
Already-approved receipts and public audit events synchronize in the daemon even
when the app is closed. Retries preserve exact identities and back off. Repeated
failures become visible needs-review conditions; human retry is explicit. Only
a signed terminal rejection permits abandoning an uncertain spending receipt.
Drain pending receipts before coordinated signing-key/pin changes. Existing
signatures/exposure are never erased or retroactively revoked by lowering a cap.

## Server records and deployment

Deploy MangroveAI through its normal migration service (migration 126). Provision
WALLET_APPROVAL_RECEIPT_SIGNING_KEY in its secret resolver. The public-key endpoint
returns public enrollment metadata: the public key, origin, network and payment
terms, signed by the server. Setup enrolls a key from the
reviewed HTTPS service using system TLS verification without redirects/proxies.
LOCAL HTTP requires a public key independently supplied by the human. Setup sends
a fresh challenge and retains the signed service metadata in protected configuration.
Custody verifies that signature, pin, recipient, network, origin and withdrawal
terms before presenting initial payment permissions. Echoing a known public key
from a fake local server cannot authorize an attacker-selected recipient. No private server key is
copied to custody. Missing/mismatched configuration refuses activation.

Spending receipts are wallet-signed. Installation, wallet, backup, enrollment and
escrow events use a protected per-install device identity and durable outbox.
The server stores append-only records and signs acknowledgments. Public audit
records are labelled self_enrolled_device: they do not prove tenant identity,
OS integrity or human presence to the server, and never grant paid-tool access.
Passwords, recovery keys, import tokens and arbitrary payloads are excluded.
MangroveAI's pricing, payment verification and escrow accounting remain authoritative.

## Platform acceptance

POSIX custody/human transport supports macOS and Linux. The automatic account,
runtime and desktop handoff in this change is macOS-specific. Windows remains
unsupported and fails closed; it needs a native service/SID/UAC installation and
transport implementation, not removal of the isolation checks. Linux uses its
existing administrator installer with explicit human enrollment.

Synthetic crypto, socket, database and PTY tests do not prove native installation.
Before release, perform the full macOS install on a clean test host: confirm the
human desktop opens; the restricted agent is denied on the human socket; wallet
backup stays in the human app; service and desktop restarts preserve pending
requests; and approval/rejection/outage paths behave as described. No funded
mainnet acceptance is implied by these tests.

## Receipt transport deadline

Spending and audit delivery use a fixed helper from the protected installation,
started with the installed Python `-I` and a minimal environment. Only the public
signed envelope is sent through stdin; no wallet key, password, database handle
or application configuration is passed to the helper. It uses normal TLS
verification, ignores proxy environment variables, refuses redirects and compressed
responses, and caps acknowledgments at 16 KiB. A parent wall-clock deadline kills
and reaps the helper, including stalled DNS and trickling HTTP responses: ten
seconds for spending delivery and three seconds per audit event, plus bounded
termination cleanup. A timeout preserves the same pending receipt and never
activates a larger allowance.

## Updating the first installed approval window layout

The first installed UI could clip action buttons below its details panels. The
layout fix reserves action rows and scrolls long details. Updating the checkout
alone does not update the protected installed copy.

For that specific installed version, run `./scripts/update-custody-layout.command`
from the reviewed checkout in your own Terminal. Close private backup/import
windows and let ongoing actions finish first. Review the disclosure, type UPDATE,
and authorize the OS installation prompt. The helper verifies the committed new
UI hash and the known installed old hash, stages and rechecks the copy under
root ownership, atomically replaces only `approval_ui.py`, and restarts the
human desktop job. Other installed versions are refused. This is a narrow UI
patch, not a general custody updater; it does not change wallets, policy,
configuration, database records or the custody service.

Verify Spending permissions at the minimum window size: Refresh, Approve exact
change, Reject and Retry original synchronization must all remain visible.
Select the existing approved/pending request and retry that same request if
needed. Do not create a replacement to recover an uncertain result. Escrow
funding must show its action controls and an explanatory empty state when no
request exists. Layout correction does not itself resolve receipt delivery.
