# Trading Intelligence V6 (PAPER/SIM research only)

Rollback point: df3150d23445f86e42c4005f33dfedef639f032e, branch
backup/pre-trading-intelligence-v6-20261204. This backs up source, not the
database. Preserve the existing persistent disk and OneDrive setup.

The reviewed report docs/TRADING_KNOWLEDGE_AND_EVIDENCE.md is translated into
fixed causal feature construction, cost-aware reference labels, separate
target/stop/timeout labels, chronological split/embargo, and baseline comparison.
A fingerprint and previous/current strategy selections are recorded with each
model report. It is not an arbitrary natural-language agent or a claim that a
PDF itself trains coefficients. No private report contents enter this public repo.

Train up to six fixed L2 logistic models in the existing six-hour research job
using bounded SQLite journal ID windows, existing IEX audit bars and crypto
candles. No additional broker/API reads. Preserve unknown/missing data.
Historical samples may lack complete provenance and corporate-action history;
rolling holdouts are exploratory, not prospective proof. Model estimates
are reference marks rather than broker fills; fixed barrier geometry is not
the production plan. Cost assumptions: 12 bp stock, 64 bp crypto. Existing
strategy results and prior report are retained as context, not target leakage.
All models are shadow-only. No autonomous strategy activation, order access,
position change, new risk allowance or LIVE path.

Keep the current Render instance and disk budgets. Use the existing heavy-work
mutex and 192 MiB working-set / 128 MiB raw headroom guard. Reuse already loaded
candles; read SQLite with small page cache, bounded queries and deadline.
The existing 256 KiB report is the persistent model store. The ten-minute
supervisor writes at most 32 KiB, only when the small research budget allows.
It reads fresh authenticated PAPER status, reports candidate score counts and
resource/PNL/learning blockers, and cannot change controls. No extra dependencies,
OpenAI API billing or subscription. Actual disk expansion still needs user consent
and a reviewed cap change; increasing the disk alone will not change the cap.
