import { money, short, timeLabel, type Snapshot } from "./model";

// Recovery is a read-only view. Only the protected setup flow can approve a
// new spending policy; none of these controls submits a payment or deposit.
export function WalletRecovery({
  snapshot: s,
  busy,
  disconnected,
  now,
  onRefresh,
  onSetup,
  onEscrow,
}: {
  snapshot: Snapshot;
  busy: boolean;
  disconnected: boolean;
  now: number;
  onRefresh: () => Promise<void>;
  onSetup: () => void;
  onEscrow: () => void;
}) {
  const recovery = s.recovery;
  if (!s.selectedWallet || !recovery) return null;
  const fresh =
    !disconnected &&
    recovery.expiresAt !== null &&
    recovery.expiresAt * 1000 > now;
  const verified = fresh && recovery.state === "verified";
  const partial = fresh && recovery.state === "partial";
  const titles = verified
    ? "Existing wallet checked"
    : partial
      ? "Some existing escrow needs review"
      : recovery.state === "unavailable" || disconnected
        ? "Existing escrow could not be verified"
        : "Check your existing wallet";
  const amount = (value: string | null) =>
    value === null ? "Not verified" : `${money(value)} USDC`;
  return (
    <section className="panel" aria-label="Existing wallet recovery">
      <div className="section-heading">
        <h2>{titles}</h2>
        <button disabled={busy} onClick={() => void onRefresh()}>
          {busy ? "Checking existing funds…" : "Check existing funds"}
        </button>
      </div>
      <code>{s.selectedWallet}</code>
      <p>
        Importing restores the same wallet. Existing escrow, recorded charges
        and pending payments remain attached to it. This check does not move
        money or approve spending.
      </p>
      <p>
        Wallet balance:{" "}
        {amount(
          !disconnected && s.balance.state === "verified"
            ? s.balance.wallet
            : null,
        )}
      </p>
      <small>
        Escrow last checked {timeLabel(recovery.checkedAt)}
        {!fresh && " · refresh to verify"}
      </small>
      {verified && recovery.channels.length === 0 && (
        <p>
          No escrow channels are recorded for this wallet by this service on the
          selected network.
        </p>
      )}
      {!verified && !partial && (
        <p role="status">
          Existing escrow is not assumed empty. Refresh to verify it before
          setting up payments. Keep any previous installation and recovery
          records.
          {recovery.errorCode && (
            <span>
              {" "}
              {recovery.errorCode === "ACCOUNTING_RECOVERY_UNSUPPORTED"
                ? "The connected service needs a wallet-recovery update. Another deposit will not fix this."
                : "The accounting check failed."}{" "}
              Reference: {recovery.errorCode}.
            </span>
          )}
        </p>
      )}
      {partial && (
        <p role="status">
          Some channels could not be verified. Their existing obligations remain
          reserved; inspect each channel before choosing one for payments.
        </p>
      )}
      {recovery.channels.map((channel) => {
        const current = fresh && channel.verified && (verified || partial);
        return (
          <article className="channel" key={channel.id}>
            <h3>Escrow {short(channel.id)}</h3>
            <p>
              {current
                ? channel.state.replaceAll("_", " ")
                : "Needs verification"}
            </p>
            <dl className="ledger">
              <div>
                <dt>
                  {current && channel.state !== "ready"
                    ? "Restricted escrow"
                    : "Available credit"}
                </dt>
                <dd>{amount(current ? channel.available : null)}</dd>
              </div>
              <div>
                <dt>Recorded charges</dt>
                <dd>{amount(fresh ? channel.charged : null)}</dd>
              </div>
              <div>
                <dt>Pending payments</dt>
                <dd>{amount(fresh ? channel.reserved : null)}</dd>
              </div>
            </dl>
          </article>
        );
      })}
      {recovery.permissionRequired && (
        <p>
          Spending permission is required for this installation. Review a new
          budget after verification. Previous charges and reserved funds are
          included; importing does not erase them or approve another deposit.
        </p>
      )}
      <div className="actions">
        {recovery.permissionRequired && (
          <button disabled={busy || !verified} onClick={onSetup}>
            Review spending permission
          </button>
        )}
        {recovery.channels.length > 0 && (
          <button disabled={busy} onClick={onEscrow}>
            Review existing escrow
          </button>
        )}
      </div>
    </section>
  );
}
