# Verification-only funding diagnostic (macOS / Base Sepolia)

This one-shot diagnostic tests a 6-USDC deposit with a real 0.000001-USDC
funding-charge authorization. It remains separate from the standalone funding
product described in [human wallet approvals](human-wallet-approvals.md).
It never submits a transaction, calls CDP settlement, records a bill, changes
allowance, or modifies the original setup/deposit. The original request is not
reused: this diagnostic has its own identity, channel salt, deposit nonce and
custody journal. It deliberately cannot create a second diagnostic automatically.

## Install the reviewed code

Use the existing protected custody installation with an independently enrolled
human UID and socket, as described in [human approvals](human-wallet-approvals.md).
The administrator must install this reviewed code into the protected runtime and
restart the service while preserving its existing policy, databases, keys and
recovery journals. This code update is separate from wallet or spending approval.
The helpers below use the existing macOS policy location
`/Library/MangroveCustody/configuration/policy.json`.

The desktop code-update launcher is a separate follow-up; it is not required by
these terminal helpers. Do not run a helper from a writable agent checkout or
paste credentials, signatures or wallet secrets into chat.

## Approve and verify

Use the installed immutable helper in the enrolled human Terminal, without sudo:

```bash
/Library/MangroveCustody/app/.venv/bin/python -I \
  /Library/MangroveCustody/app/scripts/custody-verify-funding.py \
  --backend-config /path/to/backend/local-config.json
```

The local backend file supplies only CDP API authentication; its endpoints,
RPC, wallet and payment amounts cannot override this diagnostic's fixed
endpoints and protected policy. No credentials or signatures are displayed.
Ed25519 CDP API credentials are supported; external secret references are not.

Read the wallet, recipient, authority, separate channel and deadline. The helper
requests **6 USDC deposited, 0.000001 USDC authorized as a funding charge within
that deposit, and zero tool charge**. Existing allowance approval is separate.
Type the exact phrase only if you agree to create these real authorizations:

```text
APPROVE 6 USDC DEPOSIT AND 0.000001 USDC FUNDING CHARGE FOR VERIFY
```

The helper can call only CDP `/supported`, CDP `/verify`, and read-only Base
Sepolia RPC methods. The real-wallet simulation does not override any balances.
The network child has a 55-second hard deadline; failures retain unknown status.
It does not call Mangrove's paid endpoints, execute a tool or start settlement.

Success requires `cdp_http: 200`, `cdp_valid: true`, `cdp_reason: accepted`, and
`simulation: passed`. A passed simulation alone is not CDP acceptance. Even both
passing are preflight evidence, not a confirmed transaction or bill. Share only
the printed public JSON result. `cdp_reason` preserves safe provider reason codes;
provider response bodies, signatures and credentials are never printed.

## Holds, interruptions and refusals

Preparation reserves 6 USDC under existing allowance. Signing retains the normal
backup check, wallet/chain/recipient/authority constraints, per-payment and
channel limits, gross deposit limits, exact approval and signature journals.
For an 11-USDC allowance with an existing 6-USDC hold, a second 6-USDC request
must be refused. Neither a 20-USDC wallet balance nor this diagnostic raises the
allowance or releases the original hold. Fresh verified accounting is required
for enrolled policies; refresh verified accounting through the independent human terminal if it is unavailable.

Approval and signing are durable. An interrupted diagnostic resumes the same
terms and cached signatures while the deposit authorization remains valid.
There is no automatic renewal. Re-running requires the explicit confirmation
phrase again and never creates a replacement deposit.

Inspect the separate diagnostic without signing:

```bash
/Library/MangroveCustody/app/.venv/bin/python -I \
  /Library/MangroveCustody/app/scripts/custody-verify-funding.py --action status
```

If prepared but never approved, use the same command with `--action cancel` to
cancel only this diagnostic's unsigned reservation. It cannot cancel an approved
or signed request. If approved/signed and its deadline has passed, use
`--action recover-expiry`: existing custody recovery checks finalized-chain
expiry and the authorization nonce. Failure or uncertainty retains the hold.
It never renews, replaces or submits the diagnostic. This is manual, not polling.

**A signed voucher has no deposit-style expiry.** Even after verified unused
expiry releases the deposit allocation, the one-unit voucher exposure and its
signing history remain. Verification results never release that exposure. It may
also make overall accounting unavailable until the separate channel is accounted
for. This helper does not pretend that verification is financially state-free.
A cancelled or expired diagnostic is terminal; another needs a separately
reviewed workflow, not automatic retry.

The 24-hour setting, when present in policy, starts on withdrawal initiation;
it does not expire funded escrow or automatically return unused money.

## Separate test-channel selection and backend diagnostics

`custody-test-channel.py --action status` inspects the selected public channel.
`--action select --request-id <stable-UUID>` requires a separate typed human
confirmation and preserves existing requests, escrow and holds. Reuse the same
UUID after interruption. Channel selection does not fund it or raise allowance.
Use the independent human terminal to review any subsequent plan.

`wallet-funding-diagnostic.py <public-wallet-address>` is a separate read-only
backend utility. Run it with the MangroveAI service's Python runtime and database
configuration, not the agent runtime. It projects bounded public funding fields
from PostgreSQL without selecting full signature-bearing payloads. It is not
called by verification and cannot approve, submit or retry a payment.
