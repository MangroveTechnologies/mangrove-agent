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
LIVE evaluations send neither. Before every simulated fill, including protective
and manual exits, the agent requests `execution.paper_cost_quote` with the current
mark, size, execution venue and complete pre-fill rolling volume. Evaluation-time
quotes are informative; they cannot substitute for this fresh request.

The fresh `execution_cost_quote` carries fee and slippage rates, model identities
and `basis: "reference_notional"`. Slippage moves price against the order and
already includes the per-fill floor; `floor_topup_bps` is informational. The fee
applies to the resulting fill notional. The engine prices each fill with the
execution venue's fee schedule and modeled slippage unless the strategy uses
net reward policy and states its own `taker_fee_rate` or `execution_costs`; a
gross strategy's stated fee and stored `slippage_pct` do not price the fill. The
on-chain venue model charges zero separate venue fee because DEX fees sit in the
swap price. The agent applies the returned rates as given. Booked entry spend is returned as
`entry_cash_flow`; complete rolling volume is independent of the risk-close
acknowledgment cursor. Cash and PnL use actual booked amounts exactly once.

If fresh pricing is unavailable or invalid, a new entry is refused before any
fill, position or reservation is booked. An exit still executes with explicitly
flagged `fallback_exit_no_fresh_quote`: 25 bps adverse slippage plus the last
known engine-quoted fee, if available. Its fee source, timestamp, age and failure
reason are recorded; absent fee evidence is explicitly `fee_known: false` and
`fee_source: "unknown"`. Old slippage is never reused. This is degraded exit
pricing, not a current venue quote. A normal engine quote with unavailable
liquidity already includes its own 25 bps slippage fallback plus venue fees.

Every new simulated fill enforces at least 5 bps combined realized fee and
slippage cost on the reference notional, including explicitly configured zero
fees. Fee rates are preserved and slippage covers any floor shortfall, with
fee-on-fill arithmetic accounted for separately for buys and sells. Historical
fills and stored settings are unchanged. LIVE receipts are unchanged.

This path requires MangroveAI SDK 2.9.0 or later, which contains
`execution.paper_cost_quote` and is the locked release, and MangroveAI API
7.14.0 or later, which serves `POST /api/v1/execution/paper-cost-quote`. The
venue pricing rule above is served from API 7.14.1. With an older installed SDK
the quote request fails, so entries are refused and exits use the flagged
fallback. `server/tests/integration/test_installed_sdk_paper_cost_quote.py` sends
the installed SDK's real request to a loopback server and books its response.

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
## Paper network gas

Paper gas stays off unless the saved execution config explicitly sets
`network_fees_enabled=true`. Gas-enabled entries need an explicit route:
`PATCH /strategies/{id}/paper-execution-context` accepts `chain_id`,
`base_token_address`, and `quote_token_address` while the strategy is inactive
and has no execution history. The quote address must resolve to USDC on that
chain; the base address's metadata must match the strategy asset or an explicit
token form in `server/src/services/onchain_assets.py` (see below). Only the stateless lane
with an explicitly recorded USD evaluation market is supported; another tape
quote currency is refused. This configures simulation and grants no live or
wallet authority. New explicit contexts set
`settlement_currency="USD"`: cash, marks, engine inputs, stops, entry receipts and
P&L all use the engine's USD unit. Existing books without a context retain their
historical USDC labels and USD/USDC parity assumption; they are never silently
converted. A context cannot be added to a book with execution history.

Each fill obtains the provider's approximate gas units, current medium
`maxFeePerGas`, the configured USDC spot price in native wei, and that exact token
address's fresh USD price on the same chain. The ratio produces route USDC gas,
then converts it to book USD; a matching ticker alone cannot authorize FX identity.
Likewise, the route buy quote converts the desired USD notional into USDC. Core
marks, targets and account values remain USD. New-book asset marks explicitly
request an aggregate USD provider and reject a different or missing quote currency
and any reported stale price. Address-bound gas conversion explicitly requests
USD from Markets and refuses a missing currency acknowledgement. This uses read-only
Markets calls and requires its quote response to expose `estimated_gas`.
[1inch gas-price units](https://business.1inch.com/portal/documentation/apis/gas-price/quick-start/)
and [spot-price units](https://business.1inch.com/portal/documentation/apis/spot-price/methods/v1.1/chainId/addresses/method/get)
define this conversion. The max fee is a conservative simulation estimate, not
a mined transaction's actual gas price.

The estimate travels separately from engine venue fees/slippage and is booked
once in entry spend or exit proceeds. Recorded entry cash flow includes gas;
rolling venue-tier notional excludes it. Default-off makes no gas-provider call.
Missing context, provider estimates, conversion prices or stale/future estimates
refuse an entry before reservation. Protective exits remain available with
`network_fee.known=false` when gas cannot be valued; that receipt never claims
zero-cost network execution. Unknown gas amounts are not reconstructed later.
The timestamp is rechecked after acquiring the booking lock. TP, SIGNAL and
TIME_WIN closes require current known costs and nonnegative proceeds after all
entry/exit fees and gas. A held profit-taking order leaves its position open;
protective and manual exits remain available.

### Paper route token forms

The strategy's asset name can differ from its explicitly configured on-chain
token symbol. Paper gas estimation accepts exact names (case-insensitive,
surrounding whitespace ignored), plus these unit-preserving forms:

| Strategy asset | Additional token symbols |
| --- | --- |
| BTC | WBTC, WBTC.e, cbBTC, BTC.b, BTCB, tBTC |
| ETH | WETH, WETH.e |
| BNB | WBNB |
| AVAX | WAVAX |
| POL | WPOL |
| MATIC | WMATIC |
| XDAI | WXDAI |
| DOGE, XRP, ADA, LTC | cbDOGE, cbXRP, cbADA, cbLTC, respectively |
| MEGA, HYPE, ZEC | cbMEGA, cbHYPE, cbZEC, respectively |
| 1INCH, AAVE, BAT, BUSD, BWARE, COMP, CRV, DAI, GRT, INFRA, LINK, MKR, SHIB, SNX, SUSHI, SWAP, UMA, UNI, USDT, WBTC, WETH, YFI, ZRX, ALPHA, WOO | Their explicitly listed Avalanche `.e` forms |

Sources for reviewing additions: [WBTC](https://docs.wbtc.network/overview/faq),
[Coinbase wrapped assets](https://help.coinbase.com/en/coinbase/trading-and-funding/sending-or-receiving-cryptocurrency/coinbase-wrapped-btc),
[tBTC](https://tbtc.network/),
[BTCB](https://www.bnbchain.org/en/blog/what-is-bitcoin-defi),
[Avalanche bridged assets](https://support.avax.network/en/articles/6087446-what-are-some-of-the-bridged-tokens-on-the-avalanche-network),
[BTC.b](https://support.avax.network/en/articles/6651550-how-do-i-fund-my-wallet-with-bitcoin-assets),
[WAVAX](https://support.avax.network/en/articles/5071617-what-is-wavax-or-wrapped-avax),
[WBNB](https://www.bnbchain.org/en/blog/what-is-wbnb),
[native ETH/xDAI wrappers](https://docs.cow.fi/cow-protocol/tutorials/cow-swap/native),
and [Polygon's symbol migration](https://polygon.technology/blog/polygon-pos-the-ahmedabad-upgrade-is-live-on-mainnet).

This is a metadata compatibility table, not an address registry or an assertion
that every form exists on every chain. The provider must still return the
configured address and a compatible chain, and a route quote must succeed.
Both `chain_id` and the provider's `chainId` are checked when present; conflicting
or malformed chain identities are refused for both base and settlement tokens.
Symbols alone cannot establish contract authenticity or backing. Explicit route
selection remains the user's responsibility; this does not select tokens, grant
wallet authority, change live token resolution or model wrapper depegs.

Matching is directional: a BTC strategy may use WBTC, but a WBTC strategy does
not automatically use cbBTC. Unlisted assets require their own exact symbol.
There is no generic prefix/suffix removal or automatic ticker migration:
MATIC/WMATIC and POL/WPOL stay separate to avoid silently changing the strategy's
market-data asset. Staking/yield tokens (stETH, wstETH, cbETH, rETH), leveraged
tokens and arbitrary lookalikes are not aliases of their underlying asset.
USDC settlement stays exact: USDC.e, USDbC and other stablecoins are not added
as USDC aliases. New forms require an explicit table entry, source and positive
and negative route tests; unknown forms refuse entries with a labelled reason.
