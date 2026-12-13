# Risk Management — What Happens Behind the Scenes

This agent does **not** implement most risk controls itself — they are enforced
in two places, and you must understand both so you can explain to the
user what the system is doing, cite the right reason when a trade is blocked,
and **never rebuild a control that already exists.**

There are two layers: the **MangroveAI engine** (per-strategy, inside
`evaluate`) and **this agent** (portfolio-wide). The engine decides *what* to
trade and applies per-strategy gates; the agent owns the tick, executes, keeps
the book, and enforces the one control the engine structurally cannot: the
aggregate portfolio kill switch.

## Layer 1 — Engine-side, per strategy (MangroveAI `RiskManager`)

Every `evaluate` call runs these gates **before** returning an entry order. When
a gate blocks, the engine returns **no entry order** (and records a denial with
a reason). You see this as a tick that produced no new orders — it is not a bug;
it is risk management working. The gates (all per-strategy, config-driven via
the strategy's `execution_config`):

- **`max_open_positions`** — caps concurrent open positions. Denial: `max_positions`.
- **`max_trades_per_day`** — daily entry cap. Denial: `daily_limit`.
- **Loss pause** (`cooldown_model='trades'`, canonical) — three consecutive net
  losing closes or cumulative net losses of 6% of the reset baseline start a
  nominal 36-primary-bar pause, with configured floor/cap (defaults 24h/14d).
  After all pauses end, new alpha entries use half size until three alpha
  positions close; a negative net resume result starts another pause. Three
  consecutive pauses latch a stop. Core allocations honor holds but do not scale
  or consume alpha resume counts. Explicit `bars` retains per-timeframe rolling
  windows in `cooldown_config`. Denial: `cooldown`.
- **`max_hold_bars`** — force-exits a position held too long (a time-based exit,
  not an entry gate).
- **Peak-drawdown pause** (`max_drawdown_limit`, default **20%**) — `trades`
  measures marked cash plus holdings, including unrealized PnL, against its
  high-water mark. A breach denies entries (`max_drawdown`), starts a nominal
  72-primary-bar pause with the same duration bounds and counts a strike.
  Expiry re-baselines the peak and opens the alpha resume window. Explicit
  `bars` instead measures closed equity (cash plus holdings at entry cost) and
  uses its per-timeframe long cooldown. Protective exits continue in both.
- **Deposit stop** (`max_drawdown_halt_limit`, default **20%**) — both models
  compare closed-equity losses with cumulative gross deposits and latch an entry
  halt. Unrealized price swings do not trip this stop. Protective exits remain
  monitored until the actual book is flat; restart requires explicit user action.

**Position sizing** (also engine-side): risk-per-trade budget, volatility
adjustment, and the `v1`/`v2` cash-reserve clamp. Not a halt — it scales the
size of an allowed trade.

You do not configure or re-implement any of this. To explain the knobs to a
user, they live in the strategy's `execution_config`; describe them, don't
duplicate them.

## Layer 2 — Agent-side, portfolio-wide (this repo — the kill switch)

The engine sees one strategy per evaluation. The agent owns the aggregate live
book (allocations, trades and positions in SQLite), so `portfolio_risk_service`
enforces the **portfolio kill switch**:

- **What it measures:** live-book drawdown on a **realized-P&L** basis —
  `book_value = Σ active live allocations + Σ realized P&L of live strategies` —
  against a persisted high-water mark.
- **Trip:** when book drawdown reaches **`PORTFOLIO_MAX_DRAWDOWN_PCT`
  (default 30%)**, on the next live tick it **pauses ALL live strategies**
  (sets them `inactive` and denies new entries; strategies with exposure or unresolved orders retain exit-only crons and allocations until confirmed flat).
- **Latched — no auto-resume.** Unlike the engine's per-strategy breaker, the
  portfolio switch stays tripped until a **human** clears it. This is
  deliberate: a 30% loss across the whole book warrants human review, not an
  automatic restart.
- **Re-baseline:** the high-water mark resets whenever the live set changes (a
  strategy enters/leaves live) so adding/removing capital is not misread as
  drawdown.

### How you observe and act on it

- **`GET /api/v1/agent/status`** includes a `portfolio_risk` block: `tripped`,
  `drawdown`, `high_water_mark`, `book_value`, `max_drawdown_limit`. Check it
  when the user asks "why did everything stop?" or at session start.
- If `tripped` is true, tell the user plainly: the portfolio drew down past the
  limit, all live strategies were paused, and it needs their explicit sign-off
  to resume. Show the numbers from `portfolio_risk`.
- **Re-activation is a human decision.** Clear the latch with
  **`POST /api/v1/agent/portfolio/risk/reset`** — only after the user
  understands the drawdown and confirms. After reset they can promote strategies
  back to live; the high-water mark starts fresh so it will not immediately
  re-trip.

## Layer 3 — Agent-side, the x402 spend budget (this repo — money going *out*)

Layers 1 and 2 protect **trading capital**. This one protects the wallet the
agent pays *with*. When the agent buys data from MangroveAI over x402
(signals, backtests, Strategy Engine runs), each call is cents — but volume
is the risk, not price. Backtests run on MangroveAI, and reading a result is
itself a paid call: `get_backtest` after `run_backtest`. Checking every 5 seconds
on a two-minute backtest is 24 paid reads for one result, so check once when
the user asks, or after the run has had time to finish. Every one of those calls
is individually reasonable.

Same argument as the kill switch, one layer over: the receiving server sees
one payment, the signing guard sees one payload, and only this agent sees the
running total. So `spend_service` owns it.

**It is a budget, not a circuit breaker, and you must talk about it that way.**
A breaker fires on an anomaly and demands review. A budget runs out through
normal use, and the remedy is a top-up. Spending $25 on data is not an
incident — it is a bill. Never describe it as a breach, a trip, or a halt.

- **What it measures:** every payment the agent has AUTHORIZED this budget
  period, in exact micro-USD, from a local ledger. Authorizations, not
  settlements — the agent controls what it signs, not what a receiver settles.
- **The gate:** budget is claimed inside the signing path, before the
  signature exists. A payment that does not fit is refused and nothing is
  signed. **A single over-budget payment does not exhaust the budget** — that
  amount comes from a remote server's 402 envelope, and treating it as
  exhaustion would let any server halt the agent's payments with one oversized
  quote. Read the ledger before assuming the budget is too small; an
  unexpectedly large quote usually means the resource is priced differently
  than you thought.
- **`unreconciled_count` should be zero.** It counts payments whose outcome
  was never recorded. Non-zero does not mean money was lost — it means the
  ledger has stopped being a reliable record of what settled, and is worth
  reporting rather than ignoring.
- **Default `X402_SPEND_CAP_USD` is $25** — roughly 10 sweeps, or ~25,000
  $0.001 signal reads.

### When the budget runs out

Chat may propose a spending change, but independent human approval is required.

1. Call **`x402_spend_status`** and show the ledger and remaining allowance.
2. Explain the work remaining and its estimated cost.
3. Use **`x402_spending_limit_request`** with a stable UUID and the user's chosen
   exact total USDC allowance string. This is a lifetime total including previous
   spending, not a fresh period or escrow deposit. Reuse the UUID after an
   uncertain outcome.
4. The human reviews the exact terms in the independent protected approval
   terminal. Chat messages and `confirm=true` cannot approve. The general agent must
   not launch privileged commands or collect approval-window contents.
5. Use **`x402_spending_limit_status`** to inspect synchronization. An approved
   request waiting for MangroveAI acknowledgment is not active. The acknowledged
   policy is mirrored into the local budget without clearing its usage or history.

`x402_spend_reset` and the HTTP reset route are retired. Never reset a reporting
budget or alter configuration to bypass custody. Without human approval, stop
paid work when the allowance is insufficient. Escrow funding remains a separate
exact deposit approval; a higher spending limit does not transfer funds.

Escrow allocates capacity within that total; it is not extra spending permission.
For a 10-USDC allowance, depositing 6 leaves 4 unallocated. After verified tool
charges of 2, 4 remains allocated to escrow and 4 remains unallocated. Never add
the deposit and the charges twice. Pending tools occupy their existing escrow
allocation; pending deposits and uncertain authorizations retain their holds.
Custody enforces this shared allocation while preserving its independent gross
deposit and signing-exposure limits. Show actual billed charges only from verified
accounting, separately from authorized exposure. A refund promise, wall-clock
expiry or missing transaction is not evidence that capacity is available again.

REST equivalents are `GET /api/v1/agent/x402/spend[/payments]` and
`GET`/`POST /api/v1/agent/x402/spend/approvals`. Paper trading, local tools and
API-key access remain outside the outbound x402 spending budget.

## Rules for you

1. A tick with no new orders is often a risk gate firing — check the denial
   reason / `portfolio_risk` before calling anything "broken."
2. Never build your own stop-loss, drawdown, cooldown, kill-switch, or
   spend-limit logic. It exists. Cite it, surface it, explain it.
3. Neither the portfolio kill switch nor the x402 budget refills itself. Do
   not "reset and continue" on the user's behalf — it is their call, made with
   the numbers in front of them. The difference is what you are asking for: a
   tripped kill switch needs their *review*, a spent budget needs their
   *permission*. One is grave, the other is routine; do not make a top-up
   sound like an incident.
4. "The agent stopped doing things" has two answers, and `/status` carries
   both: `portfolio_risk` for trading, `x402_spend` for paid data.
