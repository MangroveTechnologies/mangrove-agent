import { useEffect, useRef, useState } from "react";
import type { DesktopAPI } from "./api";
import type { Management } from "./manage";
import type { Snapshot } from "./model";
import { decimal } from "./setup";

export function EscrowReturn({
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
  const [record, setRecord] = useState<Management["refund"]>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const generation = useRef(0),
    inFlight = useRef(false);
  const [returnChannel, setReturnChannel] = useState<string | null>(null);
  const channel = s.channels.some((c) => c.id === returnChannel)
    ? returnChannel!
    : (s.channels.find((c) => c.selected)?.id ?? s.channels[0]?.id);
  useEffect(() => {
    setReturnChannel(null);
  }, [s.selectedWallet, s.chainId]);
  const scope = `${s.selectedWallet}/${s.chainId}/${s.selectionToken}/${channel}`;
  useEffect(() => {
    generation.current++;
    setRecord(null);
    setNote("");
  }, [scope]);
  useEffect(
    () => () => {
      generation.current++;
    },
    [],
  );
  const enabled =
    !!api.manage &&
    !!s.selectedWallet &&
    !!s.chainId &&
    !!s.selectionToken &&
    !!channel &&
    !disconnected;
  async function send(
    action: "read" | "prepare" | "approve" | "cancel" | "retry",
  ) {
    if (!enabled || inFlight.current) return;
    const epoch = generation.current;
    inFlight.current = true;
    setBusy(true);
    setNote("");
    try {
      const result = await api.manage!({
        operation: "refund",
        action,
        channel: channel!,
        wallet: s.selectedWallet!,
        chainId: s.chainId!,
        token: s.selectionToken!,
        id: record?.id ?? null,
        digest: record?.digest ?? null,
      });
      if (epoch !== generation.current) return;
      if (
        result.refund &&
        (result.refund.wallet !== s.selectedWallet ||
          result.refund.chainId !== s.chainId ||
          result.refund.channel !== channel)
      )
        throw new Error("Return context changed");
      setRecord(result.refund ?? null);
      if (!result.refund)
        setNote("No return request is recorded for this channel.");
      if (
        ["approve", "retry"].includes(action) ||
        ["cancelled", "confirmed"].includes(result.refund?.state ?? "")
      )
        onReload();
    } catch {
      if (epoch === generation.current)
        setNote(
          "The return could not be verified. Refresh balances or check the original request. No replacement return was approved; existing holds remain reserved.",
        );
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }
  return (
    <section className="panel" aria-label="Return unused escrow">
      <h2>Return unused escrow</h2>
      <p>
        Return unused USDC to this same payment wallet. Existing charges remain
        owed. Preparing a review does not approve a return. After approval,
        payments on this channel pause until the original return is resolved.
      </p>
      <p className="muted">
        An older return started from the terminal must be recovered through that
        original terminal workflow. This screen will not replace it.
      </p>
      <label>
        Channel to return or recover
        <select
          aria-label="Channel to return or recover"
          value={channel ?? ""}
          disabled={busy || disconnected}
          onChange={(event) => setReturnChannel(event.target.value)}
        >
          {!s.channels.length && <option value="">No known channels</option>}
          {s.channels.map((c) => (
            <option key={c.id} value={c.id}>
              {c.id}
              {c.selected ? " (payment channel)" : ""}
            </option>
          ))}
        </select>
      </label>
      <p className="muted">
        Choosing a channel here does not change your payment channel. Pending
        channels remain available for original-return recovery.
      </p>
      <div className="row">
        <button disabled={!enabled || busy} onClick={() => send("read")}>
          Check original return
        </button>
        {(!record || ["confirmed", "cancelled"].includes(record.state)) && (
          <button disabled={!enabled || busy} onClick={() => send("prepare")}>
            Review return of unused funds
          </button>
        )}
      </div>
      {record && (
        <>
          <dl>
            <dt>Original request</dt>
            <dd>{record.id}</dd>
            <dt>Return to wallet</dt>
            <dd>{record.wallet}</dd>
            <dt>Network</dt>
            <dd>
              {record.chainId === 8453
                ? "Base Mainnet · Real USDC"
                : "Base Sepolia · Test USDC"}
            </dd>
            <dt>Channel</dt>
            <dd>{record.channel}</dd>
            <dt>Exact return</dt>
            <dd>{decimal(BigInt(record.amount))} USDC</dd>
            <dt>Status</dt>
            <dd>{record.state.replaceAll("_", " ")}</dd>
          </dl>
          {record.state === "draft" && (
            <div className="row">
              <button
                disabled={!enabled || busy}
                onClick={() => send("cancel")}
              >
                Cancel unsigned return
              </button>
              <button
                disabled={!enabled || busy}
                onClick={() => send("approve")}
              >
                Approve exact return
              </button>
            </div>
          )}
          {[
            "approved",
            "submitted",
            "needs_review",
            "cancel_requested",
          ].includes(record.state) && (
            <>
              <p>
                The original return is not confirmed yet. Funds and payment
                history remain reserved. Closing this window does not cancel it.
              </p>
              <button disabled={!enabled || busy} onClick={() => send("retry")}>
                Recover original return
              </button>
            </>
          )}
          {record.state === "needs_review" && (
            <p>
              Automatic verification paused after repeated errors or its
              verification deadline. Recover the original request to check
              again; do not create another return.
            </p>
          )}
          {record.canCancel && record.state !== "draft" && (
            <button disabled={!enabled || busy} onClick={() => send("cancel")}>
              Cancel before submission
            </button>
          )}
          {record.state === "cancel_requested" && (
            <p>
              Cancellation is being checked. This channel stays paused until the
              original unsigned preparation is durably fenced.
            </p>
          )}
          {record.state === "confirmed" && (
            <p>
              Custody verified the finalized return to your wallet. Refresh
              balances to see the current amounts.
            </p>
          )}
          {record.transaction && (
            <p>
              Transaction: <code>{record.transaction}</code>
            </p>
          )}
        </>
      )}
      {note && <p role="status">{note}</p>}
    </section>
  );
}
