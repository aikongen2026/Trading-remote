# Report memory and results repair — 4.19.3

## Problem and observed evidence

Render recorded `oomKilled` at 2026-12-02 15:17:14 UTC with a 512 MiB instance
limit. Before the failure, sampled memory was already around 499–507 MiB.
There was no report-start logging, so the exact share of the final peak caused
by the user's three-day report cannot be reconstructed from old logs.

The export wrote its final ZIP to disk, but first retained entire decision,
shadow, event and candle datasets as Python objects. A disk-backed final ZIP
alone did not bound this working memory. The learning journal was about
699 MiB and total local state about 798 MiB.

The P&L backend had 12 symbols with calculated closed results and two with
open results. Alphabetical rows without trades and a stretched flex layout
made those results difficult to find and read.

## What changes

- **Resultater** is the default symbol filter. Sold positions remain visible
  after quantity returns to zero. Amounts, gain/loss labels and closing-fill
  counts stay together in a bounded column. Realized FIFO gross USD and open
  broker P&L remain distinct; missing data is not replaced with zero.
- Report working datasets are spooled to private temporary SQLite files with
  a 1 MiB cache, disk sorting and no memory mapping. API candles are fetched
  one symbol and at most 1,000 rows per page. FIFO lots, lookup indexes and
  derived report rows also remain on disk.
- The existing single-file ZIP schema is preserved. Raw records are retained;
  memory/disk pressure fails the job instead of publishing a silent truncation.
- The dashboard starts one background report and polls small status messages.
  Completed downloads stream from a file. Refreshing the page resumes the
  same job. The legacy export URL remains supported and memory guarded.
- A shared lock serializes optional report/research/backup work. An admission
  check reserves at least 64 MiB, with periodic checks during report processing.
  The guard defers optional work if Render's memory accounting is unavailable.
  This does not pause the trading engine or change trading controls.
- Diagnostic summaries are cached for 60 seconds instead of repeatedly
  querying the same journal every trading cycle. Trading calibration and
  decisions are unchanged. Allocator arenas are bounded in the Docker image.
- `/healthz` and runtime logs distinguish process RSS, peak RSS, anonymous
  memory, container usage and file cache. These measurements are different;
  old near-limit samples are not proof of a Python memory leak.

## OneDrive behavior

At investigation time both direct OneDrive methods were disconnected. The
existing `AI/TR bots/Lagring` folder contained the verified November 15 backup,
with no newer entries. A configured destination alone is not a connection.

The report panel now has **Velg OneDrive-mappe**. On supported desktop browsers,
the user selects their local synchronized folder once, for example:

```text
C:\Users\ChristianFayeLund\OneDrive - Straye AS\AI\TR bots\Lagring
```

The browser stores the selected folder handle locally and streams each report
to a new file there, without creating a complete ZIP Blob in browser RAM.
Permission is checked again when needed; existing files are not overwritten.
A failed or incomplete download is aborted and its newly created file removed.
Other browsers use ordinary downloading and can select OneDrive in Save As.

The app confirms **local file writing** only. The OneDrive desktop application
performs cloud synchronization; the app cannot prove that synchronization has
finished. This change does not create OAuth credentials or turn on the
disconnected direct cloud backup. Active SQLite journals remain on Render's
disk; no historical source records are deleted or moved by report generation.

## Validation boundaries

Fresh-process stress tests used synthetic journals with the same report
generation and streaming verification as the app:

| Fixture | Decisions / shadow rows / events | Source SQLite bytes | JSON bytes | Peak process RSS | Added report RSS |
|---|---|---:|---:|---:|---:|
| 3 days | 24,000 / 24,000 / 2,400 | 126,763,008 | 124,921,038 | 46,956,544 | 2,826,240 |
| 30 days | 240,000 / 240,000 / 24,000 | 1,267,679,232 | 1,249,589,045 | 59,469,824 | 15,273,984 |

These are process measurements for a report-only fixture, not the total
live trading service or a guarantee about every workload. Archive reading
verified the full expected counts and absence of the synthetic secret marker.
The independent review also compared 100 randomized fractional FIFO datasets
and a complete old/new report; existing computed values matched.

Tests use synthetic broker data and temporary journals. They cover FIFO,
partial fills, causal decision matching, unknown results, streaming completeness,
large-dataset peak memory, concurrent jobs, pressure rejection, auth, cleanup,
browser stream backpressure and local folder failure cases. No test orders are
submitted. Live report download requires an authenticated dashboard session.

PAPER/SIM, position protection, entry filters, risk limits and the Render
compute subscription are unchanged.

## Report timeout follow-up
The seven-day production export reached ZIP_WRITING and exceeded its cooperative deadline. Index-ordered SQLite payload reads now use one streaming cursor when the query plan needs no temporary B-tree; arbitrary sorts still use narrow row IDs. AI_ANALYSE.json uses lossless DEFLATE level 1, retaining the existing schema, raw records, resource guards and deadline. The faster compression can increase network bytes, so direct encrypted cloud transfers must retain shared egress admission. Local synthetic correctness and historical-sample compression measurements are not full live report timing evidence.

## Long-period report budget
A 30-day production report reached ZIP_WRITING but ran out of the short-period 780-second cooperative budget. Preserve the proven 1-7 day limit and add 45 seconds per day beyond seven, with a hard configured ceiling of 1800 seconds (14 days: 1095 seconds). Both async and legacy builders use the same policy. It remains cooperative, not a wall-clock guarantee during external I/O; no new concurrent jobs or risk authority. The browser shows the selected server budget. The report-only recursive redaction now skips unnecessary scalar recursion and generator-based substring tests while retaining exactly the same sensitive keys and nested data handling. Source data, ZIP schema, shared work lock, memory/disk safeguards and all trading controls stay unchanged. The longer budget can delay other optional heavy tasks; real 30-day delivery and runtime resource observations are required before declaring success. No direct server OneDrive upload is implied.
