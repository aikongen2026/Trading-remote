VERSION: 4.5.0-adaptive-edge

# TradingBot Research Edge V4.2

## New in 4.20.1: Shared, bounded Alpaca news

The integrated bot uses one Alpaca news connection for the existing intelligence
and Edge consumers. The modifier cache has size and age limits; duplicate or
revised articles retain their original publication time. REST recovery and
periodic reconciliation remain available without a second news socket. Stream
shutdown closes its connection, and optional consumer failures are isolated.

The accompanying [Alpaca data review](docs/ALPACA_DATA_REVIEW.md) documents free
data options, PAPER interpretation and further improvements that require separate
correctness work. This release keeps the current execution mode, position/risk
rules and data subscriptions.

## New in 4.20.0: Broader PAPER market discovery

**Botens marked** adds a filterable IEX stock/ETF catalog, bounded background
scanning, and forward price observations. The scanner can cover up to 12,000
provider-confirmed listed equities while handing at most 25 additional names to
the existing deeper analysis. New names enter gradually; existing position,
entry, loss and order-protection rules continue to apply. See
[discovery behavior, learning and limits](docs/MARKET_DISCOVERY.md).

### Shared chart data and clear bot coverage

Intraday charts reuse the bot's existing minute history when the optional API
budget is busy. No paid data upgrade or extra stream is required. The overlay
now distinguishes configured symbols, the active stock selection, open account
positions, recent closed trades, and the separate TradingView screener.

### Bounded offsite backup preparation

The existing direct OneDrive backup now snapshots SQLite to a temporary disk
file and streams compression, upload and checksum verification. It no longer
builds multiple full database copies in Python memory. The shared Google Drive
caller uses the same bounded snapshot helper. Existing connection requirements,
file caps and resource admission remain in force. Local OneDrive ZIP validation
also accepts the optional market-discovery database while retaining its strict
allowlist and integrity checks. These code changes do not connect an account.

### Lower transfer and collection overhead

Hidden dashboard/research tabs stop display polling and refresh immediately on
return; visible refresh intervals and background trading/research continue.
Chart and market-table responses use the existing private gzip response path,
preserving all rows and fields. Paginated stock and crypto history retains only
the requested tail per symbol between pages, preserving the final bars and
pagination semantics while avoiding a growing history list in memory.

## Added in 4.19.4: Graf og marked

The dashboard now has a read-only chart overlay with actual Alpaca PAPER
executions, indicators and a watchlist, plus an optional TradingView screener.
Open **Graf og marked** or click a symbol. See
[market terminal behavior and data limits](docs/MARKET_TERMINAL.md).

Remote Alpaca paper-trading bot med enkelt PC/mobil-dashboard, intelligence/expected-value-lag og ny ordrekoordinator.

V4.2 beholder V4/V4.1-funksjonene og legger særlig til:

- vedvarende én-exit-per-symbol koordinering
- `client_order_id` og avstemming før retry etter timeout
- delutførelses-sikkerhet
- restart-sikker exit-state
- signal-reset før ny inngang etter avsluttet handel
- kort bekreftelse på myke signal/intelligence-exits for å redusere buy/sell-churn
- broker-side bracket TP/SL i ordinær aksjehandel
- dashboard-status for ordresikkerhet
- Alpaca portfolio-equity som grunnlag for resultatpanelet

## Deploy/update

`START_TRADINGBOT.bat` i nedlastingspakken kopierer `UPLOAD_TO_GITHUB` til eksisterende GitHub-repo, pusher `main`, venter på riktig `VERSION`, og åpner dashboardet. Render Environment beholder Alpaca-nøkler/passord og de blir ikke lagt i GitHub.

## Viktig

PAPER bør brukes til nok data viser positiv forventning etter spread, slippage og gebyrer. Ingen strategi garanterer gevinst.

## V4.4.1 profit dropdown
Klikk på I dag / 3 dager / 7 dager i RESULTAT-panelet for å se faktiske vinnende avsluttede trades fra Alpaca fills. Listen viser symbol, brutto realisert P/L, avkastning, entry/exit, mengde og holdetid. Hovedtallet i RESULTAT er fortsatt portfolio equity og kan inkludere åpne posisjoner.
