# Independent human custody approvals

The restricted agent can propose and inspect limits; it cannot approve them,
create/import wallets, display backups, or reset spending. Custody authenticates
a distinct non-root human OS identity on a separate Unix socket before parsing
requests. A chat Boolean, API key or TTY alone grants no authority.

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

`create` defaults to Base Sepolia; `--mainnet` requires a separately confirmed
mainnet creation. The command displays the network before asking for confirmation.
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
