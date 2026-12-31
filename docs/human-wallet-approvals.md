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

1. Create or import a wallet on the protected active network. Production and dev use Base Mainnet only; a local backend starts on Base Sepolia.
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

## Updating the desktop wallet

The old Python dashboard and its one-file layout updater are removed. Install
an entire reviewed wallet release (or the reviewed local-candidate package for
local testing), preserving custody state through the standard updater. Setup
opens the Tauri wallet; private create/import/backup dialogs remain Python and
retain independent human authorization. Updating source alone does not update
the protected installed copy. Never use a replacement payment to recover an
uncertain original request.

## Existing independent terminal interface

## Protected installation and human access

The administrator installs reviewed code with `scripts/install-custody.py`, using
`--custody-user`, `--agent-user` and `--human-user` for three distinct non-root
accounts. The agent account must have no administrative, container, debugger or
human-session access. Run the installer only in the independent administrator
session. It never starts a daemon or grants payment permission.

Existing installations require an explicit reviewed upgrade of protected code.
The administrator enrolls `human_uid` and a distinct `human_socket_path` beside
`socket_path` in root-owned policy. Do not replace runtime databases, keys or
recovery journals. Without human enrollment the human endpoint stays disabled;
legacy administrator backup/import commands remain available.

In the enrolled human's independent terminal, use the installed immutable
Python and script, for example on Linux:

```sh
/opt/mangrove-custody/.venv/bin/python -I /opt/mangrove-custody/scripts/custody-human.py --config /etc/mangrove-custody/policy.json create
```

`create` follows the protected active network. `--mainnet` refuses a Sepolia
profile rather than switching it. The command displays the network before confirmation.
It returns only the public address. Save and confirm its backup through the
existing independent custody administrator `backup ADDRESS` and
`confirm-backup ADDRESS` commands documented in [custody](custody.md). Import
continues through the administrator's hidden prompt. The approval terminal never
accepts or prints wallet secrets. The general agent must not run these commands,
record their output, or elevate to either protected identity.

## Enrollment and spending

Before enrollment the administrator must pin the service's Ed25519 public key
as `policy.approval_receipt_public_key` and configure `CUSTODY_SERVICE_METADATA`
with independently verified, signed service enrollment metadata. Protected origin,
network, recipient, receiver authority, withdrawal delay and challenge must match.
An unverified key supplied by a local service is not a trust anchor. Missing or
mismatched metadata fails closed. This split does not automate key provisioning.

The human terminal supports:

- `enroll ADDRESS --per-payment MICRO_USDC --total MICRO_USDC`: display exact
  permissions, obtain human confirmation, verify accounting, and synchronize the
  signed spending receipt. One USDC is 1,000,000 micro-USDC.
- `requests`: inspect pending requests.
- `approve UUID` or `reject UUID`: display the current request and submit the
  exact reviewed revision only after confirmation.
- `refresh ADDRESS --chain-id 84532`: obtain read-only signed accounting; it
  cannot pay, deposit, release uncertain holds or grant permission.
- `sync UUID`: explicitly retry a previously approved receipt using its identity.
- `audit` and `audit-retry`: inspect or explicitly retry durable public audit events.

The agent uses `x402_spending_limit_request` with a stable UUID and an exact USDC
string, then `x402_spending_limit_status`. A limit is lifetime authority including
previous usage, not a fresh budget period. The old reset tool and HTTP reset route
refuse. The local ledger mirrors acknowledged custody policy without erasing
history. Network uncertainty retains the original approval and receipt identity.

Payment and deposit limits stay inactive until custody verifies the signed server
acknowledgment and accounting baseline. Wallet/channel scopes remain separate;
deposits allocate allowance and vouchers consume that allocation without counting
it twice. Uncertain signatures retain their holds. Lower limits cannot erase
existing commitments. Legacy administrator-authored payment rules are not silently
replaced by enrollment.

## Audit and deferred features

With `policy.audit_enabled` set to true by the administrator, the daemon persists
public events, signs them with its protected device identity, and retries delivery
independently of the human client. Failed delivery does not rerun completed wallet
actions. Secret fields are excluded. Device signatures attest neither OS integrity
nor human presence to the backend and grant no spending authority.

Backend approval/accounting support is in merged B3 (custody migrations 128–133).
Deploy through normal backend procedures; these commands do not run migrations.

Guided funding orchestration, authority correction, external-funding recovery,
verification tools and the native desktop/install flow remain deferred. Their
routes are not registered. This core includes exact escrow records and bounded
read-only allocation evidence needed by its guards. It never automatically creates
a replacement payment or funds escrow after approval.

## Free status and initial allowance

The free agent `status` and authenticated `x402_spend_status` refresh public wallet
metadata and read acknowledged custody spending policy before returning. These
unsigned reads do not sign SIWX, refresh remote accounting, make paid calls,
request approval, or deposit funds. The first read can therefore show a wallet
and approved allowance without an earlier paid call. Repeated reads preserve the
budget period, reservations and payment history. Pending approval is not active
policy. API-key and OAuth discovery do not read the x402 budget.

`wallets_status` distinguishes `loaded`, confirmed `absent`, `uninitialized`
(no custody source yet), and `unavailable` (refresh failed). During an outage,
cached wallet metadata and the last local budget remain visible with an
unavailable marker; an empty cache is not evidence of no wallet. Authenticated
status identifies only the configured payer. Free discovery omits wallet,
approval and payment identifiers.

`custody_allowance.total_limit_micro_usd` is lifetime permission;
`custody_allowance.remaining_micro_usd` is custody's current remaining permission.
The top-level `cap_usd` and `remaining_usd` describe the local reporting period,
with `cap_source` distinguishing configuration/defaults from synchronized
permission. `policy_status` records this read's result and `policy_initialized`
indicates whether the agent has ever mirrored an acknowledged approval.

An approved 5 USDC is not proof of 5 USDC in escrow. For example, independently
verified funding may show a 0.000001 USDC funding charge and 4.999999 USDC usable
escrow; a 0.005 USDC reservation would leave 4.994999 USDC available there. The
unsigned spending-policy response does not supply that escrow accounting, so
these status surfaces report `escrow_balance_status: not_checked`. They never
infer an escrow balance or funding fee from permission or the local cap.
