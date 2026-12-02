# Graf og marked — 4.19.4

Open **Graf og marked** in the dashboard header, or click a symbol in the
positions table. The panel can expand to browser fullscreen. It supports stocks,
ETFs and USD crypto pairs in the existing Alpaca PAPER configuration.

## What the chart shows

- Real OHLC candles and volume at 1m, 5m, 15m, 1h and 1d intervals.
- SMA 20/50, Bollinger 20 with two population standard deviations, Wilder RSI 14,
  and EMA-based MACD 12/26/9. Indicators require sufficient real observations;
  missing bars are not synthesized. Unexpected intraday gaps reset warm-up.
- Actual execution markers from broker FILL activities, including partial fills.
  Signals and order requests do not become execution markers. Corrections and
  busts suppress affected records pending reliable reconciliation.
- Realized seven-day gross FIFO P/L and open P/L using the existing verified
  symbol P/L model. Missing, incomplete and stale results remain labelled.
- Entry, working stop and closing limit levels only when the relevant broker
  snapshot is fresh. Pending, held and unverified orders do not become active
  protection lines. The existing order snapshot is capped, so an absent line is
  not evidence that the account lacks a protective order.
- A searchable watchlist with stock/crypto/position filters and result, score,
  spread or alphabetical ordering. Filters only affect the display.

Prices use USD; displayed times use Europe/Oslo. Position/order levels expire
after 15 seconds. Execution history can lag its roughly five-minute archive sync.
The archive's initial backfill is 35 days; a longer price chart does not establish
complete execution coverage over the same period.

## Data and resource limits

The authenticated, GET-only `/api/market-chart` route requests one native Alpaca
page for one symbol and timeframe. It returns no more than 600 bars and 120
execution markers. The process retains at most six chart snapshots with a
30-second TTL. Collection is singleflight; different cache misses cannot create
parallel chart collectors. External fetch attempts are spaced by five seconds.

The chart reuses the existing bounded minute-stream history when suitable, checks
memory headroom, and leaves ten calls of reserve in the live shared API budget.
Render declines optional network collection when the live budget is unavailable.
The existing transport's own retries and budget waiting still apply: this is not
a hard total request-deadline guarantee. SQLite archive access is read-only,
bounded and deadline-limited; unknown historical candle provenance is not used
as a substitute timeframe.

Charts and indicator calculation run in the browser. The local 199 KB chart
bundle loads only on first open. Refresh happens once a minute while the chart
workspace is visible. Switching symbol, hiding the tab or closing the panel
aborts outstanding browser requests. Closing releases charts and observers.
No new market stream, order method, trading rule, risk setting or paid service
is introduced by this feature.

## TradingView integration and licensing

The account chart uses **Lightweight Charts 5.3.0**, Apache-2.0, with the original
license, notice and visible attribution. Alpaca supplies its data; TradingView
does not supply market data to this chart.

The separate **TradingView screener** tab lazily loads the provider's hosted
widget on its own cross-origin sandboxed iframe. The embed URL and settings
format follow the official `embed-widget-screener.js` output. Branding and a link
to the full screener remain visible. No account holdings, P/L or credentials are
passed in its configuration. Leaving the tab removes the iframe. Its data is not
scraped, stored, or connected to automated trading decisions. The hosted widget
has its own data coverage and may display delayed quotes.

References:

- https://tradingview.github.io/lightweight-charts/docs
- https://www.tradingview.com/widget-docs/widgets/screeners/screener/
- https://www.tradingview.com/charting-library-docs/latest/product-comparison/
- https://docs.alpaca.markets/us/docs/paper-trading
- https://docs.alpaca.markets/us/docs/market-data-faq

## Verification

Synthetic fixtures cover authentication, PAPER-only access, sorting and bounds,
cache/concurrency limits, memory/API admission, stale snapshots, actual fills,
corrections, gap-safe placement, indicator warm-up/no lookahead, request races,
visibility, disposal, focus, and iframe isolation. The JavaScript suite also runs
the actual vendored library's exported API and marker-plugin lifecycle.

The release passed 337 tests under `tests/`, 61 retained unittest checks, the
current safety/audit scripts, and six JavaScript suites. Those checks do not
substitute for visual testing in an authenticated browser with account data.
