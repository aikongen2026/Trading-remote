"""Create complete, consistent PAPER evidence archives without using Render's disk.

Only the allowlisted evidence SQLite databases are included. Secrets, OAuth tokens,
control.json, order intents and trade plans are deliberately excluded. Temporary
snapshots and the archive reside on the container's ephemeral /tmp, not /var/data,
except for the verified expanded encrypted profile: its large learning snapshot can
exceed the platform's bounded /tmp, so that profile uses a disposable work area
beside the state directory on the same verified persistent mount (never inside it,
never the source files), with the existing physical reserve kept free.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import time
import tempfile
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from state_storage import FILES

# Live evidence journals can grow far beyond the 64MB limit used for
# small PostgreSQL checkpoints. Keep this export independent of that limit.
EVIDENCE_FILES = tuple(dict.fromkeys((*FILES, "alpaca_edge_v49.sqlite")))
OPTIONAL_EVIDENCE_FILES = ('market_discovery.sqlite',)
# Keep compatibility with installed legacy ZIP validators.
EXTENDED_EVIDENCE_FILES = ('research_archive.sqlite',)
MAX_EVIDENCE_DB_BYTES = 768 * 1024 * 1024
MAX_EXPANDED_DB_BYTES = 2 * 1024**3
# Extended encrypted learning snapshots may exceed the compressed envelope
# limit. Bound only that raw member on the verified existing expanded mount.
MAX_EXPANDED_LEARNING_DB_BYTES = 5 * 1024**3
# Keep the installed legacy ZIP contract; encrypted relay has a 2 GiB
# envelope limit. Never assume an expanded disk from a path alone.
MAX_ARCHIVE_BYTES = (len(EVIDENCE_FILES) + len(OPTIONAL_EVIDENCE_FILES)) * MAX_EVIDENCE_DB_BYTES + 8 * 1024 * 1024
MAX_EXTENDED_ZIP_BYTES = 2 * 1024**3 - 454


# Disposable work area beside STATE_DIR on the verified expanded mount. It is
# outside the state inventory, holds only temporary copies, and is never used
# for legacy/unverified profiles or downloads.
WORK_AREA_NAME = '.tradingbot-archive-work'
WORK_PREFIX = 'tradingbot-evidence-'
WORK_RESERVE_BYTES = 512 * 1024**2
STALE_WORK_SECONDS = 3600


def archive_work_parent(root, base_db_limit):
    """Persistent same-device work parent for the expanded profile, else None."""
    if base_db_limit != MAX_EXPANDED_DB_BYTES:
        return None
    try:
        root = Path(root).resolve()
        parent = root.parent / WORK_AREA_NAME
        parent.mkdir(mode=0o700, exist_ok=True)
        if (parent.is_symlink() or not parent.is_dir() or not os.access(parent, os.W_OK)
                or os.stat(parent).st_dev != os.stat(root).st_dev):
            return None
        return parent
    except OSError:
        return None


def remove_stale_work(parent, now=None):
    """Remove only abandoned disposable snapshot folders left by a killed build."""
    now = time.time() if now is None else now
    removed = 0
    for entry in Path(parent).iterdir():
        try:
            if (entry.name.startswith(WORK_PREFIX) and entry.is_dir() and not entry.is_symlink()
                    and now - entry.stat().st_mtime > STALE_WORK_SECONDS):
                shutil.rmtree(entry)
                removed += 1
        except OSError:
            continue
    return removed


def work_space_report(parent):
    """Non-sensitive free-space facts for the archive work area and system temp."""
    report = {'location': 'persistent_work_area' if parent is not None else 'system_temp',
              'system_temp_free_bytes': None, 'work_free_bytes': None}
    try:
        report['system_temp_free_bytes'] = shutil.disk_usage(tempfile.gettempdir()).free
    except OSError:
        pass
    try:
        report['work_free_bytes'] = shutil.disk_usage(parent or tempfile.gettempdir()).free
    except OSError:
        pass
    return report


def evidence_db_limit(root, extended):
    if extended:
        from resource_policy import disk_budget
        if disk_budget(root,refresh=True).get('capacity_profile')=='EXPANDED_VERIFIED':
            return MAX_EXPANDED_DB_BYTES
    return MAX_EVIDENCE_DB_BYTES


class EvidenceArchiveError(Exception):
    pass


def _drop_read_cache(file, offset, length):
    """Best-effort Linux page-cache reclaim after a chunk has been processed.

    Failure never affects file bytes or archive correctness; the original
    evidence databases on the persistent Render disk are not modified.
    """
    try:
        if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
            os.posix_fadvise(file.fileno(), offset, length, os.POSIX_FADV_DONTNEED)
    except (OSError, ValueError):
        pass


def _file_hash(path, *, on_progress=None):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(block)
            offset = size
            size += len(block)
            if on_progress and size % (8 * 1024 * 1024) < len(block):
                on_progress(size)
            _drop_read_cache(src, offset, len(block))
    return digest.hexdigest(), size


def _bound_sqlite_cache(db):
    # Large sequential checks should not retain hundreds of MiB in SQLite's
    # private page cache or memory-map the entire evidence database.
    db.execute('PRAGMA cache_size=-4096')
    db.execute('PRAGMA mmap_size=0')
    db.execute('PRAGMA temp_store=FILE')


def _release_file_cache(path):
    with open(path, 'rb') as stream:
        _drop_read_cache(stream, 0, 0)


def make_archive(state_dir, *, on_progress=None, max_seconds=None, extended=False):
    """Return open temporary ZIP, sha256, manifest. Caller owns zip.close().

    Progress contains only allowlisted database names/stages and page counts;
    a hard time budget prevents an active SQLite writer from indefinitely
    restarting a large online backup. Original evidence remains untouched.
    """
    began = time.monotonic()
    def pulse(stage, name="", done=0, total=0):
        if max_seconds is not None and time.monotonic() - began >= max_seconds:
            raise EvidenceArchiveError("EVIDENCE_BUILD_TIMEOUT")
        if on_progress:
            on_progress(stage, name, int(done), int(total))
    def checked_integrity(connection, sql, name):
        # Keep the progress/health watchdog alive during long SQLite checks.
        failure = []
        def watchdog():
            try:
                pulse("integrity", name)
                return 0
            except EvidenceArchiveError as exc:
                failure.append(exc)
                return 1
        connection.set_progress_handler(watchdog, 50000)
        try:
            return connection.execute(sql).fetchone()
        except sqlite3.Error:
            if failure: raise failure[0]
            raise
        finally:
            connection.set_progress_handler(None, 0)
    if os.getenv("ALPACA_PAPER", "true").lower() not in ("true", "1", "yes", "on"):
        raise EvidenceArchiveError("PAPER_ONLY_REQUIRED")
    root = Path(state_dir)
    base_db_limit=evidence_db_limit(root,extended)
    zip_limit=MAX_EXTENDED_ZIP_BYTES if extended else MAX_ARCHIVE_BYTES
    work_parent = archive_work_parent(root, base_db_limit)
    work_reserve = WORK_RESERVE_BYTES if work_parent is not None else 0
    stale_removed = remove_stale_work(work_parent) if work_parent is not None else 0
    print('EVIDENCE_WORK_SPACE ' + json.dumps({**work_space_report(work_parent),
                                                'stale_work_removed': stale_removed,
                                                'reserve_bytes': work_reserve},
                                               sort_keys=True), flush=True)
    work_dir = str(work_parent) if work_parent is not None else None
    archive = tempfile.TemporaryFile(mode="w+b", dir=work_dir)
    try:
        with tempfile.TemporaryDirectory(prefix=WORK_PREFIX, dir=work_dir) as work:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=2, allowZip64=True) as output:
                items = []
                redaction_summary = {}
                optional = OPTIONAL_EVIDENCE_FILES + (EXTENDED_EVIDENCE_FILES if extended else ())
                names = EVIDENCE_FILES + tuple(name for name in optional if (root / name).is_file())
                for name in names:
                    pulse("snapshot", name, 0, 0)
                    source = root / name
                    if not source.is_file():
                        raise EvidenceArchiveError("EVIDENCE_DATABASE_MISSING")
                    source_size=source.stat().st_size
                    expanded_learning = (extended and name == 'learning_v3.sqlite'
                                         and base_db_limit == MAX_EXPANDED_DB_BYTES)
                    db_limit = MAX_EXPANDED_LEARNING_DB_BYTES if expanded_learning else base_db_limit
                    if source_size > db_limit:
                        raise EvidenceArchiveError("EVIDENCE_DATABASE_TOO_LARGE")
                    # Reserve actual temporary working space, including an
                    # expanding online snapshot. No persistent source deletion.
                    temporary_headroom = max(0, shutil.disk_usage(work).free - 64*1024**2 - work_reserve)
                    if expanded_learning:
                        # For sizes above the previous boundary, keep a fifth of
                        # the work space for the compressed ZIP. A clean rescan
                        # after the in-place scrub avoids a second full copy; if
                        # compaction is still required and space is short, the
                        # build stops with EVIDENCE_COMPACTION_DISK_LOW.
                        temporary_headroom = max(min(base_db_limit, temporary_headroom),
                                                 (temporary_headroom * 4) // 5)
                    working_limit = min(db_limit, temporary_headroom)
                    if source_size > working_limit:
                        raise EvidenceArchiveError("EVIDENCE_SNAPSHOT_DISK_LOW")
                    temp_db = Path(work) / name
                    # The learning database is multi-GB. A full integrity_check
                    # before the credential scan and a quick_check after the
                    # scrub together exceeded the build budget, so it gets ONE
                    # quick_check on the final disposable copy (after any scrub)
                    # before hashing. Other databases keep the full check.
                    defer_check = name == 'learning_v3.sqlite'
                    verified = not defer_check
                    try:
                        uri = "file:" + quote(source.resolve().as_posix(), safe="/") + "?mode=ro"
                        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as src:
                            _bound_sqlite_cache(src)
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as dst:
                                _bound_sqlite_cache(dst)
                                page_size=src.execute("PRAGMA page_size").fetchone()[0]
                                def on_pages(status, remaining, total):
                                    if total*page_size>working_limit:
                                        raise EvidenceArchiveError("EVIDENCE_SNAPSHOT_DISK_LOW")
                                    pulse("snapshot", name, max(0, total - remaining), total)
                                src.backup(dst, pages=256, sleep=0.02, progress=on_pages)
                        if temp_db.stat().st_size > db_limit:
                            raise EvidenceArchiveError("EVIDENCE_DATABASE_TOO_LARGE")
                        if not defer_check:
                            pulse("integrity", name)
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as check:
                                _bound_sqlite_cache(check)
                                integrity = checked_integrity(check, "PRAGMA integrity_check", name)
                                if not integrity or integrity[0] != "ok":
                                    raise EvidenceArchiveError("EVIDENCE_DATABASE_INVALID")
                    except sqlite3.Error as exc:
                        raise EvidenceArchiveError("EVIDENCE_SNAPSHOT_FAILED") from exc
                    _release_file_cache(temp_db)
                    pulse("credential_check", name)
                    from archive_safety import verify_no_credentials, credential_location
                    def checked_scan(path):
                        total = path.stat().st_size
                        verify_no_credentials(path, on_progress=lambda done: pulse(
                            "credential_check", name, done, total))
                    try:
                        checked_scan(temp_db)
                    except ValueError as exc:
                        if str(exc) != "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED":
                            raise
                        # A known structured learning-context field can contain
                        # credential-shaped metadata. Sanitize ONLY the disposable
                        # copy; never interpret it as a byte-exact restore.
                        if name == 'learning_v3.sqlite':
                            from history_archive_safety import scrub_learning_copy
                            clean = scrub_learning_copy(temp_db, lambda: pulse('credential_check', name))
                            if clean['redacted_values']:
                                redaction_summary[name] = clean
                        elif name == 'alpaca_edge_v49.sqlite':
                            from history_archive_safety import scrub_news_copy
                            clean = scrub_news_copy(temp_db, lambda: pulse('credential_check', name))
                            if clean['redacted_values']:
                                redaction_summary[name] = clean
                        # The scrub runs with secure_delete, so replaced values
                        # are overwritten in place. If the complete raw file now
                        # passes the same credential scan, a full disposable
                        # VACUUM copy (another database-sized file) is not
                        # needed. Otherwise fall back to compaction unchanged.
                        needs_compaction = True
                        if name == 'learning_v3.sqlite':
                            pulse("integrity", name)
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as check:
                                _bound_sqlite_cache(check)
                                if checked_integrity(check, "PRAGMA quick_check", name) != ("ok",):
                                    raise EvidenceArchiveError("EVIDENCE_DATABASE_INVALID")
                            verified = True
                            _release_file_cache(temp_db)
                            try:
                                checked_scan(temp_db)
                                needs_compaction = False
                            except ValueError as rescan:
                                if str(rescan) != "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED":
                                    raise
                        if needs_compaction:
                            # Raw SQLite pages can retain bytes of deleted records.
                            # VACUUM INTO rewrites *only a temporary snapshot* to
                            # eliminate non-live remnants while retaining SQL rows.
                            # A pattern in a LIVE SQL row must still block export.
                            pulse("compact", name)
                            compact = Path(work) / (name + ".compacted")
                            required = max(64 * 1024 * 1024, temp_db.stat().st_size + 64 * 1024 * 1024) + work_reserve
                            if shutil.disk_usage(work).free < required:
                                raise EvidenceArchiveError("EVIDENCE_COMPACTION_DISK_LOW")
                            interrupted = []
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as compactor:
                                _bound_sqlite_cache(compactor)
                                def vacuum_watchdog():
                                    try:
                                        pulse("compact", name)
                                    except EvidenceArchiveError as exc:
                                        interrupted.append(exc)
                                        return 1
                                    return 0
                                compactor.set_progress_handler(vacuum_watchdog, 50000)
                                try:
                                    compactor.execute("VACUUM INTO ?", (str(compact),))
                                except sqlite3.OperationalError as sql_error:
                                    if interrupted:
                                        raise interrupted[0] from sql_error
                                    raise EvidenceArchiveError("EVIDENCE_COMPACTION_FAILED") from sql_error
                                finally:
                                    compactor.set_progress_handler(None, 0)
                            pulse("integrity", name)
                            with closing(sqlite3.connect(str(compact), timeout=15)) as check:
                                _bound_sqlite_cache(check)
                                if checked_integrity(check, "PRAGMA quick_check", name) != ("ok",):
                                    raise EvidenceArchiveError("EVIDENCE_COMPACTION_INVALID")
                            _release_file_cache(compact)
                            try:
                                checked_scan(compact)
                            except ValueError as actual:
                                if str(actual) == "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED":
                                    print('EVIDENCE_CREDENTIAL_DIAGNOSTIC ' + json.dumps({
                                        'database': name, **credential_location(compact, actual)
                                    }, sort_keys=True), flush=True)
                                    raise EvidenceArchiveError("EVIDENCE_CREDENTIAL_PATTERN_BLOCKED") from actual
                                raise
                            os.replace(compact, temp_db)
                            verified = True
                            pulse("credential_check", name, temp_db.stat().st_size, temp_db.stat().st_size)
                    if not verified:
                        pulse("integrity", name)
                        try:
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as check:
                                _bound_sqlite_cache(check)
                                if checked_integrity(check, "PRAGMA quick_check", name) != ("ok",):
                                    raise EvidenceArchiveError("EVIDENCE_DATABASE_INVALID")
                        except sqlite3.Error as exc:
                            raise EvidenceArchiveError("EVIDENCE_SNAPSHOT_FAILED") from exc
                        _release_file_cache(temp_db)
                    pulse("hashing", name)
                    digest, size = _file_hash(temp_db, on_progress=lambda done: pulse(
                        "hashing", name, done, temp_db.stat().st_size))
                    pulse("compressing", name)
                    with open(temp_db, "rb") as src, output.open(name, "w", force_zip64=True) as dst:
                        offset = 0
                        total = size
                        for chunk in iter(lambda: src.read(1024 * 1024), b""):
                            dst.write(chunk)
                            if archive.tell()>zip_limit:
                                raise EvidenceArchiveError("EVIDENCE_ARCHIVE_TOO_LARGE")
                            length = len(chunk)
                            _drop_read_cache(src, offset, length)
                            offset += length
                            if offset % (8 * 1024 * 1024) < length or offset >= total:
                                pulse("compressing", name, offset, total)
                    temp_db.unlink()
                    pulse("completed", name)
                    items.append({"name": name, "sha256": digest, "bytes": size})
                supplemental,excluded=[],[]
                if extended:
                    from extended_evidence import add_supplemental
                    supplemental,excluded=add_supplemental(root,output,work,pulse)
                manifest = {
                    "format": "tradingbot-paper-evidence-v2" if extended else "tradingbot-paper-evidence-v1",
                    "created_utc": datetime.now(timezone.utc).isoformat(),
                    "mode": "PAPER",
                    "files": items,
                    "credential_redactions": redaction_summary,
                    "exact_logical_restore": not bool(redaction_summary),
                    "retention_deletion_authorized": False,
                    "note": "Evidence databases only. Credential-shaped values in allowlisted context fields may be redacted on the copy; never treat a redacted archive as an exact original or authorize deletion."
                }
                if extended:
                    manifest.update(supplemental_files=supplemental,supplemental_excluded=excluded,
                                    exact_logical_restore=not bool(redaction_summary or excluded))
                output.writestr("manifest.json", json.dumps(
                    manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        archive.seek(0, os.SEEK_END)
        if archive.tell() > zip_limit:
            raise EvidenceArchiveError("EVIDENCE_ARCHIVE_TOO_LARGE")
        archive.seek(0)
        pulse("archive_hash")
        digest = hashlib.sha256()
        offset = 0
        for chunk in iter(lambda: archive.read(1024 * 1024), b""):
            digest.update(chunk)
            _drop_read_cache(archive, offset, len(chunk))
            offset += len(chunk)
            pulse('archive_hash')
        archive.seek(0)
        return archive, digest.hexdigest(), manifest
    except Exception:
        archive.close()
        raise
