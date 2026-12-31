# Payment operations and reconciliation

Payment uncertainty belongs to one operation. It never pauses a wallet or network.
New independent requests can proceed immediately if their price fits the remaining
budget. Every uncertain signed
amount remains counted; time passing, a timeout, HTTP rejection, restart, or a
server replay-cache entry never releases money.

## Identity and recovery

HTTP callers can provide a UUID in `X-Payment-Operation-Id`. Reuse it for retries
of the same exact request. Reusing it with changed method, URL, body, payer or
network is rejected. Without a caller ID, the agent assigns one and uses a digest
of those fields to recognize identical pending work. Completed calls without an
explicit ID are new operations on the next invocation. This fallback cannot infer
whether differently worded/parameterized requests represent the same business
intent; callers must carry the same operation ID through a logical retry.

The agent keeps a durable SQLite record for each operation and links its
reservations to it. Claiming an operation and reserving its payment use IMMEDIATE
transactions. An operation can have only one outstanding authorization. Requests
for different operations share only the existing atomic spending-cap check.

Before a signed HTTP request is sent, its payment header and a random 256-bit
`X-Payment-Recovery-Token` are encrypted with the
existing wallet master key and persisted. Neither a private key nor a plaintext
signature is stored in the operation record. The request URL/body are represented
by a digest; completed results are also encrypted. Missing encryption keys fail
closed without generating replacements. Preserve the database and original
master key together when backing up or moving the agent.

A receiver advertising `X-Payment-Idempotency: v1` supports recovery of the exact
original signed request. A user-triggered retry may resend that same proof to
retrieve the stored result or current operation status. The receiver requires the
separate recovery token and stores only its digest: public on-chain payment
signatures alone cannot unlock cached responses. Legacy callers without a
recovery token cannot retrieve cached results. It does not create a new
nonce, reserve more money, or repeat settlement. Receivers without that capability
leave the operation pending for reconciliation instead of receiving automatic
replacement payments. No purchase retry is scheduled in the background.

The synchronous Mangrove SDK transport ([details](x402-sync-transport.md)), the
explicit async HTTP payer and the MCP payer ([details](remote-mcp-payments.md)) all use
this policy. The local `hello_mangrove` demo tool deduplicates pending operations but
has no result-recovery contract; an uncertain demo operation requires reconciliation.
The MangroveAI receiver deduplicates exact signed tool calls and recovers stored
results independently of JSON-RPC request IDs.

## Payment versus fulfillment

A confirmed payment can coexist with unfinished execution. A receiver's
`X-Payment-Operation-State: pending` response must not become the final cached
result, even when it includes a successful payment receipt. The agent records the
charge and keeps the operation recoverable. `X402_PAYMENT_UNCERTAIN` includes
`operation_id`, reservation IDs and a `payment_state`; `retry_payment: false`
means no replacement authorization, not a ban on unrelated requests.

The error message distinguishes an unresolved authorization from a confirmed
payment whose result is pending. A pending MCP receipt settles the local charge
while preserving the original operation for recovery; it does not release budget
or authorize a replacement payment.

`x402_spend_status` exposes pending operation IDs and their pending/settled amounts
in integer micro-USDC, plus unresolved payer/network groups across all periods.
The compatibility fields `payment_pauses: []` and `payment_pause_seconds: 0`
explicitly indicate that no wallet pause is active. `spent_usd` still includes
pending amounts in the current budget period. An explicitly authorized budget
reset retains its existing semantics of granting a new period; it never deletes
historical reservations or clears a pending operation's identity.

## Safe diagnostics and amounts

An HTTP 503 describes the failed request, not its payment outcome. For example,
an unknown 503 after a $0.005 authorization leaves one original operation and
$0.005 unresolved; it does not establish a $0.005 charge, a refund, or permission
to pay again. State the failed action and observed status. If no specific safe
reason is available, say so without guessing why the service failed.

Uncertain errors retain `upstream_status`, a safe `upstream_error` code and a
separate `upstream_reason`. Each code has a corresponding `_status` field:
`recognized` means an allowlisted value; `missing` means absent or empty;
`redacted` means a supplied value was withheld; `unreadable` means the response
could not be decoded as a bounded object. Redacted covers both new unknown codes
and potentially sensitive text; it does not claim the text contained a secret.
The literal allowlisted reason `unknown` still provides no specific explanation.
A correlation UUID is safe context, never proof of settlement.

Only these sanitized fields and their observation time are stored with the
operation. Pending-operation status retains them across restarts, together with
`payment_scheme`, `channel_id`, `channel_blocked`, and
`recovery_action: recover_original_operation`. Payment ledger rows include
`operation_id`. A later failed status read may update the diagnostic; a local
repeat with no new upstream evidence preserves it. Diagnostics are observations,
not recovery permissions. Older operations may have no diagnostic record.

`uncertain_reserved_usd` reports unresolved exact authorizations plus pending
batch request amounts. `batch.charged_usd` reports verified batch charges;
`batch.signed_exposure_usd` reports retained signing exposure. Legacy
`reserved_usd` includes retained batch exposure even after a verified zero-charge
result, so it is not a bill or a count of unresolved requests. A new batch request
can reserve channel capacity against existing signed exposure without adding
more signing exposure. These amounts overlap and must not be added together.
The protected wallet's custody accounting remains authoritative for its own
available credit, escrow, deposits and approvals.

A verified paid failure and an unknown payment require different descriptions:
report a charge only when supported by its matching receipt. An authoritative
zero-charge batch result resolves that request but does not erase the retained
voucher. Recover paid, zero-charge and still-pending outcomes through the same
original identity; never apply exact EIP-3009 expiry rules to a batch voucher,
make a replacement deposit, or authorize a fresh paid execution as recovery.

## Background reconciliation

Configure `X402_RECONCILIATION_RPC_URLS` in the agent's environment JSON as a mapping
from `eip155:8453` and/or `eip155:84532` to operator-approved RPC URLs. For example:

```json
{
  "X402_RECONCILIATION_RPC_URLS": {
    "eip155:8453": "https://YOUR_BASE_RPC_PROVIDER",
    "eip155:84532": "https://YOUR_BASE_SEPOLIA_RPC_PROVIDER"
  }
}
```

No public RPC fallback is enabled. These queries disclose the public payer,
token and authorization nonce to the configured provider, so choose a provider you
trust with that metadata. The same URLs back the pre-purchase USDC balance check for
approved marketplace purchases (see [marketplace wallets](marketplace-wallets.md)).

The background scheduler polls every 15 seconds, claims up to five
reservations under a durable lease, and performs bounded read-only RPC requests.
Per-row backoff with jitter and scan progress survive restarts. Calls have finite
timeouts and response limits; HTTP redirects and ambient proxies are disabled.
Only read RPC methods are permitted. Logs contain outcome codes and exception
types, not RPC URLs or provider bodies.

| Evidence | Accounting result |
| --- | --- |
| Valid matching server receipt | Settled, still counted |
| Exact finalized AuthorizationUsed and matching Transfer | Settled, audited |
| Finalized state after validity ends, nonce unused | Released, audited |
| Exact finalized AuthorizationCanceled | Released, audited |
| Timeout, live nonce, missing metadata, unmatched evidence | Remains reserved |

Used nonces require exact receipt matching because cancellation also consumes a
nonce. Transaction discovery scans bounded finalized log windows. Evidence and
ledger changes commit atomically; a concurrent receipt wins over stale evidence.
Releasing a proven non-payment restores capacity within the same authorized cap,
including clearing exhaustion caused by that reservation. It never increases the
cap or creates a new budget period. Old records lacking exact authorization
metadata require operator investigation; the worker never guesses their outcome.

Operators can inspect `x402_reconciliation_jobs` for attempts, next check, outcome
and scan cursor, and `x402_reconciliation_evidence` for applied corrections. Alert
on repeatedly unavailable evidence and aging pending operations. These are
operational recovery cases, not reasons to stop unrelated user requests.

`server/scripts/inspect_x402_payment.py` provides explicit inspection and `--apply`
reconciliation of one reservation. Run it from the repository root with
`ENVIRONMENT=local` and `MANGROVE_AGENT_HOME` unset:

```sh
env -u MANGROVE_AGENT_HOME ENVIRONMENT=local \
  .venv/bin/python server/scripts/inspect_x402_payment.py --reservation RESERVATION_ID
```

Add `--transaction HASH` to match a candidate transaction, or `--apply` to record a
proven correction. It opens the database read-only for inspection and uses fixed
public Base RPC endpoints (`https://mainnet.base.org` and `https://sepolia.base.org`),
which are separate from the worker's configured endpoints, so use it only if you
accept that disclosure. A used nonce can mean settlement or cancellation and is not by
itself a payment receipt. An unavailable finalized-state RPC produces an unavailable
result, never a release. It never signs or transfers funds.

## Limits

Without configured reconciliation RPC URLs, operation isolation and recovery still
work and uncertain amounts stay reserved.

The receiver stores ordinary bounded responses before sending them. Streaming
responses, and responses above 8 MiB, keep their operation and receipt but need
application-specific result storage for replay. A crash during a mutating handler is
not evidence that the mutation failed. Such operations remain unresolved or enter
refund review; they are never blindly executed again. Generic exactly-once
fulfillment across arbitrary external systems is not promised. Completed-response
recovery and payment reconciliation do not themselves implement refunds.

Keep operation identity records as tombstones if you archive response payloads.
Deleting unresolved identities or resetting nonce caches must never become a payment
retry mechanism. After upgrading the agent, restart every process that shares the
ledger so they all apply the same accounting rules.

## Confirmed refunds

A separate refund ledger tracks refunds. Completed paid failures retain their
encrypted recovery credentials for read-only refund-status polling on the
configured Mangrove origin. When approved reconciliation RPCs are configured,
the observer independently checks finalized exact USDC repayments before
crediting the original budget period once. Original charges and limits remain
intact; refunds cannot top up a newer period. `x402_spend_status` includes refund
status. Uncertain authorizations still require payment reconciliation rather
than a refund. Failures whose recovery credentials were already cleared are
not imported into the observer.


## Batch voucher recovery

A payment error is not permission for the model to issue a fresh paid call.
Recover the same operation with its original ID and unchanged tool arguments.
The client checks authenticated operation status before replaying a saved batch
voucher: a completed result is recovered through receipt validation; pending,
review, unavailable status, authentication failure, and an unstructured 404 keep
the channel locked. Only an explicit `404` with `state: not_found` permits replay
of the original stored proof and identity. This does not release any hold or
create new signing authority. First-tool funding retains its separate prepared
and finalized-funding replay barriers.

Other channels and independent work remain subject to their own capacity and
server admission health. A pending cumulative voucher can block its own channel;
there is no safe generic skip or refund based solely on absence of a server row.
Once server admission is repaired, recovering the original request can replay
that existing authorization. No new allowance, deposit, or voucher is needed.

## Explicit separate test channel

For Base Sepolia, the independent human custody interface can select a separate
channel for the same wallet. New deposit preparation and new tool vouchers read
that exact public selection from custody; an agent-writable configuration value
cannot silently choose it. A saved setup binds its channel salt, and preparation
refuses if the human selection no longer matches. Legacy setups retain the zero
salt. No tool call generates a replacement channel or authorizes its funding.

Selecting a channel does not transfer existing escrow, increase an allowance,
clear holds, or resolve an old operation. The new channel requires separate exact
funding approval and sufficient unallocated allowance under all existing custody
limits. Old deposit/voucher recovery uses the saved channel configuration and
proof, even after selection changes. Refund preparation remains bound to the
explicit existing channel rather than the currently selected test channel.

A fresh test request must be deliberately distinct from recovery of the old
request. Pending request fingerprints remain deduplicated across channel
selection; selecting another channel must not turn an automatic retry of the
same BTC lookup into another payment. Use an independently requested operation
with its own explicit operation ID, or a different requested tool input, after
the new channel is confirmed ready. The old request and its holds remain intact.

The installed human terminal entry point is:

```bash
/Library/MangroveCustody/app/.venv/bin/python -I \
  /Library/MangroveCustody/app/scripts/custody-test-channel.py \
  --action select --request-id ad3886b3-0058-45d5-90d4-32ddce45a929
```

Run as the enrolled human desktop account, not the restricted agent or root.
The command displays the current wallet and service and requires the exact
`CREATE TEST CHANNEL` confirmation. Reuse the same request ID after interruption;
do not generate a replacement ID to bypass a pending setup. Selection is public
metadata, not an on-chain deposit. It preserves the previous setup in custody's
selection history and cannot approve funding or change allowance/deposit caps.
Use `--action status` to inspect the current public selection without changing it.

After selection, use Wallet approvals to review the total allowance and exact
funding separately. A test channel starts empty: it cannot spend the old channel's
escrow. The minimum deposit remains 5 USDC, with the separately disclosed
0.000001-USDC funding charge inside the allocation. Existing commitments and
diagnostic holds still count against the wallet-wide allowance. If either that
allowance or custody's deposit ceiling is insufficient, stop at the diagnostic;
never reset usage or history to make a test fit.

Return reconciliation uses each retained deposit's original channel terms, not
the current selection. Each balance refresh checks at most one confirmed channel
with the existing RPC deadline, advancing a durable cursor so a failing channel
does not starve the others. Only finalized return evidence for that exact channel
may release its allocation; selecting a new empty channel releases nothing.
