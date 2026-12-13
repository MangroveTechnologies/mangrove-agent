import { useEffect, useRef, useState } from "react";
import type { DesktopAPI } from "./api";
import { short, type Snapshot } from "./model";
import type { WalletAction } from "./wallets";
export function WalletManager({
  api,
  snapshot: s,
  onSelect,
  onReload,
  onSetup,
  externalBusy = false,
}: {
  api: DesktopAPI;
  snapshot: Snapshot;
  externalBusy?: boolean;
  onSelect: (address: string) => Promise<void>;
  onReload: () => Promise<void>;
  onSetup: () => void;
}) {
  const [dialog, setDialog] = useState<WalletAction | null>(null),
    [busy, setBusy] = useState(false),
    [saved, setSaved] = useState(false),
    [note, setNote] = useState(""),
    [privateOpen, setPrivateOpen] = useState(false);
  const active = useRef(true),
    inFlight = useRef(false),
    modal = useRef<HTMLElement>(null),
    returnFocus = useRef<HTMLElement | null>(null),
    reload = useRef(onReload);
  reload.current = onReload;
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  useEffect(() => {
    if (!dialog) return;
    const controls = () =>
      modal.current?.querySelectorAll<HTMLElement>(
        "button:not(:disabled), input:not(:disabled)",
      );
    controls()?.[0]?.focus();
    const handle = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !inFlight.current) {
        setDialog(null);
        returnFocus.current?.focus();
      }
      if (event.key === "Tab") {
        const elements = controls();
        if (!elements?.length) return;
        const first = elements[0],
          last = elements[elements.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener("keydown", handle);
    return () => document.removeEventListener("keydown", handle);
  }, [dialog]);
  const perform = async (request: WalletAction) => {
    if (!api.walletAction || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setNote("");
    try {
      const result = await api.walletAction(request);
      if (!active.current) return;
      setPrivateOpen(["requested", "running"].includes(result.state));
      setNote(
        result.state === "completed"
          ? request.operation === "backup"
            ? "Sample preview only: no recovery information was accessed."
            : request.operation === "confirm"
              ? "Backup confirmed."
              : request.operation === "retry"
                ? "Waiting for the agent to acknowledge the current wallet."
                : `Sample wallet added: ${short(result.address ?? null)}. Back up and confirm it before using it for payments.`
          : "Complete the action in the separate private wallet window. No secret is entered or displayed in this app.",
      );
      setDialog(null);
      returnFocus.current?.focus();
      await onReload();
    } catch {
      if (active.current)
        setNote(
          "The wallet action could not be confirmed. Check the wallet list before starting another action. Nothing was retried.",
        );
    } finally {
      inFlight.current = false;
      if (active.current) setBusy(false);
    }
  };
  useEffect(() => {
    if (!privateOpen || !api.walletAction) return;
    let stopped = false,
      checking = false;
    const timer = setInterval(async () => {
      if (checking) return;
      checking = true;
      try {
        const result = await api.walletAction!({ operation: "status" });
        if (stopped || !active.current) return;
        if (!["running", "requested"].includes(result.state)) {
          setPrivateOpen(false);
          setNote(
            result.state === "failed"
              ? "The private window could not finish. Check your wallet list before trying again."
              : "Private window closed. Check the updated wallet and backup status below.",
          );
          await reload.current();
        }
      } catch {
        if (!stopped && active.current) {
          setPrivateOpen(false);
          setNote(
            "Private window status is unavailable. Check the original window and wallet list; nothing was retried.",
          );
        }
      } finally {
        checking = false;
      }
    }, 2000);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [privateOpen, api]);
  const begin = (request: WalletAction) => {
    setNote("");
    setSaved(false);
    returnFocus.current = document.activeElement as HTMLElement;
    if (api.mode === "protected") void perform(request);
    else setDialog(request);
  };
  const disabled =
    busy || externalBusy || privateOpen || !api.walletAction || !s.chainId;
  const titles: Record<string, string> = {
    create: "Create sample wallet",
    import: "Import sample wallet",
    backup: "View recovery information",
    confirm: "Confirm independent backup",
    retry: "Retry wallet acknowledgement",
  };
  return (
    <>
      <div className="actions wallet-actions">
        <button
          disabled={disabled || s.wallets.length >= 16}
          onClick={() => begin({ operation: "create", chainId: s.chainId! })}
        >
          Create wallet
        </button>
        <button
          disabled={disabled || s.wallets.length >= 16}
          onClick={() => begin({ operation: "import", chainId: s.chainId! })}
        >
          Import wallet
        </button>
      </div>
      {note && (
        <p className="wallet-notice" role="status">
          {note}
        </p>
      )}
      {s.wallets.length >= 16 && (
        <p>
          Custody’s 16-wallet limit is reached. Existing wallets remain
          available.
        </p>
      )}
      {!s.wallets.length && (
        <section className="panel">
          <h2>No wallets yet</h2>
          <p>
            Create or import a wallet, back it up, then select it to check its
            funds and set a budget.
          </p>
        </section>
      )}
      {s.wallets.map((w, i) => (
        <section className="panel wallet-panel" key={w.address}>
          <div className="section-heading">
            <h2>
              Wallet {i + 1}
              {w.address === s.selectedWallet ? " · selected" : ""}
            </h2>
            <span className="badge neutral">
              {w.backupConfirmed ? "Backup confirmed" : "Backup needed"}
            </span>
          </div>
          <code>{w.address}</code>
          <p className="muted">
            {w.backupConfirmed
              ? "Recovery information remains in the protected human interface."
              : "Save an independent backup, then confirm it before using this wallet for payments."}
          </p>
          {w.address === s.selectedWallet && (
            <p role="status">
              {s.selectionState === "ready"
                ? "Agent acknowledgement received."
                : s.selectionState === "setup_required"
                  ? "Complete backup and budget setup to enable paid tools."
                  : "Waiting for agent acknowledgement. Paid tools cannot use this wallet yet."}
            </p>
          )}
          <div className="row">
            <button
              disabled={disabled}
              onClick={() =>
                begin({
                  operation: "backup",
                  chainId: s.chainId!,
                  address: w.address,
                })
              }
            >
              View recovery phrase
            </button>
            {!w.backupConfirmed && (
              <button
                disabled={disabled}
                onClick={() =>
                  begin({
                    operation: "confirm",
                    chainId: s.chainId!,
                    address: w.address,
                  })
                }
              >
                Confirm backup
              </button>
            )}
            {w.address !== s.selectedWallet ? (
              <button
                disabled={
                  disabled ||
                  !w.backupConfirmed ||
                  !s.selectionToken ||
                  !api.selectWallet
                }
                onClick={() => void onSelect(w.address)}
              >
                Use for payments
              </button>
            ) : (
              w.backupConfirmed && (
                <button onClick={onSetup}>Wallet & limits</button>
              )
            )}
            {w.address === s.selectedWallet &&
              s.selectionState === "sync_failed" &&
              s.selectionToken && (
                <button
                  disabled={disabled}
                  onClick={() =>
                    void perform({
                      operation: "retry",
                      chainId: s.chainId!,
                      address: w.address,
                      token: s.selectionToken!,
                    })
                  }
                >
                  Retry acknowledgement
                </button>
              )}
          </div>
        </section>
      ))}
      {dialog && (
        <div className="modal-backdrop">
          <section
            className="modal"
            ref={modal}
            role="dialog"
            aria-modal="true"
            aria-labelledby="wallet-dialog-title"
          >
            <h2 id="wallet-dialog-title">{titles[dialog.operation]}</h2>
            <p>
              <strong>Sample data only.</strong> This preview never creates real
              keys or accesses installed custody.
            </p>
            {"address" in dialog && <code>{dialog.address}</code>}
            {dialog.operation === "import" && (
              <p>
                No secret input is offered here. The installed app opens a
                separate private dialog for the recovery phrase or private key.
                This test imports an empty sample wallet.
              </p>
            )}
            {dialog.operation === "backup" && (
              <p>
                The installed app opens a private, masked recovery window with
                explicit reveal and copy controls. This sample wallet has no
                recovery phrase.
              </p>
            )}
            {dialog.operation === "create" && (
              <p>
                Create an empty sample wallet on{" "}
                {s.chainId === 84532 ? "Base Sepolia" : "the selected network"}.
                No budget or deposit is approved.
              </p>
            )}
            {["confirm", "import"].includes(dialog.operation) && (
              <label className="backup-check">
                <input
                  type="checkbox"
                  checked={saved}
                  onChange={(e) => setSaved(e.target.checked)}
                />
                I have securely saved an independent backup (simulated).
              </label>
            )}
            <div className="actions">
              <button
                disabled={busy}
                onClick={() => {
                  setDialog(null);
                  returnFocus.current?.focus();
                }}
              >
                Cancel
              </button>
              <button
                className="primary"
                disabled={
                  busy ||
                  (["confirm", "import"].includes(dialog.operation) && !saved)
                }
                onClick={() => void perform(dialog)}
              >
                {dialog.operation === "backup"
                  ? "Simulate private view"
                  : titles[dialog.operation]}
              </button>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
