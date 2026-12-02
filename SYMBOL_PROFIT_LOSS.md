# Per-symbol profit/loss

The Symbols / Positions table contains one **Gevinst/tap · USD** column after
Handling. It separates two amounts; they are not summed:

- **Realisert 7 d:** gross realized profit or loss for executions closed in the
  seven-day window ending at the displayed history timestamp. Both winning and
  losing sales are included. FIFO uses the oldest available inventory first.
- **Åpen:** the broker's reported unrealized dollar profit or loss for the
  current open position. The broker's percentage is a ratio, converted to percent
  only for display. Neither table prices nor strategy signals produce this value.

This is Alpaca account evidence, including manual trades. It is not restricted
to bot-generated client order IDs. Amounts are before unallocated fees, so they
are not claimed as net profit or tax accounting. Alpaca's own average-entry
calculation can differ from strict FIFO; open and realized results therefore
remain separate. Unconfigured, stale or missing data never becomes a zero.

## Finding the actual results

The table opens on **Resultater**, containing symbols with a completed close,
an open holding, or an incomplete realized result requiring attention. Sold
positions remain in this view when current quantity is zero. The most recent
closes are listed first, followed by current holdings. **Alle**, **Aksjer** and
**Krypto** still expose the full watchlist; result-bearing rows stay ahead of
symbols without trades. **Åpne posisjoner** limits the view to current holdings.
The text filter works within the selected view and explains an empty result.

Labels and values occupy a bounded grid within the result column, so wide tables
cannot push amounts into the visual area of the error column. Positive and
negative amounts carry a sign, a green/red color, and a Gevinst/Tap caption.
The count identifies closing executions, not round trips: a single order can
have multiple fills. The open result also shows the broker's return percentage.
The history status identifies how many symbols have calculable sales results,
open results and incomplete basis. These counts do not claim a portfolio total.

## Evidence and update schedule

The existing broker-history background worker retrieves a bounded 35-day
activity history every five minutes. Two read-only position requests bracket
that fetch. A quantity change, an execution at the snapshot boundary, or an
observed execution during collection postpones the report. This avoids assigning
a post-cutoff position quantity to an earlier execution history.

Opening quantity is inferred from the reconciled position quantity minus net
executions in the full history. Older opening inventory receives an unknown
cost basis. A sale consuming that inventory is marked incomplete, rather than
being priced using a later purchase. Partial fills, fractional quantities,
duplicates, conflicting identities and ambiguous ordering are checked.

Short-sale basis, option multipliers, unsupported currencies and quantity/basis
adjustments are not guessed. Splits, transfers and coin-denominated crypto fees
can make a symbol's realized result incomplete. Cash deposits and dividends are
not counted as trading gains. The display does not expose a known matched subset
as though it were the complete result.

The calculated report stays in memory. Normal dashboard refreshes add no broker
requests and perform no historical database scan. Open P/L uses the trading
loop's existing broker position snapshot, checked for freshness and pending
reconciliation. The browser also ages frozen snapshots and withholds stale values.

## Isolation from execution

Results and extra history/holding rows are attached to a copied dashboard
payload only after trading decisions and diagnostics have completed. A recently
sold symbol remains visible even with zero current quantity or when it is absent
from the configured strategy universe. Extra historical rows are bounded to 200;
any omission is reported in the metadata. No historical symbol is inserted into
the execution universe. Reporting errors cannot interrupt the existing exits.

No trading rules, order endpoints, PAPER/SIM restrictions, risk limits or SEC
contact settings are changed.

## Verification

`tests/test_symbol_pnl.py` exercises accounting and coherent broker snapshots.
`tests/test_symbol_pnl_view.py` checks broker-only open P/L, historical rows,
unknown/stale states, symbol aliases, USD valuation and presentation isolation.
`node symbol_pnl_test.js` checks the formatter, actual 14-cell table renderer,
result-first sorting and live filter functions, including sold losing positions
with zero current quantity, open holdings, unknown basis and unsafe input. The existing Linux
and execution-safety workflows remain required before deployment.
