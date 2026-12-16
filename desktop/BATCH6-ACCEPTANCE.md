# Batch 6 — local integration candidate

This is an uncommitted release candidate, not a completed production acceptance.
No installed custody code, wallet state, policy, Docker service, or funds were
changed during development. The sample app cannot validate real custody.

## Implemented

- Separate protected release configuration (`tauri.protected.conf.json`), with
  production name and bundle identity. Protected builds never fall back to demo.
- Exact original-request reviews in History: spending decisions, separate deposit
  decisions, approved-receipt synchronization, and existing setup cancellation or
  recovery. These invoke existing custody methods; there is no new signing policy.
- Existing funded channel selection through custody's verified inventory, original
  selection identity, current-wallet token, and agent acknowledgement.
- Public-only field projections. Keys, signatures, secret input, arbitrary paths,
  and arbitrary service methods are not part of the desktop protocol.
- Private create/import/backup dialogs remain separate from the WebView. The old
  all-in-one window remains installed as a rollback fallback until live acceptance.

## Local build and tests

From `desktop`, with the workspace Rust toolchain on PATH:

```sh
npm test
npm run typecheck
cargo test --manifest-path src-tauri/Cargo.toml
cargo test --manifest-path src-tauri/Cargo.toml --features installed-custody
npm run tauri -- build --features installed-custody --config src-tauri/tauri.protected.conf.json --bundles app
```

The protected release app is under `src-tauri/target/release/bundle/macos/`.
It deliberately refuses live requests when run from a user-writable checkout.
Do not change the root-ownership checks to make that build run locally.
No Developer ID identity or notarization credentials were supplied: this artifact
is not a signed/notarized distribution release.

## Installation gate — still pending

The installed backend must include the complete local changes, not just the new
app. In particular, `guided_budget_plan`, checked wallet selection, public financial
summaries, and the new desktop adapters are required. Copying the app alone is not
an upgrade. Do not run the old single-file layout updater for this migration.

Use a separately reviewed immutable source snapshot and the existing custody code
upgrade/rollback process. Review the source manifest, protected runtime, backend
revision, enrolled human UID, and app bundle together before installation. Preserve
private state, policy, pending requests, source history, and the old UI fallback.
An app installation and launch/startup integration still require a reviewed upgrade
package; this document does not authorize an ad hoc sudo copy from the checkout.

## Human acceptance after a reviewed installation

Record pass/fail and public request IDs only. Never record keys or recovery phrases.

1. Start the protected app as the enrolled human. Verify that a wrong UID or
   unavailable custody service fails closed without showing sample funds.
2. Compare selected wallet/network, wallet cash, escrow credit, reservations and
   budget with custody's existing public status. Refresh once: a verified timestamp
   changes. Wait 70 seconds: no recurring wallet-balance request occurs.
3. Open private create/import/backup dialogs yourself. Cancel first and verify no
   metadata change. Verify masked input/reveal, separate backup confirmation, and
   no secret in the React window or logs. Actual creation/import is optional and
   requires its independent human approval.
4. Select a backed-up wallet and wait for agent acknowledgement. Switch back and
   verify isolation. In Escrow, select only an eligible funded channel. Reviewed,
   empty, withdrawing, expired or pending channels must never become eligible by
   a UI-only change. No selection transfers funds or releases a hold.
5. Prepare a funds-backed budget; inspect exact wallet/network, existing spending,
   lifetime total and deposit. Cancel and verify unchanged balances/permissions.
   An approved budget alone must not deposit funds. Approve a deposit only if you
   actually intend that exact payment, and only in its separate review.
6. History → Load original records. Review exact terms. Changed digest or wallet
   must refuse. Retry only the original approved request. Never create a replacement
   to work around an uncertain result; preserve reservations until verified.
7. Quit/reopen during an unfinished review and after an acknowledgement delay.
   The original request must remain recoverable. A service interruption must show
   an unverified state, not zero funds, success, or an automatic repeated approval.
8. Verify launch-at-login, one active private dialog, focus, closing/reopening,
   and recovery after service restart on the installed machine. Verify code rollback
   preserves current private state and never rolls back policy/accounting databases.

Do not remove the Python fallback or call this production-ready until these live
checks, signed packaging, and reviewed installation/startup integration pass.

## Recorded local evidence — 2026-12-08

- 206 targeted Python checks passed, including temporary-socket human-channel
  authentication, exact review, wallet isolation, setup, balance refresh and
  private-session exclusion.
- 53 React/TypeScript checks passed; production frontend build/typecheck passed.
- 7 Rust boundary checks passed with `installed-custody` in debug mode.
- 2 synthetic native private-dialog tests passed.
- Protected macOS release bundle built successfully.
- Read-only installation metadata reports revision
  `b2556e36e495c9811bb39aaf555d999a80451d7e`; the installed desktop launcher
  and management adapter are absent. Live desktop integration cannot run against
  that revision; no attempt was made to bypass the installation checks.

The tests use synthetic state. No real funding, approvals, wallet creation/import,
backup display, or service restart was performed.
