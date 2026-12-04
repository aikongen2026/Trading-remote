# V6.4 research review (2026-12-04)
## Scope
Public documentation and research summaries, not third-party source-code copying, not proof of other bots' profitability. Keep PAPER/SIM, existing orders and risk unchanged. No new libraries, services, APIs or credentials. Existing 14-day frozen test is not altered by rolling retraining.
## Comparative findings
- FreqAI: adaptive fit, model expiration, support warnings, prefix and warm-up analysis. Adopt lightweight diagnostics first, not the full Freqtrade stack.
- LEAN: model fills, fees and latency distinctly. Alpaca PAPER omits queue position, market impact and several real costs. The 30-minute example was only a midpoint simulation with unequal holding times; do not treat its two trades as an advantage.
- Qlib and FinRL: separate prediction, selection, allocation, timing and execution. Compare with a fixed baseline on later sessions; neural/RL training belongs outside the current Render worker.
- NautilusTrader: recover order state from venue reports and treat unknown submissions separately from definitive failures.
- Hummingbot: orderbook/market-making architecture is useful research but fee/spread/inventory risk and broker capabilities must be checked; no new exchanges.
- Academic studies: Gao et al. (2018) opening return measured from prior close vs final half-hour in ETFs; Gu/Kelly/Xiu (2020) monthly equity risk premiums; Nagel (2011) liquidity and reversal; Tetlock (2007) daily news sentiment; Moreira/Muir (2016/17) volatility-managed factor portfolios; Frazzini et al. (2018) institutional trading costs. Time horizons and samples are different from our minute-level bot; no claim of direct profitability.
## Implemented experiment
Existing logistic fit remains unchanged. Estimate average positive and nonpositive net mark from development examples alone. Require at least 60% estimated probability and positive conditional expectation at extra 25 basis points, p >= max(.60,(loss+25)/(gain+loss)). A threshold above 1 selects nothing. Compare fixed probability, payoff-aware, and payoff-aware with a predeclared marginal standardized distance <=4 using the same later holdout. Report sample size, coverage, mean, median, stress and calibration bins. Model probabilities remain uncalibrated; conditional magnitude is a simple exploratory estimate, not realized P/L. No promotion/order authority. Existing frozen model stays untouched.
## Next hypotheses (not implemented)
1. Prefix-invariance/warm-up tests on actual indicator implementation; use as-of data and corporate-action provenance.
2. Market regime/liquidity segmented trend vs reversal and matched equal-duration exits. ETF open/close hypothesis on completed session calendar.
3. Test news surprise, reaction and reversal with publication/receipt/revision timestamps; compare against no-news ablation.
4. Independent later windows, benchmark, turnover, daily loss tails, missed/unfilled entries; compare nonlinear candidate only after sufficient labels and resource budget.
5. Reconcile CFEE/FEE, fills and inventory in credited asset units. Existing P/L remains unverified until reconciled.
All source URLs and rules in the versioned knowledge JSON. OneDrive mirrors public knowledge; private archive is encrypted and independent. No historical deletion before verified recovery.
