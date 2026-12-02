# TradingView Lightweight Charts

Vendored, unmodified standalone production build from the official npm package
`lightweight-charts@5.3.0` (https://www.npmjs.com/package/lightweight-charts).

- File: `lightweight-charts.standalone.production.js`
- SHA-256: `338a625ece52c5b85fb026e222dad5d0f365f745060afbfae96bda91636142e9`
- License: Apache-2.0; see `lightweight-charts.LICENSE`.
- Notice: `lightweight-charts.NOTICE`, from the official v5.3.0 tag:
  https://github.com/tradingview/lightweight-charts/blob/v5.3.0/NOTICE

The market terminal keeps visible TradingView attribution and the chart-library
attribution logo. The library provides rendering only; authenticated Alpaca PAPER
data comes from the bounded `/api/market-chart` endpoint. This file is loaded only
when the terminal opens. No CDN is required for the account chart.

The optional screener uses TradingView's official hosted widget separately, inside
a cross-origin sandboxed iframe. Its data is never ingested by the trading engine.
