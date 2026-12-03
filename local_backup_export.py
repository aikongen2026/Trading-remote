"""Create complete, consistent PAPER evidence archives without using Render's disk.

Only the allowlisted evidence SQLite databases are included. Secrets, OAuth tokens,
control.json, order intents and trade plans are deliberately excluded. Temporary
snapshots and the archive reside on the container's ephemeral /tmp, not /var/data.
"""
from __future__ import annotations

import hashlib
import json
import os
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
MAX_EVIDENCE_DB_BYTES = 768 * 1024 * 1024
MAX_ARCHIVE_BYTES = (len(EVIDENCE_FILES) + len(OPTIONAL_EVIDENCE_FILES)) * MAX_EVIDENCE_DB_BYTES + 8 * 1024 * 1024


class EvidenceArchiveError(Exception):
    pass


def _file_hash(path):
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as src:
        for block in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def make_archive(state_dir, *, on_progress=None, max_seconds=None):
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
    if os.getenv("ALPACA_PAPER", "true").lower() not in ("true", "1", "yes", "on"):
        raise EvidenceArchiveError("PAPER_ONLY_REQUIRED")
    root = Path(state_dir)
    archive = tempfile.TemporaryFile(mode="w+b")
    try:
        with tempfile.TemporaryDirectory(prefix="tradingbot-evidence-") as work:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=2, allowZip64=True) as output:
                items = []
                names = EVIDENCE_FILES + tuple(name for name in OPTIONAL_EVIDENCE_FILES if (root / name).is_file())
                for name in names:
                    pulse("snapshot", name, 0, 0)
                    source = root / name
                    if not source.is_file():
                        raise EvidenceArchiveError("EVIDENCE_DATABASE_MISSING")
                    if source.stat().st_size > MAX_EVIDENCE_DB_BYTES:
                        raise EvidenceArchiveError("EVIDENCE_DATABASE_TOO_LARGE")
                    temp_db = Path(work) / name
                    try:
                        uri = "file:" + quote(source.resolve().as_posix(), safe="/") + "?mode=ro"
                        with closing(sqlite3.connect(uri, uri=True, timeout=15)) as src:
                            with closing(sqlite3.connect(str(temp_db), timeout=15)) as dst:
                                def on_pages(status, remaining, total):
                                    pulse("snapshot", name, max(0, total - remaining), total)
                                src.backup(dst, pages=256, sleep=0.02, progress=on_pages)
                        pulse("integrity", name)
                        if temp_db.stat().st_size > MAX_EVIDENCE_DB_BYTES:
                            raise EvidenceArchiveError("EVIDENCE_DATABASE_TOO_LARGE")
                        with closing(sqlite3.connect(str(temp_db), timeout=15)) as check:
                            integrity = check.execute("PRAGMA integrity_check").fetchone()
                            if not integrity or integrity[0] != "ok":
                                raise EvidenceArchiveError("EVIDENCE_DATABASE_INVALID")
                    except sqlite3.Error as exc:
                        raise EvidenceArchiveError("EVIDENCE_SNAPSHOT_FAILED") from exc
                    pulse("credential_check", name)
                    from archive_safety import verify_no_credentials
                    verify_no_credentials(temp_db)
                    pulse("hashing", name)
                    digest, size = _file_hash(temp_db)
                    pulse("compressing", name)
                    output.write(temp_db, arcname=name)
                    temp_db.unlink()
                    pulse("completed", name)
                    items.append({"name": name, "sha256": digest, "bytes": size})
                manifest = {
                    "format": "tradingbot-paper-evidence-v1",
                    "created_utc": datetime.now(timezone.utc).isoformat(),
                    "mode": "PAPER",
                    "files": items,
                    "note": "Only evidence databases. Never restore order intents automatically."
                }
                output.writestr("manifest.json", json.dumps(
                    manifest, ensure_ascii=False, indent=2).encode("utf-8"))
        archive.seek(0, os.SEEK_END)
        if archive.tell() > MAX_ARCHIVE_BYTES:
            raise EvidenceArchiveError("EVIDENCE_ARCHIVE_TOO_LARGE")
        archive.seek(0)
        pulse("archive_hash")
        digest = hashlib.sha256()
        for chunk in iter(lambda: archive.read(1024 * 1024), b""):
            digest.update(chunk)
        archive.seek(0)
        return archive, digest.hexdigest(), manifest
    except Exception:
        archive.close()
        raise
