# Graf og marked — 4.20.0

Open **Graf og marked** in the dashboard header, or click a symbol in the
positions table. The panel can expand to browser fullscreen. It supports stocks,
ETFs and USD crypto pairs in the existing Alpaca PAPER configuration.
The panel has three views: the account chart, **Botens marked** with the app's
own bounded Alpaca discovery data, and the external TradingView screener. See
[discovery behavior and limits](MARKET_DISCOVERY.md).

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
- A searchable watchlist with configured-universe, active-stock-selection,
  stock/crypto, open-position and recent-closed-trade filters, plus result, score,
  spread or alphabetical ordering. Filters only affect the display.

The count strip distinguishes configured stocks/ETFs, configured crypto pairs,
the current dynamic stock selection, verified open account positions, and
symbols with closed trades in the seven-day account report. It uses the engine's
explicit `market_chart_universe` metadata and existing status fields. Symbols
added only for account history are not classified as bot-universe members.
The active selection is not the number of executions. Existing positions can
increase it beyond the configured base selection size. Account executions can
also include manual trades; they are not all attributed to the bot.

Prices use USD; displayed times use Europe/Oslo. Position/order levels expire
after 15 seconds. Execution history can lag its roughly five-minute archive sync.
The archive's initial backfill is 35 days; a longer price chart does not establish
complete execution coverage over the same period.

## Data and resource limits

The authenticated, GET-only `/api/market-chart` route can request one native
Alpaca page for one symbol and timeframe. It returns no more than 600 bars and 120
execution markers. The process retains at most six chart snapshots with a
30-second TTL. Collection is singleflight; different cache misses cannot create
parallel chart collectors. External fetch attempts are spaced by five seconds.

Intraday charts reuse both the bot's existing REST bar cache and its existing
minute stream. Known minute observations can supply 1m, 5m, 15m and 1h views;
longer windows require every constituent minute and an elapsed closing time.
Unknown/mixed feed or timeframe histories are not relabelled. A short minute
history cannot produce a complete daily candle, so daily charts use native or
previously cached daily data. Sparse minute observations remain available as an
explicit one-minute view when complete longer windows cannot be established.

The bot publishes chart references to its existing bounded lists; it does not
create a second collector for the whole universe. Only the requested symbol is
copied, capped at 600 bars. A longer existing native chart retains its depth and
can be extended only from the same known feed. Short history and gaps are labelled;
indicators need sufficient real observations to finish warming up.

The chart checks memory headroom and leaves ten calls of reserve in the shared
API budget. Optional network admission is atomic and nonblocking. A chart client
makes one transport attempt; ordinary trading clients retain their existing retry
behavior. Render declines optional network collection when the live budget is
unavailable. Local history can still render when optional network capacity is
busy. Genuine provider 429 responses preserve their cooldown. The browser honors
retry hints, keeps an already loaded same-symbol chart clearly historical during
a transient failure, and clears unverified position/order lines. SQLite archive
access remains read-only, bounded and deadline-limited.

Charts and indicator calculation run in the browser. The local 199 KB chart
bundle loads only on first open. Refresh happens once a minute while the chart
workspace is visible. Switching symbol, hiding the tab or closing the panel
aborts outstanding browser requests. Closing releases charts and observers.
The chart introduces no new market stream or order method. The separately
described discovery feature broadens the analysis universe within the existing
entry and risk controls; it requires no paid service.

The internal optional-request gate and Alpaca's actual provider limits are
different. A message from the former does not establish an exhausted paid plan
or a need to upgrade. No provider limit is removed by this release.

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
Its result count is independent of the bot's configured universe; screener rows
do not add symbols to the trading engine.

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

Regression checks include an unsubscribed stock's five-minute chart at a full
shared API budget with zero new network requests, explicit sparse-history
fallback, source/timeframe rejection, concurrent quota reservation, unchanged
ordinary trading transport behavior, universe counts, account-history filters,
and preserving valid charts during a transient delay. Automated checks do not
substitute for visual testing in an authenticated browser with account data.
