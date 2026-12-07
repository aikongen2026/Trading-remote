# Bounded flat-candidate quote REST reuse

The existing stream-first route is unchanged: every decision cycle still
checks the stream before requesting a REST fallback. Flat candidates with
verified broker state may reuse a valid REST quote for at most three seconds,
with the original event timestamp and existing freshness validation. An empty,
invalid or stale successful response may suppress redundant flat-candidate
REST attempts for the same three seconds, but returns no cached quote and
cannot authorize a trade. A quote aging out is fetched again rather than
reused. Errors do not seed this cache. Held positions, open orders (including
legs), local trade plans, entry latches and exit intents bypass reuse. Unknown
or capped broker exposure disables reuse. No new calls, no extra workers and
no change to quote age, trade risk, orders, positions or API reserves.

Separate scope per stock feed and session and crypto US feed. Discard cache
on scope/age change and outside the current universe; disable reuse beyond 512
symbols per cache. Keep no more than one small quote or absence per symbol.
Log REST_QUOTE_REUSE aggregate counts per process lifetime: logical fallback
calls, requested symbols, reused fresh symbols, cooled missing symbols.
These are not physical transport retries or a guaranteed production saving.

Distinguish API_BUDGET_RESERVED from SCAN_BYTE_BUDGET in the read-only
crypto research route; leave the 20-call reserve and byte ceiling unchanged.
Do not lower quote or liquidity eligibility gates to force scans or trades.

Verify 60 synthetic one-second flat-candidate polls (20 fallback calls vs 60),
exposure bypass, original timestamps, aging, feed/session changes, absence,
exceptions, bounded cache, no network when budget is denied. Verify actual
discovery/crypto scans and loop latency after deploy; the synthetic benchmark
does not demonstrate higher profitability or authorize V7 activation.
