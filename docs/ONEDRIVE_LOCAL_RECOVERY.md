# OneDrive local backup recovery / no new Microsoft OAuth
The Render backend can export an evidence archive only when PAPER, verified bandwidth, sufficient memory and US equity quiet hours permit. The already signed-in local Windows OneDrive program is the destination.
- The existing Windows Task Scheduler service `TradingBot-OneDrive-PAPER-Backup` runs at 03:30 and 08:15 Oslo local time plus Windows logon. Both are outside 04:00–20:00 New York weekdays; Render enforces the real US-session rule.
- A 429 from Render is a deferral; no claim of backup success. Retry at the next scheduled window. Other transport and integrity failures remain failures.
- After a verified HTTP ZIP and SHA256/SQLite manifest checks, Windows places it in `AI/TR bots/Lagring/Backups`. OneDrive sync into Microsoft cloud occurs asynchronously; only viewing the remote OneDrive folder establishes cloud arrival.
- An installer already copied to `%LOCALAPPDATA%\\TradingBotBackup` **does not auto-update from GitHub**. To update old scheduled triggers, the user must re-run the trusted script on their own PC. There is no remote execution capability or Microsoft OAuth bypass.
- A full recovery requires a verified complete archive. Keep original SQLite data and journals on Render until OneDrive cloud presence, integrity, and restoration have been checked. The backup does NOT itself reduce the Render state budget.
- Do not re-run heavy exports during stock session; they can delay market risk monitoring. Preserve PAPER/SIM and all risk limits. No order or LIVE behavior changes.
