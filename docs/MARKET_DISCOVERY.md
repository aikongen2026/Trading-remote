# Botens marked — 4.20.0

The **Botens marked** view is an authenticated, read-only screener backed by
the bot's own Alpaca IEX data. It complements the account chart and the separate
TradingView widget. It is not a copy of TradingView's data or technical ratings.

## Coverage and filters

The daily catalog comes from Alpaca's PAPER assets endpoint, restricted to
provider-confirmed active, tradable US equities on the supported major listed
exchanges. Common shares and ETFs share the provider's `us_equity` class; the
app does not invent a more precise classification. Explicit warrant, right,
unit, preferred, IPO and restricted-PTP cases are excluded conservatively.

The catalog stores at most 12,000 qualified rows. Any catalog cap is disclosed.
Catalog membership, symbols actually scanned, data-qualified candidates, and
symbols handed to the trading engine are separate counts. Catalog rows without
observations remain unknown. The initial catalog can load while the market is
closed; snapshot collection runs during the engine's regular stock session.

Available filters use observed price, daily price change, IEX volume, IEX dollar
volume, quoted spread, exchange and quote age. Sorting also includes the app's
analysis score. The interface requests at most 100 rows and refreshes only while
visible. Applying a filter queries SQLite; it does not make a provider request
or modify the bot's trading criteria. Clicking a row opens the account chart.

IEX is one exchange. Its volume is not consolidated US-market volume. The price
is the midpoint of a valid IEX bid/ask, with the original quote timestamp.
Unknown or stale prices do not become fresh observations. The data source does
not supply market capitalization, P/E, sector, analyst ratings or an earnings
calendar in these endpoints, so those filters are not represented as available.

## Analysis, selection and learning

Each snapshot is scored from observed liquidity, spread and price movement.
The score is a screening rank, not a probability of profit or a TradingView
rating. A research candidate must have a valid recent quote, a price from USD 5
to 1,500, spread no greater than 35 basis points, observed IEX volume of at least
1,000, dollar volume of at least USD 100,000, and a day change from -8% to +20%.
These criteria identify a manageable research pool; passing them is not entry
permission.

The original configured universe remains in place. A stable additional roster
contains at most 25 names, excludes configured core names, and admits at most
five new names per 15-minute rebalance. Existing attributable bot positions or
pending bot entries remain observable when the shortlist changes. Unrelated
manual long/short holdings and orders are not adopted. Ownership is checked
again after the engine obtains its newer broker snapshot.

Selected names enter the existing bar, signal, intelligence, calibration and
PAPER learning pipeline. The existing dynamic ranking, quote/bar freshness,
corporate-action checks, entry confirmation, maximum positions, group limits,
position sizing, loss limits and broker protections still apply. In particular,
the discovery snapshot is never used as a substitute executable quote. New
discovery names wait for the same corporate-action coverage when enabled.

The scanner also records a small set of prospective 15-minute and 60-minute
midpoint observations. An outcome is measured only from a later real quote
within five minutes of its due time. Missing follow-ups are counted as missed,
not assigned a zero return. These are gross midpoint price changes, excluding
fees and execution effects; they are not completed trades or realized P/L.
Collecting these observations does not establish that a model has improved.

## Resource limits

- One background worker; at most 100 snapshots in one provider request every
  30 seconds, with priority for the small roster and due outcome measurements.
- The shared atomic API budget leaves 20 calls of reserve for the rest of the
  app. Optional calls do not wait in the trading queue and make one transport
  attempt. Real provider rate limits retain their retry delay.
- The existing stock WebSocket subscriptions are unchanged. Broad discovery
  uses bounded batches and is not a simultaneous real-time stream of the catalog.
- The assets response is parsed incrementally with byte, item and elapsed-time
  limits. A completed staged catalog is activated atomically; failures preserve
  the previous catalog.
- SQLite overwrites each symbol's latest observation. Pending observations are
  capped at 256; completed observations use small daily aggregates retained for
  60 days. Database pages are capped at 6 MiB; combined database/journal files
  have an 8 MiB admission limit. The summary exposes actual storage use.
- Work pauses without 64 MiB of memory headroom, 24 MiB of remaining state
  budget, provider capacity, current PAPER engine status, or available optional
  work capacity. Render resource-budget restrictions also pause collection.
- Rotating names are removed from the engine's in-memory bar cache once they
  leave its analysis universe. There is no growing all-catalog candle cache.

The catalog's estimated scan-cycle time is a lower-bound scheduling estimate,
not a freshness guarantee. Provider throttling, missing IEX observations,
market closure and resource gates can extend it. The interface shows collection
timestamps and individual quote ages.

`market_discovery_enabled` controls the optional researcher. Disabling it does
not discard or take over account positions. The app remains PAPER-only. No new
subscription, account, compute plan or disk capacity is required.

## Persistence and exports

The compact research database is stored in the existing persistent state
directory. Full evidence ZIP exports include `market_discovery.sqlite` when it
exists, so it can be downloaded to the user's selected local destination. Its
absence does not break an otherwise complete legacy evidence export. This does
not establish that an automatic OneDrive connection has been configured.

## Data licensing and references

TradingView's hosted screener remains a visual reference. Its published terms
restrict ordinary market data to display use and prohibit automated trading or
algorithmic decision uses. The bot therefore obtains its own data from Alpaca
and implements independent filters; it does not scrape or ingest widget values.

- https://docs.alpaca.markets/us/reference/get-v2-assets-1
- https://docs.alpaca.markets/us/reference/stocksnapshots-1
- https://docs.alpaca.markets/us/docs/about-market-data-api
- https://docs.alpaca.markets/us/docs/market-data-faq
- https://www.tradingview.com/policies/

## Verification

Synthetic regression checks cover streamed catalog activation, malformed and
oversized responses, missing/stale/future price timestamps, filter validation,
bounded roster changes, quota/disk/memory admission, forward-only outcomes,
manual-position isolation, retained bot exposure, bounded candle-cache retention,
authentication and read-only routes. UI tests cover filters, pagination, source
labels, view isolation, cancellation and visibility-aware refresh. Live telemetry
must be evaluated separately from those offline checks.
