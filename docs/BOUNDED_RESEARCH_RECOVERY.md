# PAPER storage and research recovery

Do not use OneDrive as a live SQLite filesystem. Existing Windows OneDrive sync
remains the transport; no new Microsoft consent or account is required. Render
keeps the active journal on its existing persistent volume. The 96 MiB physical
reserve, 96 MiB bulk-telemetry threshold, 16 MiB entry guard and default 850 MiB
cap remain unchanged. With at least 24 MiB remaining, allow only the existing
replace-only 2 MiB crypto candle cache and 256 KiB research result. No long-history
writes or backfill when bulk telemetry is blocked. The report explicitly labels
bounded existing history; this is not automatic strategy promotion.

Scan backups using an equivalent prefix prefilter and the existing exact regex.
Keep both the complete snapshot integrity checks and fail-closed credential
guard. On a blocked compacted snapshot, disclose only the fixed pattern category
and allowlisted SQLite object, never the matched text. A valid OneDrive archive
and restore verification remain prerequisites for any deletion or archival
migration of original evidence. Do not claim space is reclaimed by this change.

P/L: accept documented cash receipts (CSR) only under existing numeric/cash
validation. Other unscoped basis changes still block realized P/L. Report
documented activity-code counts, never raw unknown values. Reference:
https://docs.alpaca.markets/us/reference/getaccountactivitiesbyactivitytype-1

No order, PAPER/SIM, position ownership, risk limits, data entitlements,
subscription or Render plan changes.
