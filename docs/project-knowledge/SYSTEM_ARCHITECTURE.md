# Systemkart

Repository: [Trading-remote / main](https://github.com/aikongen2026/Trading-remote/tree/main). Bruk eksisterende Render-tjeneste, bekreft kjørende commit. Denne dokumentasjonsbranchen er aldri deploy-kilde.

| Område | Relevante moduler (kontroller gjeldende kode) |
|---|---|
| Handel | trading_bot.py, execution_guard.py, trade_health.py, profit_engine.py |
| Kontroll/app | cloud_app.py, control_server.py, static/, templates/ |
| Marked/graf | market_discovery.py, crypto_universe_research.py, market_chart.py, static/market-terminal.js |
| Nyheter | intelligence_engine.py, global_intelligence.py, treasury_source.py |
| AI/forskning | trading_intelligence_v6.py, ai_training_worker.py, paper_research.py, market_learning.py, decision_evidence.py, decision_plan_evidence.py, crypto_archive_evidence.py, adaptive_v7.py |
| Data | research_archive.py, legacy_research_recovery.py, state_storage.py, runtime_audit.py |
| Megler/regnskap | broker_history.py, symbol_pnl.py, pnl_activity_recovery.py, exit_trade_audit.py, trade_export.py |
| Arkiv | archive_crypto.py, local_backup_export.py, archive_relay.py, archive_restore_verify.py, scripts/restore_encrypted_archive.py |
| Kontroller | tests/, .github/workflows/, JavaScript-regresjonstester |

Eksakt PAPER/SIM-endpoint og kontokontroll. Ekstern Alpaca-kobling kan være begrenset til markedsdata, ikke bevis på samme konto. Valgfrie kilders status skal være synlig. Se [Alpaca review](https://github.com/aikongen2026/Trading-remote/blob/main/docs/ALPACA_DATA_REVIEW.md), [markedsterminal](https://github.com/aikongen2026/Trading-remote/blob/main/docs/MARKET_TERMINAL.md), [lagringskapasitet](https://github.com/aikongen2026/Trading-remote/blob/main/docs/EXPANDED_STATE_CAPACITY.md). Ingen autentiseringsverdier, konto-ID eller private driftsopplysninger.

## Resource/source paths added 2026-12-07

- `ai_training_worker.py`: bounded history page-cache advice, measured admission.
- `quote_fallback.py`: flat-only, feed/session scoped three-second reuse; bypass any broker exposure/intent/uncertainty.
- `alpaca_v49.EndpointBudgets`: documented provider-origin scopes, physical attempts through `AlpacaRest._req`, optional reserve preflights.
- `treasury_source.parse_usgs_feed` + `intelligence_engine` + world panel: official bounded date-only context fallback, precise degraded-source and market-freshness labels.

- PR 107: `world_market_context.py` and `AlpacaRest.delayed_context_bars`: one reserved historical SIP request per existing world refresh when current ETF measurements are lacking. Separate display-only context; original quote/market reaction gates remain unchanged. `IntelligenceEngine.refresh_crypto_context` reuses engine quotes in a separate display cache. Calendar and publication check times are shown explicitly.


- PR 134: `crypto_universe_research.py` retains USD frozen policy windows and adds bounded cross-pair catalog context, archived under `crypto_catalog_observed`. Native quote currencies are not converted into USD or ranked by mixed-currency turnover. The dashboard separates trading-stream symbols, catalog and attempted/complete research coverage. No second worker or order client. First full scan may be deferred until a restored pending USD window is settled; process startup is not scan acceptance.

- PR 141: `v7_multistrategy.py` reuses `paper_research.setup`, `v7_historical_replay.entry_inputs` and `v7_plan_learning.path_label`. Optional bounded per-market collectors consume already-loaded historical bars in `trading_intelligence_v6.train`; compact results are stored in the existing model sources and archive. `ai_training_worker.py` requests a one-time guarded schema refresh. The existing V7 policy coordinator, original signal primitives, execution and hard risk gates remain the operational path. See [multistrategy methodology](https://github.com/aikongen2026/Trading-remote/blob/main/docs/V7_MULTISTRATEGY_RESEARCH.md). No additional order authority, scheduler or network calls.
