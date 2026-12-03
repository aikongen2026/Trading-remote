"""Read-only, bounded state volume inventory; never reads data or credentials."""
from __future__ import annotations
import os
import sqlite3
from contextlib import closing
from pathlib import Path

MAX_FILES = 20000
SAFE_EXTENSIONS = (".sqlite", ".sqlite-wal", ".sqlite-shm", ".db",
                   ".jsonl", ".jsonl.gz", ".sqlite-journal", ".gz")


def state_file_inventory(root, *, max_files=MAX_FILES):
    """Return sizes, not file contents; hide token/config filenames entirely.

    Walk only the state root and at most two directory levels. No symlink
    traversal. Does not modify evidence or clear retention.
    """
    root = Path(root)
    totals = {"databases": 0, "archives": 0, "snapshots": 0, "journals": 0, "other": 0}
    largest = []
    counted = 0
    limit = max(1, min(MAX_FILES, int(max_files)))
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False):
        relative = Path(directory).relative_to(root)
        depth = len(relative.parts) if relative != Path(".") else 0
        dirs[:] = [] if depth >= 2 else sorted(
            d for d in dirs if not (Path(directory) / d).is_symlink())[:100]
        for filename in files:
            if counted >= limit:
                break
            entry = Path(directory) / filename
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                size = entry.stat().st_size
            except OSError:
                continue
            counted += 1
            if filename.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal", ".db")):
                kind = "databases"
            elif relative.parts and "archive" in relative.parts[0].lower() and filename.endswith(".gz"):
                kind = "archives"
            elif relative.parts and "snapshot" in relative.parts[0].lower() and filename.endswith(".gz"):
                kind = "snapshots"
            elif filename.endswith((".jsonl", ".jsonl.gz")):
                kind = "journals"
            else:
                kind = "other"
            totals[kind] += size
            # Name only known data files, never token/config/credential files.
            if filename.endswith(SAFE_EXTENSIONS) and (
                filename.endswith((".sqlite", ".sqlite-wal", ".db")) or kind in {"archives", "snapshots"}):
                largest.append((size, filename if len(filename) <= 90 else filename[:90]))
                largest.sort(reverse=True)
                del largest[8:]
        if counted >= limit:
            break
    return {
        "files_inspected": counted,
        "partial": counted >= limit,
        "category_mb": {key: round(value / 1048576, 2) for key, value in totals.items()},
        "largest_storage_files": [{"name": name, "mb": round(size / 1048576, 2)} for size, name in largest],
        "read_only": True,
    }


def learning_sqlite_pages(root):
    """Constant-time, read-only metadata. Never inspect SQL rows or secrets."""
    path = Path(root) / "learning_v3.sqlite"
    if not path.is_file():
        return {"available": False}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            pages = int(db.execute("PRAGMA page_count").fetchone()[0])
            free = int(db.execute("PRAGMA freelist_count").fetchone()[0])
            size = int(db.execute("PRAGMA page_size").fetchone()[0])
            mode = int(db.execute("PRAGMA auto_vacuum").fetchone()[0])
        return {"available": True, "page_count": pages,
                "freelist_pages": free, "page_size": size,
                "auto_vacuum_mode": mode,
                "freelist_mb": round(free * size / 1048576, 2),
                "file_mb": round(pages * size / 1048576, 2),
                "read_only": True}
    except (sqlite3.Error, OSError, ValueError):
        return {"available": False, "reason": "SQLITE_READ_ONLY_QUERY_FAILED"}
