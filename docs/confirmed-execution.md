# Confirmed strategy execution

`strategy_service.tick` evaluates externally executed LIVE strategies by object,
with `persist=False`, regardless of their paper evaluation lane. The local
journal supplies actual cash, remaining physical positions, immutable opening
capital and one net close event per fully closed engine position. Default
engine-owned paper evaluation continues to use `persist=True`.

Explicit stateless PAPER evaluation also uses caller-owned evaluation. Its
separate paper journal records the paper executor's simulated fill price and
amounts atomically with the position, prospective bracket template, order dedup
key and book revision. The next tick supplies that actual simulated book and
one net close per fully closed paper position. An engine exit estimate cannot
advance paper risk until the simulated fill is recorded and delivered.
Historical paper fills without complete journal evidence hold entries
while recorded protective templates remain available.

## Paper execution costs

Paper evaluations by object send `trading_mode: "paper"` and
`execution_venue: "onchain"`, the venue this agent's LIVE strategies trade on;
LIVE evaluations send neither. Each paper order MangroveAI returns carries the
engine's per-fill `execution_cost_quote` (`fee_bps`, `slippage_bps`,
`floor_topup_bps`, `fee_model`, `slippage_model`,
`basis: "reference_notional"`). Both paper lanes price a fill with it: the mark
price moves against the order by `slippage_bps`, which already includes the
per-fill floor (`floor_topup_bps` is recorded, not added), and a USDC fee of
`fee_bps` of the fill notional is added to a buy's spend or taken from a sell's
proceeds. On-chain quotes carry `fee_bps` 0 because DEX fees sit in the swap
price. Engine-owned paper evaluates by id and sends no request fields. Paper cash
and close PnL are net of both fills' fees, and paper closes report their entry
and exit notionals for the engine's volume fee tier.

An order without a usable quote fills at the bare mark price with no fee. The
trade's `fees.paper_costs.source` records `execution_cost_quote` or
`fallback_mark_no_quote` (with the engine's `execution_cost_quote_reason`), and
the fallback logs `order.paper.cost_quote_missing`. A missing quote is never
booked as zero costs. LIVE fills never read the quote.

Paper opening capital is immutable after adoption. Paper risk, receipts and
cash remain separate from LIVE history. A closed LIVE position does not poison
the paper journal; open LIVE exposure cannot become a paper position. Stateless
paper currently supports v1/v2 long positions and explicitly refuses v3 core
allocations. A paper book must settle flat before LIVE promotion. Human paper
halts retain protective exit monitors until flat, without releasing LIVE
allocations. Status changes and ticks share the same per-strategy lock, so a
paper fill cannot race a promotion or monitor retirement.
An internal portfolio pause may finalize under its own tick's existing lock;
an external status transition cannot use that internal path or admit a nested
tick. If another strategy is busy when the portfolio latches, later checks
retry its status finalization without clearing or retriggering the latch.

`proposed_positions` are prospective bracket templates. An entry creates no
local position until actual fills exist. Engine account balances and modeled
closes never replace local settlement facts. Only returned risk and evaluation
clock fields are committed, with execution/book revision checks and a per-strategy
tick lock. Close delivery uses booked timestamps and receipt identities; unseen
cursor ties or late history trigger a complete replay for engine deduplication.

The Robinhood journal applies cumulative fill deltas once. Partial exits retain
the remainder and a final close aggregates every actual exit's net PnL, including
entry and exit fees. Configured capital cannot be changed after execution history.
Pending orders fence their position; unidentified legacy orders fence the whole
strategy. Only one entry may be pending per strategy. Distinct position exits
submit serially, and exits defer entries until the next confirmed evaluation.
An exit targeting a pending entry cancels that entry, reconciles and waits for the
next tick's fresh quantity.

The DEX journal reserves intent identities before execution. Configured receipt
RPC, chain identity, finalized reads, token metadata, quote allocation, wallet
backup and zero native transaction value are checked before signing. Locally
computed signed transaction hashes are persisted before each broadcast; a lost
response retains a recoverable hash and is never automatically rebroadcast.
Known failures before any broadcast are terminal. Approval receipts and reverted
swaps retain their own actual native fee evidence.

DEX holdings come only from canonical finalized receipts proving net ERC-20
wallet transfers for the signed transaction, wallet, chain and router. Quotes,
status labels, pending transactions and unsigned templates cannot create
positions or realized PnL. Native or internal asset flows require a trace adapter
and are refused by this ERC-20 path.

Native fees remain in their native asset. No native-to-quote valuation adapter
exists here: any nonzero or incomplete native fee, including approval fees,
makes financial history incomplete. The physical book and protective exits
remain available, but new entries and close-history acknowledgements are held.
There is no guessed USD fee. New explicit allocations establish an opening quote
capital event; historical LIVE books without that evidence remain on entry hold.
Paper audit trades do not establish or contaminate the live financial book.

The portfolio latch remains human-reset only. Pausing or archiving a strategy
with confirmed exposure or unresolved orders retains its allocation and exit
monitor. Protective exits continue while new entries are refused. The allocation
and monitor retire only after confirmed flatness; paper execution requires the
live exit monitor to finish first.


### Entry times in delivered closes

Broker, DEX, and stateless paper close delivery includes `entry_timestamp` from
its persisted position's first confirmed entry. Partial fills preserve that
original position entry time; delivery does not substitute exit or booking
time. MangroveAI uses it to exclude old exposure from new loss runs after a
pause, including delayed closes and evaluator restarts. The engine remains the
owner of that decision. If returned risk state reports
`close_entry_provenance_incomplete`, the next delivery sends the complete
confirmed history so the engine can repair current loss facts. The agent stores
a digest of each complete history the engine accepts and, while the diagnostic
stays set, resends the history only when it differs from that digest: an
unchanged unknown entry time is not replayed every tick, while a new close or a
newly recorded entry time is. Ingestion failures and incomplete deliveries
always resend it. Existing halts are not cleared by this replay. This optional field is backward compatible with
older engines; the corrected accounting requires MangroveAI
https://github.com/MangroveTechnologies/MangroveAI/pull/1682.
