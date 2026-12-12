# V7 shared-plan adaptive multistrategy research

Integrates the existing SMA reference, Trend Pullback, Donchian Breakout
and Range Reversion into the same six-hour V7 trainer. Fixed ADX < 20
uses the range rule, otherwise breakout when that predeclared rule passes,
else pullback. Unsupported hourly context is unknown, not cash.
The existing production Trend, Scalp, Cross and Hype rules and router are
not replaced. No new order client or authorization.

A common retrospective 14-calendar-day window and final four-day holdout
with 60-minute embargo compare fixed selections, not optimized winners.
A UTC two-hour grid, at most 24 slots per symbol, uses at least 32 contiguous
completed five-minute input bars. Only input coverage chooses slots.
The same existing V7 60-minute hypothetical geometry and friction
(12 bp stock, 64 bp crypto, +25 bp stress) are used for every selected rule.
These are cost-adjusted reference-price scenarios, not strategy-specific
fills or measured profitability. Missing inputs and future paths remain
unknown. Equal-slot paired deltas versus SMA avoid treating simultaneous
symbols as independent. Results are exploratory, not the already locked
independent V7 train/validation/test trial.

Stock uses already read IEX regular-session archive bars, crypto the
existing candle cache. Full New York hourly buckets may bridge weekends
but not missing hours, holidays or early closes; those remain unsupported.
No new HTTP, database scans, background task, paid resources, risk setting
or trade eligibility change. Optional comparison CPU work is bounded to
four seconds per market with the existing memory and training deadline
guards. Partial coverage is explicit. Results are compact metadata inside
the existing archived model and never grant order authority.

## Crypto friction challenger v2

A fixed research-only SMA subset requires trailing hourly volatility scale at least assumed round-trip friction plus the existing 25bp stress, and a hypothetical target above stressed friction. No production threshold, risk setting, fee assumption, holding period or baseline rule changes. Unknown features or future price paths remain unknown. Report selected and screened-out counts, gross-independent net and stress, and equal-slot paired deltas. A reduction in losses through abstention is not evidence of profitable trading. Complete positive-volume aggregate reference buckets remain price scenarios; they do not establish executable individual-minute fills. Conflicting valid duplicate crypto minutes in supplied history are excluded rather than silently overwritten. Report actual usable minute, zero-volume, aggregate and sampling coverage. Existing bounded collector and model archive are reused; no new network, scheduler or order path. Older reference model reports and the formal locked V7 trial remain unchanged.
