import { useEffect, useRef, useState } from "react";
import type { DesktopAPI } from "./api";
import { money, timeLabel, type Snapshot } from "./model";
import {
  budgetBounds,
  decimal,
  validateBudget,
  type Setup,
  type SetupRequest,
} from "./setup";
export function SetupWizard({
  api,
  snapshot: s,
  now,
  disconnected,
  onDone,
  onRefresh,
  refreshing = false,
}: {
  api: DesktopAPI;
  snapshot: Snapshot;
  now: number;
  disconnected: boolean;
  onDone: () => void;
  onRefresh?: () => Promise<void>;
  refreshing?: boolean;
}) {
  const [step, setStep] = useState(0),
    [budget, setBudget] = useState(""),
    [deposit, setDeposit] = useState("0"),
    [adding, setAdding] = useState(false),
    [setup, setSetup] = useState<Setup>({ plan: null }),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [loaded, setLoaded] = useState(false);
  const inFlight = useRef(false),
    alive = useRef(true);
  const refreshAction = useRef(onRefresh);
  refreshAction.current = onRefresh;
  useEffect(() => {
    // One refresh on entry or wallet/network change; never an error retry loop.
    void refreshAction.current?.().catch(() => {
      if (alive.current)
        setError(
          "Could not refresh existing funds. No permission or deposit was approved.",
        );
    });
  }, [s.selectedWallet, s.chainId]);
  const p = setup.plan;
  let bounds: ReturnType<typeof budgetBounds> | null = null,
    blocked = "";
  try {
    if (refreshing)
      throw new Error("Checking existing funds before budget review…");
    if (disconnected)
      throw new Error("Connection unavailable. Refresh before continuing.");
    bounds = budgetBounds(s, now);
  } catch (e) {
    blocked = (e as Error).message;
  }
  const call = async (request: SetupRequest) => {
    if (!api.setup || inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await api.setup(request);
      if (!alive.current) return;
      setSetup(result);
      setLoaded(true);
      if (result.plan) setStep(3);
      else if (request.operation === "cancel") setStep(1);
    } catch {
      if (alive.current)
        setError(
          "Could not confirm the request. Check status before retrying. Changed funds or terms require a new review; existing requests and holds remain in place.",
        );
    } finally {
      inFlight.current = false;
      if (alive.current) setBusy(false);
    }
  };
  useEffect(() => {
    alive.current = true;
    void call({ operation: "read" });
    return () => {
      alive.current = false;
    };
  }, [api]);
  useEffect(() => {
    if (!p || ["draft", "ready", "needs_review"].includes(p.state)) return;
    const timer = setInterval(() => void call({ operation: "read" }), 5000);
    return () => clearInterval(timer);
  }, [p?.state, api]);
  const advance = () => {
    try {
      if (blocked || !bounds) throw new Error(blocked);
      if (step === 0) {
        if (bounds.maximum === 0n)
          throw new Error(
            "Add funds to this wallet, then refresh its balance.",
          );
        if (!budget) {
          const approved = BigInt(s.limits.total ?? "0") - bounds.spent;
          setBudget(
            decimal(
              approved >= bounds.minimum &&
                approved <= bounds.maximum &&
                approved > 0n
                ? approved
                : bounds.maximum,
            ),
          );
        }
        setStep(1);
      } else {
        const terms = validateBudget(
          s,
          budget,
          step === 1 ? "0" : adding ? deposit : "0",
          now,
        );
        if (step === 1) setStep(2);
        else
          void call({
            operation: "prepare",
            budget: terms.remaining.toString(),
            deposit: terms.funding.toString(),
          });
      }
      setError("");
    } catch (e) {
      setError((e as Error).message);
    }
  };
  const row = (label: string, value: string) => (
    <div>
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  );
  const usdc = (value: string) => `${money(value)} USDC`;
  return (
    <>
      <div className="steps" aria-label="Setup stages">
        {["Wallet", "Budget", "Escrow", "Review"].map((name, i) => (
          <span
            key={name}
            className={step === i ? "active-step" : ""}
            aria-current={step === i ? "step" : undefined}
          >
            {i + 1} {name}
          </span>
        ))}
      </div>
      <section className="panel setup-panel" aria-busy={busy}>
        <h2>
          {
            [
              "Your payment wallet",
              "Set your remaining budget",
              "Add money for tools",
              "Review your setup",
            ][step]
          }
        </h2>
        {blocked && (
          <p className="inline-warning" role="status">
            {blocked}
            {p?.state === "draft" && " Your budget has not been approved."}
          </p>
        )}
        {blocked && onRefresh && (
          <button
            disabled={busy || refreshing}
            onClick={() =>
              void onRefresh().catch(() =>
                setError("Could not refresh existing funds."),
              )
            }
          >
            {refreshing ? "Checking existing funds…" : "Check existing funds"}
          </button>
        )}
        {error && (
          <p className="inline-warning" role="alert">
            {error}
          </p>
        )}
        {setup.legacyPending && (
          <p className="inline-warning">
            An earlier setup is unfinished. Review its original request in
            History before starting another.
          </p>
        )}
        {!api.setup && (
          <p>
            Setup is unavailable in this version of the protected connection.
          </p>
        )}
        {step === 0 && (
          <>
            <p>Use the wallet selector above to choose your payment wallet.</p>
            <code>{s.selectedWallet ?? "No wallet selected"}</code>
            <p>
              {s.wallets.find((w) => w.address === s.selectedWallet)
                ?.backupConfirmed
                ? "Backup confirmed"
                : "Backup confirmation needed"}
            </p>
            {bounds?.maximum === 0n && (
              <p className="inline-warning">
                Add USDC to this wallet on the selected network, then click
                Refresh balance.
              </p>
            )}
          </>
        )}
        {step === 1 && (
          <>
            <p>
              The most you want to allow for future tool use, including money
              already in escrow. This does not move money.
            </p>
            <label className="amount-field">
              Remaining spending budget (USDC)
              <input
                autoFocus
                inputMode="decimal"
                value={budget}
                onChange={(e) => setBudget(e.target.value)}
                aria-describedby="budget-range"
              />
            </label>
            <p id="budget-range">
              {bounds
                ? `Choose ${decimal(bounds.minimum)}–${decimal(bounds.maximum)} USDC. ${decimal(bounds.minimum)} USDC is already reserved.`
                : "Verified amounts are required."}
            </p>
            <small>Your existing per-payment limit stays unchanged.</small>
          </>
        )}
        {step === 2 && (
          <>
            <p>
              Your chosen budget: <strong>{budget} USDC</strong>. Move only the
              amount you want available for tools now.
            </p>
            <fieldset className="funding-options">
              <legend>Escrow funding</legend>
              <label>
                <input
                  type="radio"
                  name="funding"
                  checked={!adding}
                  onChange={() => setAdding(false)}
                />
                No new deposit
              </label>
              <label>
                <input
                  type="radio"
                  name="funding"
                  checked={adding}
                  onChange={() => setAdding(true)}
                />
                Add funds to escrow
              </label>
            </fieldset>
            {adding ? (
              <>
                <label className="amount-field">
                  Deposit amount (USDC)
                  <input
                    autoFocus
                    inputMode="decimal"
                    value={deposit}
                    onChange={(e) => setDeposit(e.target.value)}
                  />
                </label>
                <p>
                  Minimum 5 USDC. A 0.000001 USDC funding charge comes from the
                  deposit.
                </p>
              </>
            ) : (
              <p>
                {s.accounting.available === "0"
                  ? "No funds are currently available for tools. You can save a budget now and fund escrow later."
                  : "Keep using your verified existing tool credit. No money moves."}
              </p>
            )}
            <small>
              A healthy existing channel can be funded again. A reviewed or
              restricted channel cannot be bypassed.
            </small>
          </>
        )}
        {step === 3 && p && (
          <>
            <dl className="ledger">
              {row("Wallet", p.wallet)}
              {row(
                "Network",
                p.chainId === 84532
                  ? "Base Sepolia · testnet"
                  : `Chain ${p.chainId}`,
              )}
              {row("Remaining budget", usdc(p.budget))}
              {row("New deposit", usdc(p.deposit))}
              {row(
                "Planned wallet balance",
                usdc((BigInt(p.walletBalance) - BigInt(p.deposit)).toString()),
              )}
              {row(
                "Planned escrow after funding charge",
                usdc(
                  (
                    BigInt(p.escrowBalance) +
                    BigInt(p.deposit) -
                    BigInt(p.fee)
                  ).toString(),
                ),
              )}
              {row("Funding charge (within deposit)", usdc(p.fee))}
              {row("Per-payment limit", usdc(p.perPayment))}
            </dl>
            <details>
              <summary>Approval details</summary>
              <dl className="ledger">
                {row("Previously spent", usdc(p.spent))}
                {row(
                  "Total custody limit including past spending",
                  usdc(p.total),
                )}
                {row("Service", p.origin)}
                {row("Receiver authorizer", p.authorizer)}
                {row("Recipient", p.payee)}
                {row("Channel", p.channel)}
                {row("Withdrawal waiting period", `${p.withdrawDelay} seconds`)}
              </dl>
            </details>
            {p.state === "draft" && (
              <p>
                Approve the budget first. Any deposit requires a separate exact
                approval after the agent acknowledges the budget.
              </p>
            )}
            {p.state === "permissions_pending" && (
              <p role="status">
                Waiting for the agent to acknowledge your budget. No deposit has
                been approved.
              </p>
            )}
            {p.state === "funding_finalizing" && (
              <p role="status">
                Deposit included on-chain; final confirmation is pending. Paid
                tools may use verified provisional credit when enabled. Opening
                Claude does not approve a payment.
              </p>
            )}
            {[
              "funding_requested",
              "funding_submitting",
              "funding_queued",
            ].includes(p.state) && (
              <p role="status">
                The original deposit is being prepared or submitted. Submission
                alone is not verified escrow credit. Do not create another
                deposit.
              </p>
            )}
            {p.state === "ready" && (
              <p role="status">
                Setup complete.
                {p.deposit === "0"
                  ? " No money was deposited."
                  : " The deposit workflow completed."}{" "}
                Refresh balances to check current tool availability.
              </p>
            )}
            {p.state === "needs_review" && (
              <p className="inline-warning">
                {p.errorMessage ?? "The original request needs review."}
                {p.fundingState && (
                  <span> Deposit approval: {p.fundingState}.</span>
                )}
                {p.errorCode && <span> Reference: {p.errorCode}.</span>} Keep
                its existing identity and holds; do not create a replacement
                deposit.
              </p>
            )}
            {p.funding && (
              <section className="exact-deposit">
                <h3>Approve this exact deposit</h3>
                <dl className="ledger">
                  {row("From wallet", p.funding.wallet)}
                  {row("Network", String(p.funding.chainId))}
                  {row("Deposit", usdc(p.funding.amount))}
                  {row("Funding charge within deposit", usdc(p.funding.fee))}
                  {row("Deposit contract", p.funding.contract)}
                  {row("USDC token contract", p.funding.token)}
                  {row("Recipient", p.funding.recipient)}
                  {row("Cumulative authorization", usdc(p.funding.cumulative))}
                  {row(
                    "Withdrawal waiting period",
                    `${p.funding.withdrawDelay} seconds`,
                  )}
                  {row("Authorization expires", timeLabel(p.funding.expiresAt))}
                </dl>
                <p>
                  The agent may submit this exact deposit after approval. The
                  spending budget stays unchanged.
                </p>
              </section>
            )}
            {p.state.startsWith("funding_") && !p.funding && (
              <p role="status">
                Checking the original funding request:{" "}
                {p.state.replaceAll("_", " ")}. Funds remain reserved until
                confirmed.
              </p>
            )}
          </>
        )}
        <footer className="actions setup-actions">
          {error && (
            <button
              disabled={busy}
              onClick={() => void call({ operation: "read" })}
            >
              Check original request
            </button>
          )}
          {step > 0 && step < 3 && (
            <button
              disabled={busy}
              onClick={() => {
                setStep(step - 1);
                setError("");
              }}
            >
              Back
            </button>
          )}
          {step < 3 && (
            <button
              className="primary"
              disabled={
                busy ||
                !loaded ||
                !api.setup ||
                !!blocked ||
                setup.legacyPending ||
                bounds?.maximum === 0n
              }
              onClick={advance}
            >
              {step === 2 ? "Review setup" : "Continue"}
            </button>
          )}
          {p?.state === "draft" && step === 3 && (
            <>
              <button
                disabled={busy}
                onClick={() =>
                  void call({ operation: "cancel", id: p.id, digest: p.digest })
                }
              >
                Cancel changes
              </button>
              <button
                className="primary"
                disabled={busy || !!blocked}
                onClick={() =>
                  void call({
                    operation: "approve",
                    id: p.id,
                    digest: p.digest,
                  })
                }
              >
                {api.mode === "demo"
                  ? "Simulate budget approval"
                  : "Approve budget"}
              </button>
            </>
          )}
          {step === 3 && p && !["draft", "ready"].includes(p.state) && (
            <button
              disabled={busy}
              onClick={() => void call({ operation: "read" })}
            >
              Check status
            </button>
          )}
          {p?.canCancel && p.state !== "draft" && (
            <button
              disabled={busy}
              onClick={() =>
                void call({ operation: "cancel", id: p.id, digest: p.digest })
              }
            >
              Cancel pending setup
            </button>
          )}
          {p?.state === "needs_review" && (
            <button
              disabled={busy}
              onClick={() => void call({ operation: "retry", id: p.id })}
            >
              Recover original request
            </button>
          )}
          {p?.state === "ready" && (
            <>
              <button onClick={onDone}>Back to overview</button>
              <button
                onClick={() => {
                  setSetup({ plan: null });
                  setStep(0);
                }}
              >
                Change budget or funding
              </button>
            </>
          )}

          {step === 3 && p?.funding && (
            <button
              className="primary"
              disabled={busy || !!blocked || p.funding.expiresAt * 1000 <= now}
              onClick={() =>
                void call({
                  operation: "deposit",
                  id: p.funding!.id,
                  digest: p.funding!.digest,
                })
              }
            >
              {api.mode === "demo"
                ? "Simulate deposit approval"
                : "Approve exact deposit"}
            </button>
          )}
        </footer>
      </section>
    </>
  );
}
