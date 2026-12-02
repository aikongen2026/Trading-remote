# Alpaca data and execution review

Reviewed on 2026-12-02 against Alpaca's US **Trading API** documentation and this
repository. This is an implementation guide, not an account-entitlement audit or
evidence of profitable live trading. Recheck mutable provider details before
changing feeds, sessions or subscriptions.

## What the free plan can support

| Data or capability | Documented scope | Use in this application |
| --- | --- | --- |
| US stocks and ETFs | Basic lists live IEX, 30 equity stream symbols and 200 historical calls/minute. | A broad catalog can coexist with a smaller live working set. These are different limits. |
| Multi-symbol snapshots | Quote, trade and recent bars in a single batch response. | Discovery already batches reads; its batch size is an application resource limit. |
| Historical SIP | Queries ending at least 15 minutes in the past can use SIP without a subscription; latest SIP requires entitlement. | Potential separate source for historical research and liquidity baselines. Keep its age/feed explicit. |
| News | REST and WebSocket interfaces; real-time access depends on entitlement. | Share collection across local consumers and reconcile gaps with bounded requests. |
| Corporate actions | New `/v1/corporate-actions` interface, including early incomplete records with `data_quality=all`. | Already used by the guard; an empty response cannot prove absence of events. |
| Movers/most active | Compact SIP-derived rankings are documented, but the references do not establish Basic entitlement for every account. | Optional candidate source only after a bounded access check. Not required for current discovery. |
| Overnight | Free `overnight` data is partly indicative/delayed; delayed BOATS history is also documented. | Existing overnight observations remain shadow-only. Do not change execution sessions based on data availability. |
| Options | Free indicative data uses modified quotes and delayed trades. | Not an executable-price reference or a reason to add options trading. |
| Fundamentals/filings/economic events | Product page marks these as coming soon at review time. | Do not fabricate P/E, market cap, sector or an earnings calendar from snapshots. |

Sources: [plans](https://docs.alpaca.markets/us/docs/about-market-data-api),
[feed FAQ](https://docs.alpaca.markets/us/docs/market-data-faq),
[snapshots](https://docs.alpaca.markets/us/reference/stocksnapshots-1),
[news](https://docs.alpaca.markets/us/reference/news-3),
[corporate actions](https://docs.alpaca.markets/us/reference/corporateactions-1),
[most active](https://docs.alpaca.markets/us/reference/mostactives-1),
[movers](https://docs.alpaca.markets/us/reference/movers-1),
[overnight](https://docs.alpaca.markets/us/docs/245-trading-for-trading-api),
[options](https://docs.alpaca.markets/us/reference/optionchain),
[product availability](https://alpaca.markets/data).

The older [timeline support article](https://alpaca.markets/support/alpaca-data-timeline)
is dated December 2022. Its five-year wording is not a current rolling retention
promise. The current plan table describes stock history since 2016; coverage must
still be checked for the specific instrument and date range.

The [provider explanation](https://alpaca.markets/support/data-provider-alpaca)
describes Basic's IEX subset being delivered through SIP infrastructure. That
does not make it full consolidated market coverage. The
[WebSocket support page](https://alpaca.markets/support/websocket-streaming) is
an older pointer; distinguish account-event streaming from market-data streaming.
The [trading support index](https://alpaca.markets/support/tag/trading) is useful
for discovery, while the current endpoint contract controls implementation.

## Broad coverage without unbounded resource growth

`market_discovery.py` stores its catalog and observations in bounded SQLite
storage, scans limited IEX snapshot batches and sends a stable, limited candidate
roster into the existing PAPER pipeline. It does not subscribe the full catalog
to live bars. Filters run against local observations without an Alpaca request
for each filter change.

Report these counts separately: catalog, recently scanned, eligible, selected,
stream-subscribed and held. A catalog count is not a real-time analysis count.
Coverage time depends on available rotating slots per batch, priority observations,
market sessions and shared API/resource headroom. Preserve timestamp and coverage
labels instead of claiming every row is current.

IEX volume and spread are source-specific measurements. Do not relabel them as
total-market volume or NBBO. A future consolidated historical baseline should
use its own feed namespace and should not overwrite current IEX observations.

## Collection and memory

The 4.20 release already bounds historical page accumulation, shares verified
chart/engine data, pauses hidden-dashboard reads, compresses suitable private
responses and prepares offsite snapshots through file streams.

This review also identified duplicate news clients and an unbounded symbol
modifier index. The follow-up news change shares the existing IntelligenceEngine
stream with Edge's local consumer, bounds retained news metadata and preserves
publication/update/receipt time. Tests must cover replay, revisions, delayed
recovery, quiet streams, consumer failure and shutdown. The scorer's risk controls
must not be relaxed to compensate for missing news.

Alpaca documents connection limits that commonly allow one connection per
endpoint. Duplicate clients can therefore cause errors as well as waste work.
See [WebSocket stream](https://docs.alpaca.markets/us/docs/streaming-market-data).

OneDrive is useful for closed archives and verified backups. It does not add
process RAM. Keep active transactional SQLite files on local service storage;
stream consistent snapshots, compression, hashing and transfer. Verify the remote
receipt before pruning local archives. A browser-selected desktop folder and
server-side Microsoft authentication are separate configurations.

Sources: [SQLite online backup](https://www.sqlite.org/backup.html),
[SQLite and network filesystems](https://www.sqlite.org/useovernet.html),
[rclone OneDrive](https://rclone.org/onedrive/).

## Further improvements requiring their own correctness work

These are evaluated opportunities, not features claimed active by this review:

1. **Reprioritize existing equity stream slots.** Favor bot-owned exposure,
   pending orders and stable selected candidates within the same allowance.
   Confirm unsubscribe/subscribe acknowledgements and avoid transient overbooking.
2. **Apply late bar revisions end to end.** `updatedBars` requires replacing the
   matching timestamp, preserving the newest bar and propagating corrections
   through engine and chart caches. Merely adding a subscription would leave
   older corrected bars ignored by downstream merges.
3. **Make account-history synchronization incremental.** Persist bounded pages,
   retain overlap and periodically reconcile. `/v2/orders` time filters concern
   submission time, so a simple new watermark misses fills of old GTC orders.
   Preserve open-order tracking, corrections/busts, FIFO opening lots and manual
   activity. Commit a checkpoint only after a complete, durable import.
4. **Make quota accounting more precise.** Separate provider quota domains when
   supported by the current contract and response headers. Count actual retries,
   retain a global resource cap and prioritize protection/reconciliation. Do not
   simply raise polling rates because a second quota exists.
5. **Add limited historical SIP research.** Request selected instruments and
   periods under existing budgets. Keep delay, adjustment and source explicit;
   do not use delayed history as a fresh entry quote.

Sources: [stock stream revisions](https://docs.alpaca.markets/us/docs/real-time-stock-pricing-data),
[historical bar pagination/adjustments](https://docs.alpaca.markets/us/reference/stockbars),
[orders](https://docs.alpaca.markets/us/reference/getallorders-1),
[activities](https://docs.alpaca.markets/us/reference/getaccountactivities-2).

## What strategy results mean

PAPER fills are simulated against NBBO, whereas a Basic chart may show IEX.
Keep the broker's recorded execution price even when it differs from a candle.
PAPER omits important execution effects and dividends and need not restrict a
fill to the quoted liquidity. It is useful for testing software behavior but is
not proof that a small apparent edge survives real execution.
Source: [Paper trading](https://docs.alpaca.markets/us/docs/paper-trading).

Keep four result classes separate:

| Result | Interpretation |
| --- | --- |
| Screening score | A heuristic ranking under stated filters, not a probability. |
| Prospective midpoint outcome | Observed later price movement, not a fill. |
| PAPER realized P/L | Simulated fills with verified cost basis; incomplete basis stays unknown. |
| Cost-adjusted scenario | Explicit assumptions applied to a defined result; avoid double counting actual fees. |

Record compact as-observed inputs before outcomes: strategy/filter version,
universe, quote/feed/time, spread, data age, decision reason and subsequent order
events. Include unfilled/rejected signals and unavailable outcomes. Evaluate fixed
variants on later periods against the unchanged baseline before changing selection.
Report sample size and coverage, not just the winners. Reading documentation
improves implementation knowledge; it does not train a predictive model.

Crypto needs separate cost and data treatment. The published first fee tier at
review is 0.15% maker / 0.25% taker per side; a marketable limit can be a taker.
Use the actual account tier and fee events when available. Crypto bars may include
quote midpoints with zero volume, which does not establish traded liquidity.
Sources: [crypto fees](https://docs.alpaca.markets/us/docs/crypto-fees),
[crypto stream](https://docs.alpaca.markets/us/docs/real-time-crypto-pricing-data).

The [dividend/options explanation](https://alpaca.markets/support/how-can-stock-dividends-potentially-impact-option-prices)
is relevant to classifying ex-dividend moves. Expected payouts and price
adjustments are not a free trading advantage. Annotate corporate actions and keep
raw execution prices separate from adjusted research series. Options are outside
this application's activated strategy scope.

## Validation and release evidence

Use focused offline fixtures for duplicates, corrections, out-of-order input,
pagination interruption, quota exhaustion and bounded growth. Never place an
order solely to verify a display. Verify the deployed source revision and normal
health after publication. Record private operational measurements privately;
an idle startup memory sample cannot establish the peak of a long report job.
