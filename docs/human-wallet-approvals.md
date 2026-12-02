# Guided human wallet approvals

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
The original setup window stays open with a check-again prompt. A yes answer
checks protected installation metadata, enrolled OS identities, custody sockets
and the running service; it never grants approval or starts wallet operations.
Failed checks remain in the loop. Quit stops only this observer. After a verified
installation, wallet setup continues in the separate restricted Terminal.

Root copies the reviewed archive and Python package into protected staging and
verifies the copies before execution. Privileged execution never reopens checkout
Python code. Existing mutable runtimes are rejected; changing their owner is not
proof of provenance. Only the pinned verified fresh package can be hardened.
Custom custody connections are preserved. A service/network mismatch stops before
installation; fresh setup never silently changes from Sepolia to mainnet.

The installed approval app opens as the enrolled human in their normal desktop.
The setup Terminal then switches to the restricted agent account and prepares
its clean workspace on port 9083. The human app stays separate. A per-human login job reopens it on future logins;
closing hides it and clears private dialogs, while a new request brings it back.
Explicit Quit stops desktop notifications, not custody synchronization. The restricted
setup polls public wallet/permission status; it never collects a recovery secret
or creates/imports a wallet. Existing installations without enrolled human
metadata require an explicit upgrade; setup never overwrites private state.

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
   and approval. Interactive setup resumes that same deposit ID after approval;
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
