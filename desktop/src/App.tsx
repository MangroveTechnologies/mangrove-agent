import { EscrowReturn } from "./EscrowReturn";
import { ManagementPanel, ChannelSelection } from "./Management";
import { useEffect, useRef, useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Clock,
  ChevronRight,
  History,
  LayoutDashboard,
  LockKeyhole,
  RefreshCw,
  ShieldCheck,
  SlidersHorizontal,
  Terminal,
  Vault,
  Wallet,
  X,
} from "lucide-react";
import { connect, type DesktopAPI } from "./api";
import { WalletManager } from "./WalletManager";
import { WalletRecovery } from "./WalletRecovery";
import { SetupWizard } from "./SetupWizard";
import mangroveLogo from "./assets/mangrove-logo.png";
import { useDesktop } from "./useDesktop";
import {
  currentCredit,
  hasCurrentAccounting,
  canLaunchClaude,
  money,
  readiness,
  scenarioLabels,
  short,
  timeLabel,
  type Scenario,
} from "./model";
const pages = [
  ["overview", "Overview", LayoutDashboard],
  ["setup", "Wallet & limits", SlidersHorizontal],
  ["escrow", "Escrow", Vault],
  ["wallets", "Wallets", Wallet],
  ["history", "History", History],
] as const;
type Page = (typeof pages)[number][0];
function Amount({ value }: { value: string | null }) {
  return (
    <>
      {money(value)}
      {value !== null && <span className="unit"> USDC</span>}
    </>
  );
}
function Ledger({ rows }: { rows: [string, React.ReactNode][] }) {
  return (
    <dl className="ledger">
      {rows.map(([label, value]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}
export function App({
  factory = connect,
}: {
  factory?: () => Promise<DesktopAPI>;
}) {
  const {
    api,
    snapshot: s,
    lastAccounting,
    busy,
    refreshing,
    selecting,
    error,
    reads,
    refresh,
    selectWallet,
    reloadStatus,
    setScenario,
  } = useDesktop(factory);
  const [page, setPage] = useState<Page>("overview"),
    [scenario, setPreview] = useState<Scenario>("ready"),
    [dialog, setDialog] = useState<string | null>(null),
    [handoffNote, setHandoffNote] = useState(""),
    [dismissed, setDismissed] = useState<string | null>(null),
    [launching, setLaunching] = useState(false),
    [now, setNow] = useState(Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const onboardedProfile = useRef<number | null>(null);
  useEffect(() => {
    if (s?.chainId && onboardedProfile.current !== s.chainId) {
      onboardedProfile.current = s.chainId;
      if (!s.wallets.length) setPage("wallets");
    }
  }, [s]);
  const dialogRef = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!dialog) return;
    const previous = document.activeElement as HTMLElement | null;
    const handler = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setDialog(null);
        return;
      }
      if (event.key === "Tab") {
        const controls = dialogRef.current?.querySelectorAll<HTMLButtonElement>(
          "button:not(:disabled)",
        );
        if (!controls?.length) return;
        const first = controls[0],
          last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    document.addEventListener("keydown", handler);
    return () => {
      document.removeEventListener("keydown", handler);
      previous?.focus();
    };
  }, [dialog]);
  const navigate = (p: Page) => {
    setPage(p);
    setHandoffNote("");
  };
  const d = s ? readiness(s, now) : null;
  const noticeKey = JSON.stringify([
    s?.selectedWallet,
    s?.selectionToken,
    error,
    d?.title,
    d?.detail,
  ]);
  useEffect(() => setDismissed(null), [noticeKey]);
  const launchFlight = useRef(false);
  const canLaunch = !!(
    api?.openClaude &&
    s &&
    canLaunchClaude(s, now) &&
    !error &&
    !selecting &&
    !refreshing &&
    !launching
  );
  async function openClaude() {
    if (!canLaunch || !s || !api?.openClaude || launchFlight.current) return;
    launchFlight.current = true;
    setLaunching(true);
    setHandoffNote("");
    try {
      await api.openClaude(s.selectedWallet!, s.chainId!, s.selectionToken!);
      setHandoffNote(
        api.mode === "demo"
          ? "Preview only: no Terminal was opened."
          : "Restricted Claude Terminal requested.",
      );
    } catch {
      setHandoffNote(
        "Claude could not be opened. Refresh wallet status before trying again.",
      );
      reloadStatus();
    } finally {
      launchFlight.current = false;
      setLaunching(false);
    }
  }
  const credit = s && !error ? currentCredit(s, now) : null;
  // Cached amounts are display-only. Eligibility and approval continue using s.
  const displayedAccounting = credit !== null ? s : lastAccounting;
  const displayedCredit =
    credit ?? displayedAccounting?.accounting.available ?? null;
  const accountingLabel =
    credit === null
      ? `Last checked ${timeLabel(displayedAccounting?.accounting.checkedAt ?? null)} · refresh to verify`
      : null;
  const cached = s?.balance.state !== "verified" || Boolean(error);
  const walletValue = s
    ? s.balance.state === "verified"
      ? s.balance.wallet
      : s.balance.lastKnown
    : null;
  const remainingBudget =
    displayedAccounting &&
    displayedAccounting.limits.total !== null &&
    displayedAccounting.limits.spent !== null &&
    displayedAccounting.limits.fees !== null
      ? (BigInt(displayedAccounting.limits.total) >
        BigInt(displayedAccounting.limits.spent) +
          BigInt(displayedAccounting.limits.fees)
          ? BigInt(displayedAccounting.limits.total) -
            BigInt(displayedAccounting.limits.spent) -
            BigInt(displayedAccounting.limits.fees)
          : 0n
        ).toString()
      : null;
  const metrics = (compact = false) =>
    s && (
      <div
        className={`metrics ${compact ? "compact" : ""}`}
        aria-label="Wallet balances and approved limit"
      >
        <section className="metric">
          <span className="muted">In your wallet</span>
          <div className="value">
            <Amount value={walletValue} />
          </div>
          <small>
            {cached ? "Last known · not a fresh balance" : "Outside escrow"}
          </small>
        </section>
        <section className="metric">
          <span className="muted">In selected escrow</span>
          <div className="value">
            <Amount value={displayedCredit} />
          </div>
          <small>
            {accountingLabel ??
              (d?.level === "ok" && !error
                ? "After charges and pending payments"
                : "Payments blocked · funds remain in escrow")}
          </small>
        </section>
        <section className="metric">
          <span className="muted">Unspent allowance</span>
          <div className="value">
            <Amount value={remainingBudget} />
          </div>
          <small>
            {s.recovery?.permissionRequired && s.limits.total === "0"
              ? "Not approved on this installation"
              : (accountingLabel ??
                (d?.level === "ok" && !error
                  ? "Approved limit minus charges · includes escrow"
                  : "Payments blocked · approved limit minus charges"))}
          </small>
        </section>
      </div>
    );
  const walletbar = s && (
    <div className="walletbar">
      <label>
        Payment wallet
        <select
          aria-label="Payment wallet"
          value={s.selectedWallet ?? ""}
          disabled={busy || !api?.selectWallet || !s.selectionToken}
          onChange={(e) => void selectWallet(e.target.value)}
        >
          {!s.selectedWallet && <option value="">No wallet selected</option>}
          {s.wallets.map((w, i) => (
            <option
              key={w.address}
              value={w.address}
              disabled={!w.backupConfirmed}
            >
              {i === 0 ? "My wallet" : "Wallet " + (i + 1)} · {short(w.address)}
            </option>
          ))}
        </select>
        {!api?.selectWallet && (
          <small>Switch wallets in the protected application.</small>
        )}
      </label>
      <div className="refresh">
        <button onClick={() => void refresh()} disabled={refreshing || !api}>
          <RefreshCw size={16} className={refreshing ? "spin" : ""} />
          {refreshing ? "Checking…" : "Refresh balance"}
        </button>
        <small>
          Wallet checked{" "}
          {timeLabel(
            cached
              ? (s.balance.lastCheckedAt ?? s.balance.checkedAt)
              : s.balance.checkedAt,
          )}
        </small>
      </div>
    </div>
  );
  const status = d && dismissed !== noticeKey && (
    <section
      className={`status ${error || d.level === "warning" ? "warning" : d.level === "info" ? "info" : ""}`}
      role="status"
    >
      <button
        className="notice-close"
        aria-label="Dismiss notification"
        title="Dismiss notification"
        onClick={() => setDismissed(noticeKey)}
      >
        <X size={18} />
      </button>
      {error || d.level === "warning" ? (
        <AlertCircle />
      ) : d.level === "info" ? (
        <Clock />
      ) : (
        <CheckCircle2 />
      )}
      <div>
        <h2>{error ? "Connection not verified" : d.title}</h2>
        <p>{error ?? d.detail}</p>
      </div>
      {(error ||
        (d.level !== "ok" &&
          d.action &&
          !(d.route === "escrow" && page === "escrow"))) && (
        <button
          disabled={error || d.route === "refresh" ? refreshing : busy}
          onClick={() =>
            error || d.route === "refresh"
              ? void refresh()
              : d.route === "history"
                ? navigate("history")
                : d.route === "setup"
                  ? navigate("setup")
                  : d.route === "escrow"
                    ? navigate("escrow")
                    : navigate("wallets")
          }
        >
          {error ? "Retry connection" : d.action}
        </button>
      )}
    </section>
  );
  return (
    <div className="app">
      <nav className="navigation" aria-label="Main navigation">
        <div className="brand">
          <img className="brand-logo" src={mangroveLogo} alt="Mangrove logo" />
          <span aria-hidden="true">Mangrove</span>
        </div>
        {pages.map(([id, label, Icon]) => (
          <button
            key={id}
            aria-current={page === id ? "page" : undefined}
            onClick={() => navigate(id)}
          >
            <Icon size={17} />
            {label}
          </button>
        ))}
        <button
          className="open-claude"
          disabled={!canLaunch}
          onClick={() => void openClaude()}
          title={
            canLaunch
              ? "Open Claude in the restricted Terminal"
              : "Requires a backed-up wallet, active allowance and verified usable escrow, including eligible finalizing deposits."
          }
        >
          <Terminal size={18} />
          {launching ? "Opening Claude…" : "Open Claude"}
        </button>
      </nav>
      {import.meta.env.DEV &&
        import.meta.env.VITE_PREVIEW_CONTROLS === "1" &&
        api?.mode === "demo" && (
          <div className="demo-bar">
            <span>
              <strong>Sample data only</strong> · No real wallet connection or
              approvals
            </span>
            <label>
              Next refresh
              <select
                aria-label="Next refresh scenario"
                value={scenario}
                onChange={(e) => {
                  const v = e.target.value as Scenario;
                  setPreview(v);
                  setScenario(v);
                }}
              >
                {Object.entries(scenarioLabels).map(([v, label]) => (
                  <option key={v} value={v}>
                    {label}
                  </option>
                ))}
              </select>
            </label>
            <small>
              Balance reads: <output aria-label="Balance reads">{reads}</output>
            </small>
          </div>
        )}
      <main>
        <header className="page-heading">
          <div>
            <p className="eyebrow">WALLET WORKSPACE</p>
            <p aria-label="Wallet network">
              {s?.chainId === 8453
                ? "Base Mainnet · Real USDC"
                : s?.chainId === 84532
                  ? "Base Sepolia · Test USDC"
                  : "Network not verified"}
            </p>
            <h1>
              {
                {
                  overview: "Your wallet",
                  setup: "Wallet & limits",
                  escrow: "Escrow channels",
                  wallets: "Manage wallets",
                  history: "History",
                }[page]
              }
            </h1>
            <p className="muted">
              {
                {
                  overview:
                    "Your money and spending permission, clearly separated.",
                  setup:
                    "Balances stay visible. Changes stay in protected custody.",
                  escrow: "Review usable credit and the channels behind it.",
                  wallets:
                    "Add a wallet, confirm its backup, then choose it for payments.",
                  history:
                    "Original approvals and deposit requests stay traceable.",
                }[page]
              }
            </p>
          </div>
        </header>
        {!s ? (
          <section className="panel" role="status">
            <h2>
              {error ? "Connection unavailable" : "Loading wallet status…"}
            </h2>
            <p>{error ?? "No wallet amounts are assumed while connecting."}</p>
            <button disabled={busy} onClick={() => void refresh()}>
              Retry connection
            </button>
          </section>
        ) : (
          <>
            {page !== "wallets" && walletbar}
            {page === "overview" && (
              <>
                {status}
                {metrics()}
                {s.recovery?.permissionRequired && (
                  <WalletRecovery
                    snapshot={s}
                    busy={busy}
                    disconnected={!!error}
                    now={now}
                    onRefresh={refresh}
                    onSetup={() => navigate("setup")}
                    onEscrow={() => navigate("escrow")}
                  />
                )}
                <section className="panel">
                  <div className="section-heading">
                    <h2>How your limit is used</h2>
                    <button className="quiet" onClick={() => navigate("setup")}>
                      Review limit <ChevronRight size={16} />
                    </button>
                  </div>
                  <Ledger
                    rows={[
                      ["Approved total", <Amount value={s.limits.total} />],
                      ["Spent on tools", <Amount value={s.limits.spent} />],
                      ["Funding charges", <Amount value={s.limits.fees} />],
                      ["In escrow", <Amount value={s.limits.escrow} />],
                      [
                        "All commitments",
                        <Amount value={s.limits.committed} />,
                      ],
                      [
                        "Not yet allocated",
                        <Amount value={s.limits.unallocated} />,
                      ],
                    ]}
                  />
                  <small>
                    Escrow is part of the limit. A deposit and its tool charges
                    are not counted twice.
                  </small>
                  <details>
                    <summary>Payment details</summary>
                    <Ledger
                      rows={[
                        [
                          "Per-payment limit",
                          <Amount value={s.limits.perPayment} />,
                        ],
                        [
                          "Unresolved ownership holds",
                          <Amount value={s.limits.unknownHolds} />,
                        ],
                        [
                          "Accounting checked",
                          timeLabel(s.accounting.checkedAt),
                        ],
                        [
                          "Wallet",
                          <code>{s.selectedWallet ?? "Not selected"}</code>,
                        ],
                        ["Selection", s.selectionState.replaceAll("_", " ")],
                      ]}
                    />
                  </details>
                </section>
              </>
            )}
            {page === "setup" && api && (
              <>
                {metrics(true)}
                <SetupWizard
                  key={`${s.selectedWallet}:${s.chainId}`}
                  api={api}
                  snapshot={s}
                  now={now}
                  disconnected={!!error}
                  onDone={() => navigate("overview")}
                  onRefresh={refresh}
                  refreshing={refreshing}
                />
              </>
            )}
            {page === "escrow" && (
              <>
                {s.planState &&
                  !["draft", "ready", "cancelled"].includes(s.planState) && (
                    <section className="panel">
                      <h2>
                        {s.planState === "funding_finalizing"
                          ? "Deposit finalizing"
                          : s.planState === "needs_review"
                            ? "Deposit setup needs review"
                            : "Deposit setup in progress"}
                      </h2>
                      <p>
                        {s.planState === "funding_finalizing"
                          ? "The deposit is included on-chain. Usable credit still requires current verification."
                          : "A saved funding request is not yet confirmed escrow credit. Preserve the original request; do not deposit again."}
                      </p>
                      <button onClick={() => navigate("setup")}>
                        View original deposit
                      </button>
                    </section>
                  )}

                {status}
                <section className="panel">
                  <h2>Your channels</h2>
                  {s.channels.length === 0 ? (
                    <p>
                      No currently verified channels are available. Refresh
                      balances or review the protected wallet.
                    </p>
                  ) : (
                    s.channels.map((c) => (
                      <article className="channel" key={c.id}>
                        <div className="section-heading">
                          <h3>{short(c.id)}</h3>
                          <span className="badge neutral">
                            {c.selected ? "Selected" : "Not selected"}
                          </span>
                        </div>
                        <Ledger
                          rows={[
                            ["State", c.state.replaceAll("_", " ")],
                            [
                              "Available credit",
                              <Amount
                                value={
                                  !hasCurrentAccounting(s, now) || error
                                    ? null
                                    : c.available
                                }
                              />,
                            ],
                            [
                              "Eligible for selection",
                              c.eligible &&
                              hasCurrentAccounting(s, now) &&
                              !error
                                ? "Verified eligible"
                                : "Not currently verified as eligible",
                            ],
                          ]}
                        />
                      </article>
                    ))
                  )}
                  <div className="row">
                    {api && (
                      <ChannelSelection
                        api={api}
                        snapshot={s}
                        disconnected={!!error}
                        onReload={reloadStatus}
                      />
                    )}
                    {credit !== null &&
                      s.balance.state === "verified" &&
                      s.balance.wallet !== null &&
                      BigInt(s.balance.wallet) > 0n &&
                      s.accounting.restricted === "0" &&
                      !s.channels.some(
                        (c) =>
                          c.selected &&
                          ["review", "pending", "withdrawing"].includes(
                            c.state,
                          ),
                      ) && (
                        <button onClick={() => navigate("setup")}>
                          Add funds to escrow
                        </button>
                      )}
                  </div>
                  {api && (
                    <EscrowReturn
                      api={api}
                      snapshot={s}
                      onReload={reloadStatus}
                      disconnected={!!error}
                    />
                  )}
                  <details>
                    <summary>Independent on-chain withdrawal</summary>
                    <p>
                      If the service cannot cooperate, the existing independent
                      on-chain withdrawal remains available through the
                      protected administrator workflow. Native signing for that
                      exceptional path is not available yet. It requires gas and
                      the channel waiting period; do not delete wallet data or
                      existing holds.
                    </p>
                  </details>
                </section>
              </>
            )}
            {page === "wallets" && api && (
              <>
                <WalletManager
                  api={api}
                  snapshot={s}
                  externalBusy={busy}
                  onSelect={selectWallet}
                  onReload={reloadStatus}
                  onSetup={() => navigate("setup")}
                />
                <WalletRecovery
                  snapshot={s}
                  busy={busy}
                  disconnected={!!error}
                  now={now}
                  onRefresh={refresh}
                  onSetup={() => navigate("setup")}
                  onEscrow={() => navigate("escrow")}
                />
              </>
            )}
            {page === "history" && api && (
              <ManagementPanel
                key={`${s.selectedWallet}/${s.selectionToken}`}
                api={api}
                snapshot={s}
                disconnected={!!error}
                onReload={reloadStatus}
              />
            )}
          </>
        )}
        <p className="handoff-note" role="status">
          {handoffNote}
        </p>
        <footer className="security-note">
          <ShieldCheck size={16} />
          <span>
            {api?.mode === "demo"
              ? "Local preview · simulated balances and approvals only."
              : "Custody checks remain enforced by the protected service."}
          </span>
        </footer>
      </main>
      {dialog && (
        <div className="modal-backdrop" onClick={() => setDialog(null)}>
          <section
            ref={dialogRef}
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="dialog-title"
            onClick={(e) => e.stopPropagation()}
          >
            <button
              className="close"
              autoFocus
              aria-label="Close"
              onClick={() => setDialog(null)}
            >
              <X size={20} />
            </button>
            <LockKeyhole size={28} />
            <h2 id="dialog-title">{dialog}</h2>
            <p>
              This is a local preview with sample data. It cannot contact your
              installed custody service.
            </p>
            <p>
              Wallet creation, import, backup, limit approvals, escrow funding
              and recovery remain available in your existing protected Mangrove
              window.
            </p>
            <button className="primary" onClick={() => setDialog(null)}>
              Return to preview
            </button>
          </section>
        </div>
      )}
    </div>
  );
}
