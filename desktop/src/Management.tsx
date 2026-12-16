import { useEffect, useRef, useState } from "react";
import type { DesktopAPI } from "./api";
import { hasCurrentAccounting, type Snapshot } from "./model";
import type { Management, ManageRequest } from "./manage";
import { decimal } from "./setup";

export function ManagementPanel({
  api,
  snapshot: s,
  onReload,
  disconnected = false,
}: {
  api: DesktopAPI;
  snapshot: Snapshot;
  onReload: () => void;
  disconnected?: boolean;
}) {
  const [data, setData] = useState<Management>({ records: [], review: null });
  const [busy, setBusy] = useState(false),
    [note, setNote] = useState("");
  const inFlight = useRef(false),
    generation = useRef(0);
  const scope = `${s.selectedWallet}/${s.chainId}/${s.selectionToken}`;
  useEffect(() => {
    generation.current++;
    setData({ records: [], review: null });
    setNote("");
  }, [scope]);
  useEffect(
    () => () => {
      generation.current++;
    },
    [],
  );
  const context =
    s.selectedWallet && s.chainId && s.selectionToken
      ? {
          wallet: s.selectedWallet,
          chainId: s.chainId,
          token: s.selectionToken,
        }
      : null;
  async function send(
    action: Omit<ManageRequest, "wallet" | "chainId" | "token">,
  ) {
    if (disconnected || !context || !api.manage || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setNote("");
    const epoch = generation.current;
    try {
      const result = await api.manage({
        ...context,
        ...action,
      } as ManageRequest);
      if (epoch === generation.current) {
        setData(result);
        if (
          action.operation !== "review" &&
          action.operation !== "read" &&
          action.operation !== "history"
        ) {
          setNote(
            action.operation === "audit_retry"
              ? "Delivery retry queued. History remains pending until the service acknowledges it."
              : "Status updated. Approval alone does not confirm a deposit.",
          );
          onReload();
        }
      }
    } catch {
      if (epoch === generation.current) {
        setData({ records: [], review: null });
        setNote(
          "Could not verify the outcome. Load original records before taking another action. Existing holds remain reserved.",
        );
      }
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  const review = data.review;
  return (
    <section className="panel">
      <div className="section-heading">
        <h2>Approval history & recovery</h2>
        <button
          disabled={disconnected || busy || !context || !api.manage}
          onClick={() => send({ operation: "read" })}
        >
          Load original records
        </button>
      </div>
      <p className="muted">
        Decisions apply to the original request. Spending permission and escrow
        deposits require separate approvals. A funding approval is not proof of
        settlement.
      </p>
      {!api.manage && (
        <p>
          Original-request recovery is available in the installed protected app.
        </p>
      )}
      <p role="status">{note}</p>
      {data.audit && (
        <section aria-label="Audit delivery">
          <h3>History delivery</h3>
          <p>
            {data.audit.enabled
              ? `${data.audit.synced} acknowledged, ${data.audit.pending} pending, ${data.audit.needs_review} need review.`
              : "History delivery is disabled."}
          </p>
          {data.audit.needs_review > 0 && (
            <p role="alert">
              Some history has not been acknowledged. Local records are
              retained.
            </p>
          )}
          {data.audit.retryable > 0 && (
            <button
              disabled={disconnected || busy || !context}
              onClick={() => send({ operation: "audit_retry" })}
            >
              Retry history delivery
            </button>
          )}
          {data.audit.needs_review > data.audit.retryable && (
            <p>
              Conflicting or invalid records require independent review and
              cannot be retried here.
            </p>
          )}
        </section>
      )}
      {data.audit === null && <p>History delivery status is unavailable.</p>}
      {data.records.map((r) => (
        <article className="channel" key={`${r.kind}/${r.id}`}>
          <div className="section-heading">
            <span>
              {r.kind === "plan"
                ? "Wallet setup"
                : r.kind === "spending"
                  ? "Spending limit"
                  : "Escrow deposit"}{" "}
              ·{" "}
              {r.amount === null
                ? "Unavailable"
                : `${decimal(BigInt(r.amount))} USDC`}{" "}
              · {r.state.replaceAll("_", " ")}
            </span>
            <button
              disabled={disconnected || busy}
              onClick={() =>
                send({
                  operation: "review",
                  kind: r.kind,
                  id: r.id,
                } as ManageRequest)
              }
            >
              Review original request
            </button>
          </div>
          <small>{r.id}</small>
        </article>
      ))}
      <div className="actions">
        {(["spending", "deposit"] as const).map(
          (kind) =>
            data.pages?.[kind] != null && (
              <button
                key={kind}
                disabled={disconnected || busy}
                onClick={() =>
                  send({
                    operation: "history",
                    kind,
                    before: data.pages![kind]!,
                  } as ManageRequest)
                }
              >
                Older{" "}
                {kind === "spending" ? "spending requests" : "deposit requests"}
              </button>
            ),
        )}
      </div>
      {review && (
        <section className="panel" aria-label="Exact request review">
          <h3>Review exact terms</h3>
          <p>
            Request {review.id} · {review.state.replaceAll("_", " ")}
          </p>
          <dl>
            {review.fields.map((f) => (
              <div className="ledger-row" key={f.label}>
                <dt>{f.label}</dt>
                <dd>{f.value}</dd>
              </div>
            ))}
          </dl>
          <p>
            No previous spending or reserved funds will be cleared. Retrying
            uses this original request and may complete its previously approved
            setup.
          </p>
          <div className="wizard-footer">
            <button
              disabled={disconnected || busy}
              onClick={() => setData({ ...data, review: null })}
            >
              Back
            </button>
            <div className="actions">
              {review.actions.map((decision) => (
                <button
                  key={decision}
                  disabled={disconnected || busy}
                  onClick={() =>
                    send({
                      operation: "decide",
                      kind: review.kind,
                      id: review.id,
                      digest: review.digest,
                      decision,
                    } as ManageRequest)
                  }
                >
                  {decision === "approve"
                    ? "Approve exact request"
                    : decision === "reject"
                      ? "Decline request"
                      : decision === "cancel"
                        ? "Cancel original setup"
                        : "Retry original request"}
                </button>
              ))}
            </div>
          </div>
        </section>
      )}
    </section>
  );
}

export function ChannelSelection({
  api,
  snapshot: s,
  onReload,
  disconnected = false,
}: {
  api: DesktopAPI;
  snapshot: Snapshot;
  onReload: () => void;
  disconnected?: boolean;
}) {
  const [selected, setSelected] = useState<string | null>(null),
    [busy, setBusy] = useState(false),
    [note, setNote] = useState("");
  const active = useRef(false);
  useEffect(() => {
    setSelected(null);
    setNote("");
  }, [s.selectedWallet, s.selectionToken]);
  const eligible =
    !hasCurrentAccounting(s) || disconnected
      ? []
      : s.channels.filter((c) => c.eligible && !c.selected);
  async function select() {
    if (
      disconnected ||
      !eligible.some((c) => c.id === selected) ||
      active.current ||
      !selected ||
      !api.manage ||
      !s.selectedWallet ||
      !s.chainId ||
      !s.selectionToken
    )
      return;
    active.current = true;
    setBusy(true);
    try {
      await api.manage({
        operation: "channel",
        wallet: s.selectedWallet,
        chainId: s.chainId,
        token: s.selectionToken,
        id: crypto.randomUUID(),
        channel: selected,
      });
      setSelected(null);
      setNote("Selection submitted. Waiting for agent acknowledgement.");
      onReload();
    } catch {
      setSelected(null);
      setNote(
        "Could not verify selection. Refresh status before retrying; no funds were released.",
      );
      onReload();
    } finally {
      active.current = false;
      setBusy(false);
    }
  }
  return (
    <section>
      <p role="status">{note}</p>
      {api.manage && eligible.length > 0 && (
        <>
          <label>
            Use an existing funded channel
            <select
              aria-label="Existing escrow channel"
              disabled={disconnected || busy}
              value={selected ?? ""}
              onChange={(e) => setSelected(e.target.value || null)}
            >
              <option value="">Choose a verified channel</option>
              {eligible.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.id}
                </option>
              ))}
            </select>
          </label>
          {selected && (
            <>
              <p>
                Wallet: {s.selectedWallet}
                <br />
                Channel: {selected}
                <br />
                No money moves. Existing holds stay reserved.
              </p>
              <button disabled={disconnected || busy} onClick={select}>
                Use this channel
              </button>
            </>
          )}
        </>
      )}
    </section>
  );
}
