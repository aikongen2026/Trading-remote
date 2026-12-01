# Global Market Intelligence V5.1 — release 4.19.1

## Reliability correction, 1 December 2026

The original production analysis ran every ten minutes, but GDELT timed out,
SEC lacked its required operator contact, and the Treasury RSS URL failed.
Zero counters also mixed up a working fetch with zero newly accepted articles.
The dashboard could prioritize routine company stories over relevant world
events and did not identify the period behind market-return percentages.

V5.1 adds public Guardian world/business and DW metadata feeds alongside the
existing sources. Fetch, publication freshness, new-item counts, cache hits,
configuration errors and transient failures are now separate diagnostics.
RSS batches select the newest dated articles, and each batch recomputes scores
once. GDELT uses a ten-minute schedule with an overlapping thirty-minute query;
its failure backoff remains independent of the other sources. WebSocket news
status requires an acknowledged authentication and subscription.

World relevance is applied before the event limits. Unrelated headlines sharing
an article URL are quarantined. Identical syndicated headlines, publisher
subdomains and known wire attribution do not manufacture independent support.
Fuzzy corroboration also requires the same explicit, unambiguous actor; an
unknown country or central bank cannot confirm a different actor's decision.
Positive news-score contributions require corroborated, sufficiently fresh
evidence, including ordinary composite scores; the event strategy is no longer
the only guarded path. Unconfirmed negative information may still contribute
bounded caution. Source identity must match the validated representative item,
so a conflicting copy cannot borrow another article's corroboration.

The full-width dashboard separates source health, event evidence and observed
fund returns, with the actual start/end period from completed bars. Missing
evidence is labelled explicitly; a broad industrial fund does not confirm a
narrow airline or defense-sector move. Treasury date-only metadata, when its
listing is successfully retrieved and parsed, is context only and never an
exact-time or positive scoring input.

Provider availability is not guaranteed. SEC still requires an authorized real
operator/contact in `SEC_USER_AGENT`; this value is never hardcoded in the
repository. External configuration and publication must be verified separately
from passing tests. The analysis remains conservative English headline-based
rules, not full-text understanding, causal attribution or proof of profit.

Additional validation: `node world_panel_test.js`, the source reliability,
event-integrity and Treasury parser regressions, plus the existing full Linux
suite, backup/authentication and execution guards. Synthetic parser fixtures
verify rejection behavior; only actual production fetch logs establish that a
provider is currently working. No forced order or live endpoint is introduced.

## Requirement and evidence matrix

| # | Requirement | Implementation / practical limit |
|---|---|---|
| 1 | Global news collection | Existing Alpaca subscription and broader GDELT metadata query; public publisher feeds for Fed, ECB, NOAA, USGS, RBA, Statistics Canada, Treasury and BoE. Per-source health; 403/timeouts are failures, never represented as connected. Commercial publishers are metadata-only until existing licensing can be verified. |
| 2 | Event analysis | Clause-scoped negation, failed ceasefires, de-escalation before war keywords, supply vs demand, refinery disruptions, trade, rates, bank stress. Conservative lexical hypotheses; primarily English, not general multilingual understanding. |
| 3 | Oil/diesel/commodities | USO/BNO/UNG/GLD/SLV/CPER and existing cross-market funds, clearly marked ETF proxies with timestamp and missing-data states. No direct ULSD/diesel price or crack-spread calculation is invented. |
| 4 | Sector rotation | Directional event-to-sector graph; corroborated, fresh, price-confirmed sectors receive at most two universe-ranking points. Existing momentum and all eligibility gates remain. XLI is a broad industrial benchmark for airlines/defense, not a direct industry index. |
| 5 | Market reaction | Completed 5-minute fund bars, timestamp freshness, directional agreement; first receipt quote observations when an existing fresh stream quote is available. Missing initial prices remain absent. Contemporaneous association is not causal attribution. |
| 6 | Learn from rejected and submitted candidates | Existing decision journal gains 240/1440m labels in addition to 5/15/60m. Each horizon uses completed historical minute bars only; no current-price backfill. Candidate-time world/event context is frozen before asynchronous writing. Submitted orders and broker-confirmed fills remain distinct. |
| 7 | Economic calendar | Existing BLS ICS plus official FOMC meeting dates and EIA publication schedule with holiday exceptions and US Eastern DST. Date-only FOMC events never receive an invented exact time. Earnings calendar unavailable without a verified feed. |
| 8 | Crypto intelligence | Crypto-specific hacks/depegs/adoption plus macro effects; separate five-minute BTC/ETH quote/spread/completed-bar context using existing streams. Missing/stale quotes do not become confirmations. |
| 9 | Controlled adaptive routing | Event route requires independent-source corroboration, fresh evidence and positive market reaction. No statistical shortcut to bypass risk, spread, cost, quote freshness or stoploss gates; no automatic promotion from validation. |
| 10 | World situation panel | Expandable Verdenssituasjon panel, source links and health, event confidence, sector hypotheses/reactions, commodity proxy labels, crypto and calendar. Broker order status is shown separately. |
| 11 | Source control | Origin/agency attribution, similar-title clustering, exact-origin deduplication, publication/receipt timestamps, freshness decay, conditional HTTP caching, 512KiB RSS cap, bounded items, one worker per provider group and 30-minute failure backoff. Corroboration is a heuristic, not a fake-news detector. |
| 12 | Historical validation | `paper_research.validate_news_decisions`: fixed chronological development/holdout split, 24h embargo, mature labels, one symbol/day to reduce overlap, estimated round-trip costs, separate rejected/submitted/observed cohorts and insufficient-sample flags. No V5 performance claim is possible from pre-V5 archives lacking event context. |

## Safety and resource budgets

The existing Alpaca PAPER endpoint hardblock and Saxo SIM endpoint hardblock are retained. This module never has a broker order API. Stoploss, position limits and account risk limits are unchanged. No order acceptance quota and no forced test order is introduced.

World polling uses one background worker every 600 seconds. GDELT also polls every 600 seconds; crypto context every 300 seconds. Existing subscribed Alpaca news remains stream/REST. News items are capped at 600, event clusters at 80, dashboard events at 12 and world snapshots retained for 14 days. Existing disk-budget guards stop research writes and new entries at their configured reserve limits. The active database must remain on local transactional storage; `resolve_state_dir` rejects OneDrive-named path components.

## External storage and restore

The connected SharePoint tool can read `AI/tradingbot` and the existing 2026-11-26 evidence ZIP. It exposes no upload action in this session. This connection does **not** authenticate the Render process. The existing PC backup instructions describe manual PC download plus OneDrive synchronization, not an authenticated cloud-to-cloud connection.

The existing ZIP was downloaded from OneDrive and restored into an isolated temporary directory: ZIP CRC, all four manifest SHA-256 hashes and every SQLite `integrity_check` passed. Credential-pattern scanning also passed. No active database, execution state or broker order was restored. This verifies that specific existing backup, not a new offsite backup or the runtime's OneDrive credentials.

Evidence exports continue to use an allowlist. New credential-pattern guards refuse a snapshot before export if credential-shaped content is detected, without printing matched data. These are defensive scans, not a proof against arbitrary encoded secrets. No new secret is stored in OneDrive. The pre-existing `.env` filename was observed in the remote folder listing; its contents were not read or modified.

Until runtime external upload plus remote checksum verification is actually demonstrated, local transactional storage and current strict budgets remain authoritative. Never delete originals based merely on a local synced copy. The existing backup preserves order evidence, never automatically restores order intents or credentials.

## Validation

Run `python -m unittest discover -s tests -q`, `python -m unittest onedrive_backup_test -q`, `python safety_test.py`, and syntax/static checks. The new V5 workflow runs the full suite on Linux before merge. Local Windows baseline has pre-existing file-handle/permission-related test failures; compare baseline and changed branch, and use Linux CI as a separate result, without hiding failures.

The 2026-11-26 archive has only 5/15/60m outcomes and no V5 event identifiers. The first 50,000 chronological candidate rows were correctly excluded by the V5 validator rather than relabeled with future knowledge. Allow real post-deploy observations and 24-hour labels to mature before assessing V5 behavior.

## Official references verified during implementation

- [Fed RSS](https://www.federalreserve.gov/feeds/feeds.htm)
- [ECB RSS](https://www.ecb.europa.eu/home/html/rss.en.html)
- [RBA RSS](https://www.rba.gov.au/rss/)
- [NOAA feeds](https://www.noaa.gov/rss-feeds)
- [USGS publisher feed](https://www.usgs.gov/news/news-releases/national-news-releases)
- [FOMC calendar](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)
- [EIA schedule](https://www.eia.gov/petroleum/supply/weekly/schedule.php)
