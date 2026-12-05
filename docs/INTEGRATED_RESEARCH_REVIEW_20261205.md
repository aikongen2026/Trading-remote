# Integrated research review — 2026-12-05

PAPER/SIM only. Existing risk, execution, AI V6.8 and history are preserved.
Baseline: main f93c508444e141145b4143bdfa2a4c2791628f4e, confirmed Render deploy.
No account secrets or broker data are committed. No external service or subscription added.

## Decisions
- Reuse existing independent crypto regime, trend, breakout and reversal work; no additional trading-model file or order route.
- Stream archived crypto minute bars for up to 90 calendar days, first unambiguous revision of one archive source; report actual 14/30/60/90 day coverage. Historical backfill is retrospective, not point-in-time quote or execution evidence.
- Use three disjoint barrier outcomes, equal time-slot weights and a training-only empirical payoff comparator; validation/test do not change training. Cost stress +25 bps is a research assumption, not actual fees or authorization.
- Conservative limit replay: fixed price, trade-through with positive volume, no optimistic gap price improvement or maker assumption. Reject zero-volume market entry. No changes to broker orders.
- Persist research outputs using existing archive and backup, including unsuccessful variants. The same AI training path consumes the archived regime report when fresh.
- Existing development/holdout, feature-drift audit, position ownership and PAPER/SIM execution guards remain. No automatic promotion. Keep the current 14-day model fit as baseline; extended archive regime analysis is not proof of an improved trading strategy.
- Deferred: external CCXT/Alchemy/on-chain and depth data, Backtrader/LEAN comparison, 90-day provider backfill, point-in-time universe, explicit latency/partial-fill replay and full broker reconciliation audit. Verify entitlements and licensing first. No large ML dependencies on the 512 MiB service.
- The report's substring endpoint-check example is not suitable for authorization. Do not adopt it; use exact endpoint validation and broker reconciliation.
- References: https://docs.alpaca.markets/us/docs/crypto-fees ; https://docs.alpaca.markets/us/docs/real-time-crypto-pricing-data ; https://scikit-learn.org/stable/modules/calibration.html ; https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html ; https://doi.org/10.21314/jcf.2016.322 . Research hypotheses, not evidence of production edge.
