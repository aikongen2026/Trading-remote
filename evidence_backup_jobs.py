"""Asynchronous, single-job, budget-guarded PAPER evidence backup export.

Build the archive before returning an HTTP download response, avoiding
long-running idle requests on Render. All archive files live in ephemeral
temporary storage; no original database, broker state or credentials change.
"""
from __future__ import annotations

import json
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from local_backup_export import EVIDENCE_FILES, OPTIONAL_EVIDENCE_FILES, EXTENDED_EVIDENCE_FILES, make_archive

# Reserve substantial bandwidth for normal trading and the rest of the user's
# Render workspace. The cap is a user-provided protective budget, not an
# assertion about Render's commercial billing terms.
RESERVE_BYTES = 750_000_000
# Raw SQLite pages compress to roughly 15-20 % once zipped (observed 2026-12:
# ~430 MB sent for ~2.8 GB raw). Budgeting the full raw size blocked every
# backup late in the month. Use a conservative 35 % estimate before the build
# and the exact built size afterwards; the reserve above is kept unchanged.
TRANSFER_RATIO_ESTIMATE = 0.35
BACKUP_MAX_PERCENT_AFTER = 75.0
MAX_METER_AGE_SEC = 3600
READY_LIFETIME_SEC = 1800
MAX_BUILD_SECONDS = 20 * 60  # multi-GB learning copy on 0.5 CPU; relay waits 25 min


def _backup_conflicts_with_us_stock_session(now_utc=None):
    """Conservatively keep optional 700+ MB exports out of US equity sessions.

    This is a backup admission rule, not a trading control. The busy window
    includes pre/post-market (04:00–20:00 ET) and respects US DST automatically.
    It deliberately yields rather than risking stale quotes or delayed exits.
    Weekend exports remain eligible, and no provider API call is required.
    """
    if os.getenv("RENDER", "").lower() not in {"true", "1", "yes", "on"}:
        return False
    now = now_utc or datetime.now(timezone.utc)
    try:
        eastern = now.astimezone(ZoneInfo("America/New_York"))
    except (ZoneInfoNotFoundError, ValueError):
        return True  # fail closed on Render when timezone data is missing
    return eastern.weekday() < 5 and 4 <= (eastern.hour + eastern.minute / 60.0) < 20


def owner_afterhours_window(now_utc=None):
    """One-time owner-authorized exception, not a recurring trading rule.
    Only Dec 4, 2026, 16:00-20:00 New York (after regular trading).
    The authenticated relay additionally restricts the initiating workflow.
    """
    if os.getenv("RENDER", "").lower() not in {"true", "1", "yes", "on"}:
        return False
    try:
        local = (now_utc or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        return (local.year, local.month, local.day) == (2026, 12, 4) and 16 <= local.hour < 20
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return False


def manual_archive_health(state_dir):
    """Fail closed on stale broker/engine or low memory during optional work.
    No broker calls or changes to control/positions. Only read bounded status.
    """
    from memory_runtime import export_memory_status
    try:
        if os.getenv("ALPACA_PAPER", "").strip().lower() not in ("true", "1", "yes", "on"):
            return "paper_only_required"
        memory = export_memory_status(reserve_mb=128)
        if not memory.get("allowed"):
            return "manual_archive_memory_low"
        with (Path(state_dir) / "status.json").open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) > 2 * 1024 * 1024:
            return "manual_archive_status_unavailable"
        st = json.loads(raw)
        t = datetime.fromisoformat(str(st["last_update"]).replace("Z", "+00:00"))
        if t.tzinfo is None:
            return "manual_archive_status_unavailable"
        age = (datetime.now(timezone.utc) - t).total_seconds()
        audit = st.get("order_audit") or {}
        cycle = float(st["cycle_duration_sec"])
        if (st.get("paper") is not True or st.get("auth_ok") is not True
                or st.get("engine_state") != "RUNNING" or st.get("stock_session") not in ("AFTERHOURS", "CLOSED")
                or st.get("kill") is not False or not 0 <= age <= 15
                or not math.isfinite(cycle) or not 0 <= cycle <= 3
                or audit.get("verified") is not True or audit.get("partially_filled_open") != 0):
            return "manual_archive_engine_busy"
        return ""
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return "manual_archive_status_unavailable"


class BackupJobManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.job = None
        self.sent_reserved_bytes = 0
        self.reservation_month = None

    @staticmethod
    def _paper():
        return os.getenv("ALPACA_PAPER", "true").strip().lower() in ("true", "1", "yes", "on")

    def _size_and_budget(self, state_dir, profile='legacy', transfer_bytes=None, allow_hard=False):
        if not self._paper():
            return 0, "paper_only_required"
        root = Path(state_dir)
        current_month = datetime.now(timezone.utc).strftime("%Y-%m")
        if self.reservation_month != current_month:
            self.sent_reserved_bytes = 0
            self.reservation_month = current_month
        try:
            raw_size = 0
            optional=OPTIONAL_EVIDENCE_FILES + (EXTENDED_EVIDENCE_FILES if profile=='encrypted' else ())
            names=EVIDENCE_FILES + tuple(name for name in optional if (root/name).is_file())
            for name in names:
                item = root / name
                if not item.is_file():
                    return 0, "evidence_database_missing"
                raw_size += item.stat().st_size
                wal=root/(name+'-wal')
                try:
                    raw_size+=wal.stat().st_size
                except FileNotFoundError:
                    pass
            if profile=='encrypted':
                from extended_evidence import supplemental_candidates
                raw_size+=sum(p.stat().st_size for p in supplemental_candidates(root))
            metering = json.loads((root / "render_usage.json").read_text(encoding="utf-8"))
            if not isinstance(metering, dict) or metering.get("source") != "render_api":
                return raw_size, "render_metering_not_verified"
            checked = datetime.fromisoformat(str(metering["checked_at"]).replace("Z", "+00:00"))
            age = (datetime.now(timezone.utc) - checked.astimezone(timezone.utc)).total_seconds()
            if age < -300 or age > MAX_METER_AGE_SEC:
                return raw_size, "render_metering_stale"
            used_gb = float(metering["used_gb"])
            cap_gb = float(metering["cap_gb"])
            if not 0 <= used_gb <= cap_gb or cap_gb <= 0:
                return raw_size, "render_metering_invalid"
            # Use the exact built archive size when known, else a conservative
            # share of the raw size, plus previously started downloads not
            # yet visible in metering.
            need = int(transfer_bytes) if transfer_bytes is not None else int(raw_size * TRANSFER_RATIO_ESTIMATE)
            free_budget = (cap_gb - used_gb) * 1_000_000_000
            # An optional backup must never push the shared meter into the
            # HARD throttle band (75 % of cap, render_usage_guard): it waits
            # for the monthly reset instead of slowing trading data.
            # allow_hard: a single owner-dispatched run (never scheduled).
            # The cap, the reserve and the free-budget check below still hold.
            if not allow_hard and (used_gb + need / 1_000_000_000) / cap_gb * 100.0 >= BACKUP_MAX_PERCENT_AFTER:
                return raw_size, "render_bandwidth_budget_low"
            if free_budget < need + RESERVE_BYTES + self.sent_reserved_bytes:
                return raw_size, "render_bandwidth_budget_low"
            return raw_size, ""
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return 0, "render_metering_unavailable"

    def _snapshot(self):
        job = self.job
        if not job:
            return {"phase": "idle"}
        result = {
            "phase": job["phase"],
            "id": job["id"],
            "started_utc": job["started_utc"],
            "error": job.get("error", ""),
            "size_bytes": job.get("size_bytes"),
            "zip_sha256": job.get("zip_sha256"),
            "download_url": "/api/evidence-backup" if job["phase"] == "ready" else None,
            "owner_afterhours_override": job.get("owner_afterhours_override", False),
            "stage": job.get("stage", ""),
            "database": job.get("database", ""),
            "database_pages_percent": job.get("database_pages_percent"),
            "elapsed_seconds": max(0, int(time.monotonic() - job.get("started_monotonic", time.monotonic()))),
        }
        return result

    def _discard(self):
        if self.job:
            handle = self.job.get("handle")
            if handle:
                try:
                    handle.close()
                except OSError:
                    pass
        self.job = None

    def _build(self, job_id, state_dir, profile='legacy'):
        handle = None
        from memory_runtime import HEAVY_WORK_LOCK, export_memory_status
        acquired = HEAVY_WORK_LOCK.acquire(blocking=False)
        try:
            from local_backup_export import EvidenceArchiveError
            if not acquired:
                raise EvidenceArchiveError('heavy_work_in_progress')
            memory = export_memory_status()
            if not memory['allowed']:
                raise EvidenceArchiveError(memory['error'])
            with self.lock:
                owner_override = bool(self.job and self.job["id"] == job_id and self.job.get("owner_afterhours_override"))
            last_health = [0.0]
            if owner_override:
                error = manual_archive_health(state_dir)
                if error: raise EvidenceArchiveError(error)
            last_log = [0.0, "", ""]
            # Report progress without filenames outside the fixed evidence
            # allowlist, credentials, account details or archive contents.
            def report(stage, filename, done, total):
                if owner_override and time.monotonic() - last_health[0] >= 3:
                    last_health[0] = time.monotonic()
                    error = manual_archive_health(state_dir)
                    if error: raise EvidenceArchiveError(error)
                    # Give the normal PAPER engine scheduling opportunities.
                    time.sleep(0.005)
                stage = stage if stage in {
                    "snapshot", "integrity", "credential_check", "compact", "hashing",
                    "compressing", "completed", "archive_hash"
                } else "building"
                filename = filename if filename in EVIDENCE_FILES or filename in ("market_discovery.sqlite","research_archive.sqlite") else ""
                percent = min(100, max(0, int(done * 100 / total))) if total > 0 else None
                with self.lock:
                    if self.job and self.job["id"] == job_id:
                        self.job.update(stage=stage, database=filename, database_pages_percent=percent)
                now = time.monotonic()
                if (now - last_log[0] >= 30 or (stage, filename) != (last_log[1], last_log[2])):
                    print("EVIDENCE_BACKUP_PROGRESS " + json.dumps({
                        "stage": stage, "database": filename,
                        "database_pages_percent": percent,
                        "elapsed_seconds": max(0, int(now - began))
                    }, sort_keys=True), flush=True)
                    last_log[:] = [now, stage, filename]
            began = time.monotonic()
            handle, digest, _manifest = make_archive(
                state_dir, on_progress=report, max_seconds=MAX_BUILD_SECONDS,
                extended=(profile=='encrypted'))
            handle.seek(0, os.SEEK_END)
            length = handle.tell()
            handle.seek(0)
            with self.lock:
                if not self.job or self.job["id"] != job_id:
                    handle.close()
                    return
                # Prevent the download if compressed bytes themselves exceed
                # the same conservative remaining-budget calculation.
                _size, budget_error = self._size_and_budget(state_dir,profile,transfer_bytes=length+454,allow_hard=bool(self.job.get('allow_traffic_once')))
                if budget_error:
                    handle.close()
                    self.job.update(phase="error", error=budget_error,
                                    completed_monotonic=time.monotonic())
                    return
                print("EVIDENCE_BACKUP_READY " + json.dumps({
                    "bytes": length, "build_seconds": int(time.monotonic() - began),
                    "exact_logical_restore": _manifest.get('exact_logical_restore',True),
                    "redacted_values": sum(v.get('redacted_values',0) for v in _manifest.get('credential_redactions',{}).values())
                }), flush=True)
                self.job.update(
                    phase="ready", stage="ready", handle=handle, zip_sha256=digest,
                    size_bytes=length, completed_monotonic=time.monotonic(),
                    error="",
                )
        except Exception as exc:
            if handle is not None:
                handle.close()
            # Only allow published error codes, no exception strings or paths.
            if isinstance(exc, EvidenceArchiveError):
                error = str(exc)
            elif isinstance(exc, ValueError) and str(exc) == "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED":
                error = "EVIDENCE_CREDENTIAL_PATTERN_BLOCKED"
            elif isinstance(exc, OSError):
                # Do not reveal paths, secret values or user information.
                error = "EVIDENCE_TEMP_STORAGE_IO_ERROR"
            else:
                error = "archive_build_failed"
            print("EVIDENCE_BACKUP_FAILURE " + json.dumps({"code": error}), flush=True)
            with self.lock:
                if self.job and self.job["id"] == job_id:
                    self.job.update(
                        phase="error", error=error,
                        completed_monotonic=time.monotonic(),
                    )
        finally:
            if acquired:
                HEAVY_WORK_LOCK.release()

    def start(self, state_dir, profile='legacy', owner_afterhours=False, allow_traffic_once=False):
        with self.lock:
            if self.job:
                duration = time.monotonic() - self.job.get("completed_monotonic", time.monotonic())
                if self.job.get('profile','legacy')!=profile:
                    if self.job['phase'] in ('building','downloading') or (self.job['phase']=='ready' and duration<READY_LIFETIME_SEC):
                        return {'phase':'blocked','error':'other_archive_in_progress'},429
                    self._discard()
                if self.job and (self.job["phase"] == "building" or self.job["phase"] == "downloading"):
                    return self._snapshot(), 202
                if self.job and self.job["phase"] == "ready" and duration < READY_LIFETIME_SEC:
                    return self._snapshot(), 200
                if self.job and self.job["phase"] == "error" and duration < 30:
                    return self._snapshot(), 503
                self._discard()
            owner_override = False
            if _backup_conflicts_with_us_stock_session():
                if not (profile == 'encrypted' and owner_afterhours is True and owner_afterhours_window()):
                    return {
                        "phase": "blocked", "error": "backup_deferred_equity_session",
                        "detail": "An existing PAPER trading session takes priority over optional large exports."
                    }, 429
                owner_override = True
            _raw_size, error = self._size_and_budget(state_dir,profile,allow_hard=allow_traffic_once is True)
            if error:
                code = 403 if error == "paper_only_required" else 429 if "budget" in error else 503
                return {"phase": "blocked", "error": error}, code
            if owner_override:
                error = manual_archive_health(state_dir)
                if error: return {"phase": "blocked", "error": error}, 429
                print("EVIDENCE_BACKUP_OWNER_AFTERHOURS_EXCEPTION", flush=True)
            job_id = secrets.token_urlsafe(18)
            self.job = {
                "id": job_id,
                "profile":profile,
                "owner_afterhours_override":owner_override,
                "allow_traffic_once":allow_traffic_once is True,
                "phase": "building",
                "started_utc": datetime.now(timezone.utc).isoformat(),
                "started_monotonic": time.monotonic(),
                "stage": "starting", "database": "", "database_pages_percent": None,
            }
            threading.Thread(target=self._build, args=(job_id, state_dir, profile),
                             name="one-time-evidence-export", daemon=True).start()
            return self._snapshot(), 202

    def status(self, profile='legacy'):
        with self.lock:
            if self.job and self.job.get('profile','legacy')!=profile:
                return {'phase':'idle'}
            if self.job and self.job["phase"] == "ready":
                age = time.monotonic() - self.job.get("completed_monotonic", 0)
                if age > READY_LIFETIME_SEC:
                    self._discard()
            return self._snapshot()

    def begin_download(self, state_dir, profile='legacy'):
        with self.lock:
            job = self.job
            if not job or job.get('profile','legacy')!=profile or job["phase"] != "ready":
                return None, "backup_not_ready"
            if _backup_conflicts_with_us_stock_session():
                if not (profile == 'encrypted' and job.get("owner_afterhours_override") is True and owner_afterhours_window()):
                    return None, "backup_deferred_equity_session"
            if job.get("owner_afterhours_override"):
                error = manual_archive_health(state_dir)
                if error: return None, error
            _raw_size, error = self._size_and_budget(state_dir,profile,transfer_bytes=int(job["size_bytes"])+454,allow_hard=bool(job.get('allow_traffic_once')))
            if error:
                return None, error
            self.sent_reserved_bytes += int(job["size_bytes"]) + 454
            job["phase"] = "downloading"
            handle = job["handle"]
            handle.seek(0)
            return {
                "handle": handle, "job_id": job["id"],
                "zip_sha256": job["zip_sha256"], "size_bytes": job["size_bytes"],
                "owner_afterhours_override":job.get("owner_afterhours_override",False),
            }, ""

    def finish_download(self, job_id):
        with self.lock:
            if self.job and self.job["id"] == job_id:
                self._discard()


BACKUP_JOBS = BackupJobManager()
