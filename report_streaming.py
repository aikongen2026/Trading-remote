"""Private, disk-backed working sets for read-only report generation.

The ZIP being a file is not enough: Python lists of journal rows and market
bars can exceed the web service's entire memory allowance. These working sets
retain one decoded row at a time, use bounded SQLite caches, and disappear on
success or failure. They never modify the live trading databases.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Mapping
from contextlib import closing,contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path


MAX_ROW_CHARACTERS = 2 * 1024 * 1024  # at most 8 MiB encoded UTF-8
_PROGRESS = ContextVar("report_progress",default=None)
_DEADLINE = ContextVar("report_deadline", default=None)


@contextmanager
def progress_reporting(callback):
    """Only the current report worker receives bounded aggregate progress."""
    token=_PROGRESS.set(callback)
    try:
        yield
    finally:
        _PROGRESS.reset(token)


@contextmanager
def report_deadline(deadline):
    """Cooperative deadline scoped to one report, not the trading engine."""
    token = _DEADLINE.set(deadline)
    try:
        yield
        check_report_deadline()
    except sqlite3.Error:
        check_report_deadline()
        raise
    finally:
        _DEADLINE.reset(token)


def check_report_deadline():
    deadline = _DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise RuntimeError("REPORT_BUILD_TIMEOUT")


def _install_deadline(db):
    deadline = _DEADLINE.get()
    if deadline is not None:
        # SQLite interrupts its own statement; the worker still owns all
        # resources and the heavy-work lock until normal exception cleanup.
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10000)


def decoded(raw):
    if len(raw) > MAX_ROW_CHARACTERS:
        raise RuntimeError("REPORT_ROW_TOO_LARGE")
    return json.loads(raw)


def timestamp(value):
    try:
        if isinstance(value, (int, float)):
            return float(value)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def finite(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


class DiskRows:
    """Repeatable JSON row iterator with indexed, non-materializing queries."""

    def __init__(self, store, name, where="1", params=(), order="seq", limit=None, transform=None):
        self.store, self.name = store, name
        self.where, self.params = where, tuple(params)
        self.order, self.limit, self.transform = order, limit, transform

    def _select(self, columns="payload"):
        sql = f"SELECT {columns} FROM report_rows WHERE collection=? AND ({self.where})"
        if self.order:
            sql += " ORDER BY " + self.order
        if self.limit is not None:
            sql += " LIMIT " + str(int(self.limit))
        return sql, (self.name, *self.params)

    def __iter__(self):
        # A covering order/time index lets SQLite stream payloads directly.
        # Only use the narrow ID sorter when the query plan requires temporary
        # sorting; otherwise avoid hundreds of thousands of Python SQL calls.
        direct_sql, direct_params = self._select("payload")
        plan = self.store.db.execute("EXPLAIN QUERY PLAN " + direct_sql, direct_params).fetchall()
        if plan and not any("TEMP B-TREE" in str(row[-1]).upper() for row in plan):
            cursor = self.store.db.execute(direct_sql, direct_params)
            try:
                for index, (raw,) in enumerate(cursor):
                    if index % 1000 == 0:
                        self.store.check_resources()
                    row = decoded(raw)
                    yield self.transform(row) if self.transform else row
            finally:
                cursor.close()
            return
        # Preserve the memory-bounded narrow ID sort for arbitrary ordering.
        sql, params = self._select("seq")
        cursor = self.store.db.execute(sql, params)
        payload_cursor = self.store.db.cursor()
        try:
            for index, (seq,) in enumerate(cursor):
                if index % 1000 == 0:
                    self.store.check_resources()
                raw = payload_cursor.execute("SELECT payload FROM report_rows WHERE seq=?", (seq,)).fetchone()[0]
                row = decoded(raw)
                yield self.transform(row) if self.transform else row
        finally:
            payload_cursor.close()
            cursor.close()

    def __len__(self):
        if self.limit is None:
            return self.store.db.execute(f"SELECT COUNT(*) FROM report_rows WHERE collection=? AND ({self.where})",
                                         (self.name, *self.params)).fetchone()[0]
        sql, params = self._select("1")
        return self.store.db.execute("SELECT COUNT(*) FROM (" + sql + ")", params).fetchone()[0]

    def select(self, where="1", params=(), *, order=None, limit=None):
        return DiskRows(self.store, self.name, f"({self.where}) AND ({where})",
                        (*self.params, *params), order or self.order, limit, self.transform)

    def converted(self, transform):
        return DiskRows(self.store, self.name, self.where, self.params,
                        self.order, self.limit, transform)

    def first(self, default=None):
        return next(iter(self.select(limit=1)), default)

    def first_order_event(self, kind, order_id, client_order_id, *, latest_sequence=False):
        """Find an exact ID via narrow indexes, retaining existing filters/order."""
        order = "seq DESC" if latest_sequence else "stamp,seq"
        queries, params = [], []
        for column, index, value in (
            ("order_id", "report_order", order_id),
            ("client_order_id", "report_client_order", client_order_id),
        ):
            if value is None or value == "":
                continue
            queries.append(
                "SELECT seq,stamp FROM (SELECT seq,stamp FROM report_rows INDEXED BY "
                + index + f" WHERE collection=? AND ({self.where}) AND event_kind=? AND {column}=?"
                + f" ORDER BY {order} LIMIT 1)"
            )
            params.extend((self.name, *self.params, kind, value))
        if not queries:
            return None
        check_report_deadline()
        found = self.store.db.execute(
            "SELECT seq FROM (" + " UNION ALL ".join(queries) + f") ORDER BY {order} LIMIT 1",
            params).fetchone()
        if found is None:
            return None
        raw = self.store.db.execute("SELECT payload FROM report_rows WHERE seq=?", found).fetchone()[0]
        row = decoded(raw)
        return self.transform(row) if self.transform else row

    def distinct(self, column):
        # Column names are internal constants, never user input.
        sql = f"SELECT DISTINCT {column} FROM report_rows WHERE collection=? AND ({self.where}) ORDER BY {column}"
        return [r[0] for r in self.store.db.execute(sql, (self.name, *self.params))]

    def bounds(self):
        return self.store.db.execute(
            f"SELECT MIN(stamp),MAX(stamp) FROM report_rows WHERE collection=? AND ({self.where})",
            (self.name, *self.params)).fetchone()

    def append(self, row, *, identity=None, replace=False):
        return self.store.append(self.name, row, identity=identity, replace=replace)


class BarGroups(Mapping):
    """JSON object of symbol -> streaming bar rows."""

    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        yield from self.rows.distinct("symbol")

    def __len__(self):
        return len(self.rows.distinct("symbol"))

    def __getitem__(self, symbol):
        rows = self.rows.select("symbol=?", (symbol,), order="stamp,seq")
        if not rows:
            raise KeyError(symbol)
        return rows


class OrderMap(Mapping):
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        yield from self.rows.distinct("identity")

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, identity):
        row = self.rows.select("identity=?", (str(identity),)).first()
        if row is None:
            raise KeyError(identity)
        return row


class FieldCounts(Mapping):
    """JSON object of counts; even many distinct action strings stay on disk."""

    def __init__(self, rows, path):
        self.rows, self.path = rows, path

    def items(self):
        rows = self.rows
        sql = ("SELECT CAST(json_extract(payload,?) AS TEXT),COUNT(*) FROM report_rows "
               f"WHERE collection=? AND ({rows.where}) AND json_extract(payload,?) IS NOT NULL "
               "GROUP BY CAST(json_extract(payload,?) AS TEXT)")
        yield from rows.store.db.execute(sql, (self.path, rows.name, *rows.params, self.path, self.path))

    def __iter__(self):
        for key, _ in self.items():
            yield key

    def __len__(self):
        return sum(1 for _ in self.items())

    def __getitem__(self, key):
        for label, count in self.items():
            if label == key:
                return count
        raise KeyError(key)


class ReportStore:
    """Per-export SQLite spool; 512 KiB page cache, narrow ID sorting, no mmap."""

    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="trading-report-")
        self.db = sqlite3.connect(str(Path(self.directory.name) / "working.sqlite"), cached_statements=24)
        self.db.execute("PRAGMA journal_mode=OFF")
        self.db.execute("PRAGMA synchronous=OFF")
        self.db.execute("PRAGMA cache_size=-512")
        self.db.execute("PRAGMA cache_spill=ON")
        self.db.execute("PRAGMA threads=0")
        self.db.execute("PRAGMA temp_store=FILE")
        self.db.execute("PRAGMA mmap_size=0")
        self.db.execute("""CREATE TABLE report_rows(
            seq INTEGER PRIMARY KEY,collection TEXT,identity TEXT,stamp REAL,
            symbol TEXT,event_kind TEXT,order_id TEXT,client_order_id TEXT,
            model TEXT,pnl REAL,hold REAL,version TEXT,exit_type TEXT,payload TEXT,
            UNIQUE(collection,identity))""")
        self.db.execute("CREATE INDEX report_time ON report_rows(collection,stamp,seq)")
        self.db.execute("CREATE INDEX report_row_order ON report_rows(collection,seq)")
        self.db.execute("CREATE INDEX report_symbol_time ON report_rows(collection,symbol,stamp,seq)")
        self.db.execute("CREATE INDEX report_order ON report_rows(collection,event_kind,order_id)")
        self.db.execute("CREATE INDEX report_client_order ON report_rows(collection,event_kind,client_order_id)")
        self.db.execute("CREATE TABLE fifo_lots(seq INTEGER PRIMARY KEY,symbol TEXT,qty REAL,price REAL,ts TEXT,order_id TEXT)")
        self.db.execute("CREATE INDEX fifo_symbol ON fifo_lots(symbol,seq)")
        self.db.execute("CREATE TABLE fill_ids(identity TEXT PRIMARY KEY)")
        self.inserted = 0
        self.stage_name = 'PREPARING'
        self.progress = _PROGRESS.get()
        _install_deadline(self.db)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        try:
            self.db.close()
        finally:
            self.directory.cleanup()

    def stage(self,name):
        self.stage_name=name
        self._notify_progress()

    def _notify_progress(self):
        check_report_deadline()
        if self.progress is not None:
            self.progress(self.stage_name,self.inserted)

    def check_resources(self):
        check_report_deadline()
        # Jobs fail cleanly before exhausting the shared service. No partial
        # archive is published by the caller when this raises.
        try:
            from memory_runtime import export_memory_status
        except ModuleNotFoundError as exc:
            if exc.name != "memory_runtime":
                raise
        else:
            status = export_memory_status(reserve_mb=64)
            if not status.get("allowed"):
                reason = status.get("error") or "REPORT_MEMORY_PRESSURE"
                raise RuntimeError(reason if reason.startswith(("REPORT_", "MEMORY_STATUS_UNAVAILABLE")) else "REPORT_MEMORY_PRESSURE")
        if shutil.disk_usage(self.directory.name).free < 64 * 1024 * 1024:
            raise RuntimeError("REPORT_TEMPORARY_SPACE_LOW")
        self._notify_progress()

    def rows(self, name):
        return DiskRows(self, name)

    def add(self, name, rows):
        result = self.rows(name)
        for row in rows:
            result.append(row)
        self.db.commit()
        self._notify_progress()
        return result

    def append(self, name, row, *, identity=None, replace=False):
        check_report_deadline()
        raw = json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=str)
        if len(raw) > MAX_ROW_CHARACTERS:
            raise RuntimeError("REPORT_ROW_TOO_LARGE")
        event_data = row.get("data") if isinstance(row.get("data"), dict) else {}
        stamp = timestamp(row.get("ts") or row.get("transaction_time") or row.get("submitted_at")
                          or row.get("created_at") or row.get("date") or row.get("t")
                          or row.get("timestamp") or row.get("exit_time"))
        values = (name, identity, stamp, str(row.get("symbol") or "").upper(),
                  row.get("event_type") or row.get("kind") or row.get("activity_type") or row.get("type"),
                  row.get("order_id") or event_data.get("order_id"),
                  row.get("client_order_id") or event_data.get("client_order_id"),
                  row.get("model"), finite(row.get("gross_pnl_usd")), finite(row.get("hold_sec")),
                  row.get("entry_version_tag") or "untagged", row.get("exit_type") or "unknown", raw)
        verb = "REPLACE" if replace else "IGNORE"
        cursor = self.db.execute(f"""INSERT OR {verb} INTO report_rows(
            collection,identity,stamp,symbol,event_kind,order_id,client_order_id,
            model,pnl,hold,version,exit_type,payload) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""", values)
        self.inserted += 1
        if self.inserted % 1000 == 0:
            self.db.commit()
            self.check_resources()
        return bool(cursor.rowcount)


def readonly_database(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5, cached_statements=16)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA cache_size=-512")
    db.execute("PRAGMA threads=0")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA mmap_size=0")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
    _install_deadline(db)
    return db


def guard_source_columns(db, table, columns, where="1", params=()):
    """Reject oversized cells before returning their contents to Python.

    octet_length reads the SQLite record's byte-length metadata. The fallback
    supports older local SQLite versions; SQLITE_LIMIT_LENGTH still bounds an
    individual record before SQLite can return it.
    """
    function = "octet_length" if sqlite3.sqlite_version_info >= (3, 43, 0) else "length"
    quoted = ['"' + str(column).replace('"', '""') + '"' for column in columns]
    if not quoted:
        return
    checks = " OR ".join(f"{function}({column})>?" for column in quoted)
    try:
        found = db.execute(f"SELECT 1 FROM {table} WHERE ({where}) AND ({checks}) LIMIT 1",
                           (*params, *([MAX_ROW_CHARACTERS] * len(quoted)))).fetchone()
    except sqlite3.DataError as exc:
        raise RuntimeError("REPORT_ROW_TOO_LARGE") from exc
    if found:
        raise RuntimeError("REPORT_ROW_TOO_LARGE")


def journal_rows(state, table, since, until, errors):
    path = Path(state) / "learning_v3.sqlite"
    if not path.exists():
        return
    try:
        with closing(readonly_database(path)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return
            columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
            guard_source_columns(db, table, columns,
                                 "julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)", (since, until))
            for row in db.execute(
                    f"SELECT * FROM {table} WHERE julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)",
                    (since, until)):
                yield dict(row)
    except sqlite3.DataError as exc:
        raise RuntimeError("REPORT_ROW_TOO_LARGE") from exc
    except (sqlite3.Error, ValueError, TypeError) as exc:
        check_report_deadline()
        errors.append(f"{table}: {type(exc).__name__}: {str(exc)[:200]}")


def runtime_evidence(store, state, start, end):
    errors = []
    events, bars = store.rows("runtime_events"), store.rows("local_bars")
    result = {"events": events, "bars": BarGroups(bars), "errors": errors}
    path = Path(state) / "runtime_audit.sqlite"
    if not path.exists():
        errors.append("runtime_audit.sqlite missing")
        return result
    for table in ("events", "bars"):
        try:
            with closing(readonly_database(path)) as db:
                guard_source_columns(db, table, ["payload"],
                                     "julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)", (start, end))
                if table == "events":
                    query = "SELECT ts,kind,symbol,payload FROM events WHERE julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?) ORDER BY id"
                    for ts, kind, symbol, raw in db.execute(query, (start, end)):
                        events.append({"ts": ts, "kind": kind, "symbol": symbol, "data": decoded(raw)})
                else:
                    query = "SELECT symbol,ts,feed,payload FROM bars WHERE julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)"
                    for symbol, ts, feed, raw in db.execute(query, (start, end)):
                        row = decoded(raw)
                        row.update(symbol=symbol, audit_feed=feed)
                        row.setdefault("t", ts)
                        bars.append(row)
        except sqlite3.DataError as exc:
            raise RuntimeError("REPORT_ROW_TOO_LARGE") from exc
        except (sqlite3.Error, ValueError, TypeError) as exc:
            check_report_deadline()
            errors.append(f"{table}: {type(exc).__name__}: {str(exc)[:200]}")
    store.db.commit()
    return result


def broker_evidence(store, state, start, end):
    events, activities = store.rows("archive_events"), store.rows("archive_activities")
    result = {"trade_updates": events, "activities": activities}
    path = Path(state) / "broker_history.sqlite"
    if not path.exists():
        result["warning"] = "Broker archive not yet available"
        return result
    lo, hi = timestamp(start), timestamp(end)
    try:
        with closing(readonly_database(path)) as db:
            guard_source_columns(db, "trade_events", ["payload"],
                                 "julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)", (start, end))
            for (raw,) in db.execute("SELECT payload FROM trade_events WHERE julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?)", (start, end)):
                events.append(decoded(raw))
            guard_source_columns(db, "activities", ["payload"])
            for (raw,) in db.execute("SELECT payload FROM activities"):
                row = decoded(raw)
                at = timestamp(row.get("transaction_time") or row.get("created_at") or row.get("date"))
                if at is not None and lo <= at <= hi:
                    activities.append(row)
    except sqlite3.DataError as exc:
        raise RuntimeError("REPORT_ROW_TOO_LARGE") from exc
    except (sqlite3.Error, ValueError, TypeError) as exc:
        check_report_deadline()
        result["warning"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    store.db.commit()
    return result
