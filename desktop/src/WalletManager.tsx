import { useEffect, useRef, useState } from "react";
import type { DesktopAPI } from "./api";
import { short, type Snapshot } from "./model";
import type { PrivateWalletAction, WalletAction } from "./wallets";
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
    [note, setNote] = useState("");
  const secretInput = useRef<HTMLInputElement>(null);
  const recovery = useRef("");
  const recoveryInput = useRef<HTMLInputElement>(null);
  const secretEpoch = useRef(0);
  // Public address only. Never retain the import secret to resume onboarding.
  const importedWallet = useRef<string | null>(null);
  const activeChain = useRef(s.chainId);
  activeChain.current = s.chainId;
  const [hasRecovery, setHasRecovery] = useState(false);
  const [revealed, setRevealed] = useState(false);
  const protectedMode = api.mode === "protected";
  const clearSecrets = () => {
    secretEpoch.current += 1;
    if (secretInput.current) secretInput.current.value = "";
    if (recoveryInput.current) recoveryInput.current.value = "";
    recovery.current = "";
    setHasRecovery(false);
    setRevealed(false);
  };
  useEffect(() => {
    const clear = () => clearSecrets();
    const visibility = () => {
      if (document.hidden) clear();
    };
    window.addEventListener("blur", clear);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      window.removeEventListener("blur", clear);
      document.removeEventListener("visibilitychange", visibility);
      if (recoveryInput.current) recoveryInput.current.value = "";
      recovery.current = "";
      if (secretInput.current) secretInput.current.value = "";
    };
  }, []);
  useEffect(() => {
    if (!hasRecovery) return;
    const timeout = setTimeout(clearSecrets, 60000);
    return () => clearTimeout(timeout);
  }, [hasRecovery]);
  useEffect(() => {
    clearSecrets();
    setDialog(null);
    importedWallet.current = null;
  }, [s.chainId]);
  const close = () => {
    clearSecrets();
    setDialog(null);
    returnFocus.current?.focus();
  };
  const active = useRef(true),
    inFlight = useRef(false),
    modal = useRef<HTMLElement>(null),
    returnFocus = useRef<HTMLElement | null>(null);
  useEffect(() => {
    active.current = true;
    return () => {
      active.current = false;
    };
  }, []);
  useEffect(() => {
    const target = importedWallet.current;
    if (
      !target ||
      busy ||
      externalBusy ||
      !s.selectionToken ||
      !api.selectWallet
    )
      return;
    if (!s.wallets.some((w) => w.address === target && w.backupConfirmed))
      return;
    // Consume once: a failed read must not repeatedly change wallet selection.
    importedWallet.current = null;
    setNote(
      "Checking the imported wallet's existing funds. This check does not approve spending.",
    );
    void onSelect(target);
  }, [s, busy, externalBusy, api, onSelect]);
  useEffect(() => {
    if (!dialog) return;
    const controls = () =>
      modal.current?.querySelectorAll<HTMLElement>(
        "button:not(:disabled), input:not(:disabled)",
      );
    controls()?.[0]?.focus();
    const handle = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !inFlight.current) {
        close();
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
      const epoch = secretEpoch.current;
      const isPrivate =
        protectedMode &&
        ["create", "import", "backup", "confirm"].includes(request.operation);
      let result;
      if (isPrivate) {
        if (!api.privateWalletAction)
          throw new Error("Private actions unavailable");
        const privateRequest =
          request.operation === "import"
            ? { ...request, secret: secretInput.current?.value ?? "" }
            : { ...request };
        if (secretInput.current) secretInput.current.value = "";
        try {
          result = await api.privateWalletAction(
            privateRequest as PrivateWalletAction,
          );
        } finally {
          if ("secret" in privateRequest) privateRequest.secret = "";
        }
        if ("secret" in result) {
          if (
            active.current &&
            epoch === secretEpoch.current &&
            document.hasFocus() &&
            !document.hidden
          ) {
            recovery.current = result.secret;
            setHasRecovery(true);
            setRevealed(false);
          }
          result.secret = "";
          return;
        }
      } else {
        result = await api.walletAction(request);
      }
      if (
        !active.current ||
        ("chainId" in request && request.chainId !== activeChain.current)
      )
        return;
      if (
        request.operation === "import" &&
        result.state === "completed" &&
        result.address
      )
        importedWallet.current = result.address;
      setNote(
        result.state === "completed"
          ? request.operation === "backup"
            ? "Sample preview only: no recovery information was accessed."
            : request.operation === "import"
              ? `Wallet imported: ${short(result.address ?? null)}. Confirm its backup to check existing funds and escrow. This does not approve spending or another deposit.`
              : request.operation === "confirm"
                ? "Backup confirmed."
                : request.operation === "retry"
                  ? "Waiting for the agent to acknowledge the current wallet."
                  : `${protectedMode ? "Wallet" : "Sample wallet"} added: ${short(result.address ?? null)}. Back up and confirm it before using it for payments.`
          : "The action is pending. Check the wallet list before trying again.",
      );
      close();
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
  const begin = (request: WalletAction) => {
    setNote("");
    setSaved(false);
    returnFocus.current = document.activeElement as HTMLElement;
    clearSecrets();
    setDialog(request);
  };
  const disabled =
    busy ||
    externalBusy ||
    !api.walletAction ||
    (protectedMode && !api.privateWalletAction) ||
    !s.chainId;
  const titles: Record<string, string> = {
    create: protectedMode ? "Create wallet" : "Create sample wallet",
    import: protectedMode ? "Import wallet" : "Import sample wallet",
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
      {note && !dialog && (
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
            {note && <p role="alert">{note}</p>}
            {protectedMode ? (
              <p>
                <strong>
                  {s.chainId === 8453
                    ? "Base Mainnet · real funds"
                    : "Base Sepolia · test funds"}
                </strong>
                . This action does not approve spending or a deposit. Recovery
                information stays on this Mac.
              </p>
            ) : (
              <p>
                <strong>Sample data only.</strong> This preview never creates
                real keys or accesses installed custody.
              </p>
            )}
            {"address" in dialog && <code>{dialog.address}</code>}
            {dialog.operation === "import" &&
              (protectedMode ? (
                <label>
                  Recovery phrase or private key
                  <input
                    ref={secretInput}
                    type="password"
                    autoComplete="off"
                    autoCorrect="off"
                    autoCapitalize="none"
                    spellCheck={false}
                    maxLength={2048}
                    disabled={busy}
                    aria-label="Recovery phrase or private key"
                    data-private="true"
                  />
                  <small>
                    Enter it here only, never in chat. Cleared when submitted or
                    when this window loses focus.
                  </small>
                </label>
              ) : (
                <p>
                  This test imports an empty sample wallet. Never enter real
                  recovery information in a preview.
                </p>
              ))}
            {dialog.operation === "import" && protectedMode && (
              <p>
                After you confirm the backup, this app checks existing funds and
                escrow on the selected network. Previous charges and pending
                payments remain attached to the wallet. You review spending
                permission separately.
              </p>
            )}
            {dialog.operation === "backup" &&
              (protectedMode ? (
                <div>
                  <p>
                    View recovery information privately. Save an independent
                    backup before confirming it. It clears after one minute or
                    when this window loses focus.
                  </p>
                  {hasRecovery && (
                    <>
                      <input
                        ref={recoveryInput}
                        aria-label="Recovery information"
                        type={revealed ? "text" : "password"}
                        value={recovery.current}
                        readOnly
                        autoComplete="off"
                        spellCheck={false}
                        data-private="true"
                      />
                      <button onClick={() => setRevealed(!revealed)}>
                        {revealed ? "Hide" : "Reveal"}
                      </button>
                    </>
                  )}
                </div>
              ) : (
                <p>This sample wallet has no recovery phrase.</p>
              ))}
            {dialog.operation === "create" && (
              <p>
                Create an empty {protectedMode ? "wallet" : "sample wallet"} on{" "}
                {s.chainId === 84532 ? "Base Sepolia" : "Base Mainnet"}. No
                budget or deposit is approved.
              </p>
            )}
            {["confirm", "import"].includes(dialog.operation) && (
              <label className="backup-check">
                <input
                  type="checkbox"
                  checked={saved}
                  onChange={(e) => setSaved(e.target.checked)}
                />
                I have securely saved an independent backup
                {protectedMode ? "." : " (simulated)."}
              </label>
            )}
            <div className="actions">
              <button
                disabled={busy}
                onClick={() => {
                  close();
                }}
              >
                Cancel
              </button>
              <button
                className="primary"
                disabled={
                  busy ||
                  hasRecovery ||
                  (["confirm", "import"].includes(dialog.operation) && !saved)
                }
                onClick={() => void perform(dialog)}
              >
                {dialog.operation === "backup"
                  ? protectedMode
                    ? "View recovery information"
                    : "Simulate private view"
                  : titles[dialog.operation]}
              </button>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
