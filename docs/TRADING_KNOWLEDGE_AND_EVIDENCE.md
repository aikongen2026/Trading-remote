# Trading knowledge and evidence review (PAPER/SIM only)

The runtime is a deterministic strategy system with a bounded statistical
calibrator, not a language model with ChatGPT's skills or memories. The
Alpaca research skill helps maintainers translate provider facts and research
methods into tested code. No source article or downloaded packet automatically
changes live bot intelligence.

## Priorities

* Keep original risk, ownership, quote freshness, spread, execution protection,
  position limits and PAPER/SIM boundaries. No new products or subscriptions.
* Distinguish directional probability, target-before-stop probability, actual
  broker fills and hypothetical forward marks. The current barrier model is
  a neutral geometry prior plus a directional tilt; its EV ceiling can be
  negative even at maximal directional probability under crypto friction.
  Do not inflate a probability or pretend the prior is validated.
* Read the existing decision journal under strict row/time/cache limits. Study
  blocked candidates and submitted entries separately, with a fixed 35-day
  sample window, 7-day recent slice, 15/60-minute horizons, 20-second quote
  freshness, flat snapshot inventory, explicit frozen friction and nonoverlap.
  Missing labels are counted; no retrospective causal or fill claim.
* Select one of 24 crypto strategy configurations using development data only;
  evaluate its later holdout, never choose another based on that same holdout.
  A four-hour pre-split embargo prevents selection based on an early exit
  observable only after entry. Repeated rolling windows are exploratory; no
  automatic strategy promotion. Lower mean is a heuristic, not an IID claim.
* Reuse aggregated bars and pure signal calculations across identical
  configurations; avoid enqueueing bulk telemetry already blocked by storage.
  Preserve outcome-marking work, orders, broker history and existing guards.
* Add forecast horizon, probability model and source metadata to newly recorded
  plans; old missing provenance remains unknown.

## Next validation work (not claimed deployed by this change)

A prospectively frozen target/stop experiment should record actual quote and
bar feed/timeframe, entry time, target and stop geometry, end horizon, complete
path coverage, gaps and same-bar ambiguity. Include timeout/no-hit separately.
A market/session-aware stock replay must handle US session gaps, calendar,
corporate actions and as-of universe. Do not reuse 24/7 crypto contiguous-hour
assumptions for equity sessions. Compare exit reasons and actual fills separately
with fees/slippage; include a simple benchmark. Historical delayed SIP may be a
separate research source if the deployed account's entitlement is verified;
never substitute it for a fresh executable quote.

## Public references consulted

- https://alpaca.markets/support/tag/trading
- https://alpaca.markets/support/alpaca-data-timeline
- https://alpaca.markets/support/websocket-streaming
- https://alpaca.markets/support/data-provider-alpaca
- https://alpaca.markets/support/how-can-stock-dividends-potentially-impact-option-prices
- https://docs.alpaca.markets/us/docs/about-market-data-api
- https://docs.alpaca.markets/us/docs/market-data-faq
- https://docs.alpaca.markets/us/docs/paper-trading
- https://docs.alpaca.markets/us/docs/crypto-fees
- https://docs.alpaca.markets/us/docs/orders-at-alpaca
- https://www.kraken.com/no/learn/crypto-trading-strategies
- https://www.kraken.com/no/learn/day-trading-strategies
- https://norskeinvesteringer.no/strategi/trading/tradingstrategier/
- https://doi.org/10.1016/j.jfineco.2011.11.003 (time-series momentum, longer
  horizons than this bot; not proof of intraday edge)
- https://www.nber.org/papers/w20439 (momentum crashes; regime matters)
- https://ssrn.com/abstract=2739335 (backtest selection bias)

No private report contents, account identifiers, credentials or raw broker data
are included in this public repository.

## V6.7 knowledge expansion and model integration
The reviewed library now contains 50 source records and 42 rules. New sources address economic vintages, scheduled macro/energy releases, corporate actions and filings, session timing, FX market structure, independent execution risk, costs and repeated-test bias. The knowledge is versioned public research, not unrestricted external instructions, not a guarantee of profitability and not a claim of exhaustive global coverage. Existing news and broker connectors are unchanged. The actual model learns from numerical as-observed evidence; the technical-only pilot has its own fixed training cohort instead of discarding usable observations due to unrelated missing news fields. See PAPER_AI_STOCK_PILOT.md for explicit validation gates and volatile low-disk training. Research rules do not send orders or alter risk.
