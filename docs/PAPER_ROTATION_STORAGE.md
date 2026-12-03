# Rotating broad PAPER research and OneDrive storage (December 2026)

## Operating model
- Catalogued symbols are not positions. Alpaca PAPER currently has a bounded equity catalog.
- The existing scanner observes up to 100 names per 30-second cycle when its
  free IEX/API budget, Render memory, available disk and exchange session permit.
- The full-trading research roster is capped at 25 *additional* names. Existing
  strategy, Edge, sector, quote freshness, Entry Confirmation, ownership and
  broker risk gates remain unchanged.
- Every 15 minutes the research roster preserves up to 20 highest scoring
  current candidates and rotates up to five previously unselected eligible
  names. Lanes include broad coverage, scoring, up/down daily move, liquidity
  and spread. This is not sector diversification and has no guaranteed outcome.
- This engine performs research selection, not paper order placement.
- Actual data quality and candidate suitability are determined again before
  order entry; score is not a calibrated chance of profit.

## External information roadmap
Use the existing shared real-time news consumer, market intelligence,
corporate actions and calendars. Compare news publication/receipt times to
pre-decision observations and later *measured* changes, maintaining no-lookahead.
SIP historical observations older than 15 minutes can support retrospective
research if account entitlements are independently checked. Alpaca's SIP-based
screener movers/most-actives are account-dependent and remain unenabled until
a confirmed free entitlement. Do not scrape TradingView or paid news sources
for automated trade inputs. Inspect source health; missing data is not neutral.

## Resource and OneDrive recovery
- Never move an active SQLite database onto a synced/network filesystem.
- A local selected OneDrive folder does not authorize Render-side uploads.
- Server-to-OneDrive uses separately authenticated Microsoft Graph or rclone.
- The existing verified rclone uploader handles sealed immutable archives
  and evidence backups, and only prunes an uploaded archive after verification.
- No unverified current data, trade ledger, open order or revision may be deleted.
- The startup-only STATE_FILE_INVENTORY reports category totals and the largest
  *data files*, never token or configuration files; use it to identify the
  capacity offender before selecting a retention/compaction fix.
- Render has a paid persistent disk and 512 MiB memory; increasing it would
  cost money. No upgrade or new subscription is part of this change.
- Optional research yields to broker reconciliation, emergency exits, disk
  guard, RAM guard and API quota. Research pauses are visible, not hidden.

## Acceptance checks
Tests: diversity across research lanes, max five new names each rotation, stale
quote rejection, paper-only access, manual-position ownership, bounded snapshot
batches, read-only disk inventory and unchanged execution/risk thresholds.
After deploy: verify running commit, new inventory, discovery scan counts, 
research roster churn, reserved disk capacity and PAPER/SIM state. A green
deployment is not evidence of positive trading performance.

## Finish server-side OneDrive once (separate from local browser downloads)
1. Sign in to the TradingBot dashboard and open /onedrive/server-setup.
2. On Windows, run the official rclone program's `rclone authorize "onedrive"`,
   authenticate with the intended Microsoft account, then copy only the
   **JSON token** into the authenticated HTTPS setup form. Do not paste
   credentials or token into ChatGPT.
3. Enter the existing dashboard password in the second field. The browser
   sends both once directly to /api/onedrive/pair; nothing is persisted on
   the device. The server confirms access to the configured folder before
   committing a rotated refresh token to its persistent private volume.
4. The existing worker retries and uploads in the background even when the
   user's PC is off; read /api/report-storage in-app for connection,
   archive and backup timestamps. Only a nonempty verified backup timestamp
   establishes a successful backup. The folder configured in Render must
   match AI/TR bots/Lagring; the direct Graph client is currently unconfigured.
5. If no refreshed token has ever been paired, no automatic offload occurs:
   previously downloaded report ZIPs don't authorize the server.
