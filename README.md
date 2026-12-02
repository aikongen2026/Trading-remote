VERSION: 4.5.0-adaptive-edge

# TradingBot Research Edge V4.2

## New in 4.19.4: Graf og marked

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
