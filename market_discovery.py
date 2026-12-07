"""Bounded, PAPER-only US-equity discovery using the existing free IEX feed.

The rotating catalog is research, not a real-time consolidated screener. This
module never places an order. A small, stable roster is handed to the existing
engine, which must obtain fresh executable prices and apply every entry guard.
"""
from __future__ import annotations

import io
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status
from resource_policy import disk_budget

MIB = 1024 * 1024
MAX_ASSETS = 12000
MAX_ASSET_ITEMS = 40000
MAX_ASSET_BYTES = 12 * MIB
MAX_PENDING = 256
MAX_SELECTED = 25
MAX_NEW_SELECTED = 5
BATCH_SIZE = 100
SCAN_INTERVAL = 30
REBALANCE_INTERVAL = 900
RESEARCH_MAX_AGE = 3600
QUOTE_MAX_AGE = 60
OUTCOME_LAG = 300
DB_SOFT_BYTES = 4 * MIB
DB_MAX_BYTES = 6 * MIB
FILES_MAX_BYTES = 8 * MIB
EXCHANGES = frozenset({"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS", "NYSEARCA", "TXSE"})
SYMBOL = re.compile(r"[A-Z]{1,5}(?:\.[A-Z])?\Z")
NY = ZoneInfo("America/New_York")
ASSETS_URL = "https://paper-api.alpaca.markets/v2/assets"
SNAPSHOTS_URL = "https://data.alpaca.markets/v2/stocks/snapshots"


def numeric(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def epoch(value):
    try:
        if isinstance(value, str):
            at = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        else:
            at = numeric(value)
        return at if at is not None and 0 < at < 4102444800 else None
    except (ValueError, OverflowError, OSError):
        return None


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat() if value else None


def session_day(value):
    return datetime.fromtimestamp(value, NY).date()


class DiscoveryDeferred(RuntimeError):
    def __init__(self, reason, retry_after=60):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = max(30, min(3600, float(retry_after)))


class LimitedReader(io.RawIOBase):
    """Bound decompressed HTTP bytes and elapsed time before JSON assembly."""
    def __init__(self, raw, *, maximum=MAX_ASSET_BYTES, seconds=20):
        self.raw = raw
        self.maximum = maximum
        self.total = 0
        self.deadline = time.monotonic() + seconds

    def readable(self):
        return True

    def read(self, size=-1):
        if time.monotonic() > self.deadline:
            raise DiscoveryDeferred("catalog_timeout")
        size = min(65536, size if size >= 0 else 65536)
        data = self.raw.read(size)
        self.total += len(data)
        if self.total > self.maximum:
            raise DiscoveryDeferred("catalog_size_limit")
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)


def asset_record(raw):
    """Only provider-confirmed active/tradable major-exchange US equities.

    The assets endpoint does not reliably distinguish ETFs from common shares.
    Explicit warrant/unit/right/preferred and PTP/IPO flags are excluded, but
    the remaining rows are labelled US equity rather than invented taxonomy.
    """
    if not isinstance(raw, dict):
        return None
    symbol = str(raw.get("symbol") or "").upper()
    name = str(raw.get("name") or "").strip()[:160]
    exchange = str(raw.get("exchange") or "").upper()
    if not SYMBOL.fullmatch(symbol) or exchange not in EXCHANGES:
        return None
    if raw.get("status") != "active" or raw.get("tradable") is not True or raw.get("class", raw.get("asset_class")) != "us_equity":
        return None
    if re.search(r"\b(warrants?|rights?|units?|preferred|preference)\b", name, re.I):
        return None
    attributes = raw.get("attributes") if isinstance(raw.get("attributes"), list) else []
    if {str(value) for value in attributes} & {"ipo", "ptp_no_exception", "ptp_with_exception", "overnight_halted"}:
        return None
    return symbol, name, exchange


def snapshot_record(symbol, raw, now):
    raw = raw if isinstance(raw, dict) else {}
    quote = raw.get("latestQuote") if isinstance(raw.get("latestQuote"), dict) else {}
    daily = raw.get("dailyBar") if isinstance(raw.get("dailyBar"), dict) else {}
    previous = raw.get("prevDailyBar") if isinstance(raw.get("prevDailyBar"), dict) else {}
    bid, ask, quote_at = numeric(quote.get("bp")), numeric(quote.get("ap")), epoch(quote.get("t"))
    if quote_at is not None and quote_at > now + 2:
        quote_at = None  # A future timestamp is invalid, not a perpetually fresh quote.
    valid_quote = bool(bid and ask and 0 < bid <= ask and quote_at and -2 <= now - quote_at <= QUOTE_MAX_AGE)
    price = bid + (ask - bid) / 2 if bid and ask and quote_at and 0 < bid <= ask else None
    # A last-trade price may be much older than the current quote. Never attach
    # the quote's timestamp to that unrelated trade to make it appear fresh.
    source = "IEX_QUOTE_MID" if price is not None else "IEX_QUOTE_UNAVAILABLE"
    spread = numeric((ask - bid) / price * 10000) if bid and ask and price and 0 < bid <= ask else None
    daily_at, previous_at = epoch(daily.get("t")), epoch(previous.get("t"))
    valid_daily = bool(daily_at and quote_at and session_day(daily_at) == session_day(quote_at))
    volume = numeric(daily.get("v")) if valid_daily else None
    volume = volume if volume is not None and volume >= 0 else None
    vwap = numeric(daily.get("vw")) or numeric(daily.get("c"))
    dollar_volume = numeric(volume * vwap) if volume is not None and vwap and vwap > 0 else None
    prior = numeric(previous.get("c"))
    previous_valid = bool(previous_at and quote_at and 0 < (session_day(quote_at) - session_day(previous_at)).days <= 7)
    change = numeric((price / prior - 1) * 100) if price and prior and prior > 0 and previous_valid else None
    eligible = bool(valid_quote and price and 5 <= price <= 1500 and spread is not None and spread <= 35
                    and volume is not None and volume >= 1000 and dollar_volume is not None and dollar_volume >= 100000
                    and change is not None and -8 <= change <= 20)
    score = None
    if price and spread is not None and dollar_volume is not None and dollar_volume > 0 and change is not None:
        liquidity = max(0, min(40, (math.log10(dollar_volume) - 4) * 12))
        quality = max(0, 30 * (1 - spread / 40))
        momentum = max(0, min(20, change * 2))
        score = round(max(0, min(100, liquidity + quality + momentum + (10 if valid_quote else 0))), 2)
    return (symbol, now, quote_at, price, source, change, volume, dollar_volume, spread, score, int(eligible))


class MarketDiscovery:
    def __init__(self, state_dir, api_factory, budget_provider=None, budget_reserver=None,
                 status_provider=None, core_symbols_provider=None, enabled_provider=None,
                 memory_provider=None, disk_provider=None, budget_rate_limited=None):
        self.root = Path(state_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "market_discovery.sqlite"
        self.api_factory = api_factory
        self.budget_provider = budget_provider
        self.budget_reserver = budget_reserver
        self.budget_rate_limited=budget_rate_limited
        self.status_provider = status_provider or (lambda: self._json("status.json"))
        self.core_symbols_provider = core_symbols_provider or (lambda: self._json("control.json").get("symbols", []))
        self.enabled_provider = enabled_provider or (lambda: self._json("control.json").get("market_discovery_enabled", True))
        self.memory_provider = memory_provider or (lambda: export_memory_status(reserve_mb=64))
        self.disk_provider = disk_provider or (lambda: disk_budget(self.root))
        self.api = None
        self._tick_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._next_request = 0.0
        self._failures = 0
        self._state = "STARTING"
        self._last_error = ""
        self._ensure()

    def _json(self, name):
        try:
            path = self.root / name
            if path.stat().st_size > 4 * MIB:
                return {}
            with path.open() as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _db(self, write=False):
        connection = sqlite3.connect(self.path, timeout=.4)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA cache_size=-1024")
        connection.execute("PRAGMA temp_store=FILE")
        connection.execute("PRAGMA mmap_size=0")
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 128 * 1024)
        if write:
            # These limits are connection-local, not durable database settings.
            connection.execute("PRAGMA max_page_count=1536")
            connection.execute("PRAGMA journal_size_limit=1048576")
        else:
            connection.execute("PRAGMA query_only=ON")
        return connection

    def _ensure(self):
        with closing(self._db(True)) as db, db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA page_size=4096")
            db.execute("PRAGMA max_page_count=1536")
            db.execute("PRAGMA journal_size_limit=1048576")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assets(generation TEXT,symbol TEXT,name TEXT,exchange TEXT,
                    PRIMARY KEY(generation,symbol)) WITHOUT ROWID;
                CREATE TABLE IF NOT EXISTS snapshots(symbol TEXT PRIMARY KEY,observed REAL,quote_at REAL,
                    price REAL,price_source TEXT,change_pct REAL,volume REAL,dollar_volume REAL,
                    spread_bps REAL,analysis_score REAL,eligible INTEGER);
                CREATE INDEX IF NOT EXISTS snapshot_score ON snapshots(analysis_score DESC);
                CREATE INDEX IF NOT EXISTS snapshot_observed ON snapshots(observed);
                CREATE TABLE IF NOT EXISTS selection(symbol TEXT PRIMARY KEY,selected_at REAL);
                CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY,symbol TEXT,opened_at REAL,
                    price REAL,horizon INTEGER,due_at REAL,UNIQUE(symbol,opened_at,horizon));
                CREATE INDEX IF NOT EXISTS pending_due ON pending(due_at);
                CREATE TABLE IF NOT EXISTS shadow(day TEXT,horizon INTEGER,measured INTEGER DEFAULT 0,
                    missed INTEGER DEFAULT 0,sum_return REAL DEFAULT 0,sum_lag REAL DEFAULT 0,
                    positive INTEGER DEFAULT 0,PRIMARY KEY(day,horizon));
            """)

    @staticmethod
    def _meta(db, name, default=""):
        row = db.execute("SELECT value FROM meta WHERE key=?", (name,)).fetchone()
        return row[0] if row else default

    @staticmethod
    def _set_meta(db, name, value):
        db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (name, str(value)))

    def _files_bytes(self):
        total = 0
        for path in (self.path, Path(str(self.path) + "-journal"), Path(str(self.path) + "-wal"), Path(str(self.path) + "-shm")):
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass  # DELETE-journal removal can race a read-only status query.
        return total

    def _admit(self, now):
        if self.enabled_provider() is not True:
            raise DiscoveryDeferred("disabled", 60)
        status = self.status_provider()
        at = epoch(status.get("last_update")) if isinstance(status, dict) else None
        if not isinstance(status, dict) or status.get("paper") is not True:
            raise DiscoveryDeferred("paper_only_required", 60)
        if at is None or not -2 <= now - at <= 180:
            raise DiscoveryDeferred("engine_status_stale", 60)
        policies = [(status.get("render_usage") or {}).get("policy"), self._json("render_usage.json").get("policy")]
        if any(str(policy or "").upper() in {"HARD", "OVER"} for policy in policies):
            raise DiscoveryDeferred("render_resource_budget", 60)
        if not self.memory_provider().get("allowed"):
            raise DiscoveryDeferred("memory_pressure", 60)
        disk = self.disk_provider()
        remaining = numeric(disk.get("remaining_mb"))
        if remaining is None or remaining < 24 or self._files_bytes() >= FILES_MAX_BYTES:
            raise DiscoveryDeferred("storage_capacity", 60)
        budget = self.budget_provider() if self.budget_provider else None
        if not isinstance(budget, dict):
            raise DiscoveryDeferred("api_budget_unavailable", 30)
        used, limit = numeric(budget.get("calls_last_60s")), numeric(budget.get("soft_limit_per_min"))
        if used is None or used < 0 or limit is None or limit <= 20:
            raise DiscoveryDeferred("api_budget_unavailable", 30)
        if used >= limit - 20:
            raise DiscoveryDeferred("api_budget", 30)
        return status

    def _client(self):
        if self.api is None:
            api = self.api_factory()
            if getattr(api.cfg, "paper", None) is not True or str(getattr(api.cfg, "trading_base", "")).rstrip("/") != "https://paper-api.alpaca.markets":
                raise DiscoveryDeferred("paper_only_required", 300)
            api._chart_budget_reserve = 20
            self.api = api
        return self.api

    def _prune_generations(self, keep):
        while True:
            with closing(self._db(True)) as db, db:
                rows = db.execute("SELECT generation,symbol FROM assets WHERE generation<>? LIMIT 100", (keep,)).fetchall()
                if not rows:
                    return
                db.executemany("DELETE FROM assets WHERE generation=? AND symbol=?", [(row[0], row[1]) for row in rows])

    def refresh_catalog(self, now):
        """Stream an unpaginated asset response, then atomically activate it."""
        import ijson
        api = self._client()
        if self.budget_reserver is None or not self.budget_reserver(ASSETS_URL, reserve=20):
            raise DiscoveryDeferred("api_budget", 30)
        generation = str(int(now * 1000000))
        with closing(self._db()) as db:
            active = self._meta(db, "generation")
        self._prune_generations(active)
        rows, count, qualified, items, response, activated = [], 0, 0, 0, None, False
        try:
            response = api.s.get(ASSETS_URL, params={"status": "active", "asset_class": "us_equity",
                                 "exchange": ",".join(sorted(EXCHANGES))},
                                 stream=True, timeout=(3, 10), allow_redirects=False)
            if response.status_code == 429:
                if self.budget_rate_limited is not None:
                    self.budget_rate_limited(ASSETS_URL)
                from corporate_backoff import retry_seconds
                raise DiscoveryDeferred("provider_rate_limited", max(60, retry_seconds(response.headers.get("Retry-After"))))
            if response.status_code != 200:
                raise DiscoveryDeferred("catalog_http_error", 300)
            response.raw.decode_content = True
            reader = LimitedReader(response.raw)
            for raw in ijson.items(reader, "item", use_float=True):
                items += 1
                if items > MAX_ASSET_ITEMS:
                    raise DiscoveryDeferred("catalog_item_limit", 900)
                record = asset_record(raw)
                if record is None:
                    continue
                qualified += 1
                if count >= MAX_ASSETS:
                    continue  # Finish and validate the response; disclose the storage cap.
                count += 1
                rows.append((generation, *record))
                if len(rows) >= 100:
                    self._catalog_batch(rows)
                    rows.clear()
            if rows:
                self._catalog_batch(rows)
            if not count:
                raise DiscoveryDeferred("catalog_empty", 300)
            with closing(self._db(True)) as db, db:
                self._set_meta(db, "generation", generation)
                self._set_meta(db, "catalog_at", now)
                self._set_meta(db, "catalog_items", items)
                self._set_meta(db, "catalog_qualified", qualified)
                self._set_meta(db, "catalog_truncated", int(qualified > MAX_ASSETS))
            activated = True
            self._prune_generations(generation)
            return count
        except Exception:
            if not activated:
                self._prune_generations(active)
            raise
        finally:
            if response is not None:
                response.close()

    def _catalog_batch(self, rows):
        if self._files_bytes() >= FILES_MAX_BYTES:
            raise DiscoveryDeferred("storage_capacity", 60)
        with closing(self._db(True)) as db, db:
            db.executemany("INSERT OR REPLACE INTO assets VALUES(?,?,?,?)", rows)

    def _batch(self, now):
        with closing(self._db()) as db:
            generation = self._meta(db, "generation")
            selected = [row[0] for row in db.execute("SELECT s.symbol FROM selection s JOIN assets a ON a.symbol=s.symbol WHERE a.generation=? ORDER BY s.selected_at LIMIT 25", (generation,))]
            due = [row[0] for row in db.execute("SELECT DISTINCT p.symbol FROM pending p JOIN assets a ON a.symbol=p.symbol WHERE a.generation=? AND p.due_at BETWEEN ? AND ? ORDER BY p.due_at LIMIT 20", (generation, now - OUTCOME_LAG, now + SCAN_INTERVAL))]
            priority = list(dict.fromkeys(selected + due))
            slots = BATCH_SIZE - len(priority)
            cursor = self._meta(db, "cursor")
            exclude = " AND symbol NOT IN (" + ",".join("?" for _ in priority) + ")" if priority else ""
            scan = [row[0] for row in db.execute("SELECT symbol FROM assets WHERE generation=? AND symbol>?" + exclude + " ORDER BY symbol LIMIT ?", (generation, cursor, *priority, slots))]
            if len(scan) < slots:
                scan += [row[0] for row in db.execute("SELECT symbol FROM assets WHERE generation=? AND symbol<=?" + exclude + " ORDER BY symbol LIMIT ?", (generation, cursor, *priority, slots - len(scan)))]
            return list(dict.fromkeys(priority + scan)), scan[-1] if scan else cursor

    @staticmethod
    def _shadow_result(db, row, mark=None, mark_at=None):
        day = datetime.fromtimestamp(row["opened_at"], UTC).date().isoformat()
        measured = int(mark is not None)
        result = (mark / row["price"] - 1) * 100 if measured else 0
        lag = max(0, mark_at - row["due_at"]) if measured else 0
        db.execute("INSERT INTO shadow VALUES(?,?,?,?,?,?,?) ON CONFLICT(day,horizon) DO UPDATE SET "
                   "measured=measured+excluded.measured,missed=missed+excluded.missed,"
                   "sum_return=sum_return+excluded.sum_return,sum_lag=sum_lag+excluded.sum_lag,positive=positive+excluded.positive",
                   (day, row["horizon"], measured, 1 - measured, result, lag, int(measured and result > 0)))
        db.execute("DELETE FROM pending WHERE id=?", (row["id"],))

    def _process_shadow(self, db, records, now):
        marks = {row[0]: row for row in records}
        for row in db.execute("SELECT * FROM pending WHERE due_at<=? ORDER BY due_at LIMIT 256", (now,)).fetchall():
            snapshot = marks.get(row["symbol"])
            at, price = (snapshot[2], snapshot[3]) if snapshot else (None, None)
            if snapshot and snapshot[4] == "IEX_QUOTE_MID" and at and price and -2 <= now - at <= QUOTE_MAX_AGE and 0 <= at - row["due_at"] <= OUTCOME_LAG:
                self._shadow_result(db, row, price, at)
            elif now > row["due_at"] + OUTCOME_LAG:
                self._shadow_result(db, row)
        count = db.execute("SELECT count(*) FROM pending").fetchone()[0]
        if count <= MAX_PENDING - 2:
            # Two horizon rows for at most one observation per network batch.
            # These are midpoint marks, not simulated fills or realized P/L.
            for row in sorted((value for value in records if value[10]), key=lambda value: value[9] or 0, reverse=True):
                if db.execute("SELECT 1 FROM pending WHERE symbol=? AND opened_at>? LIMIT 1", (row[0], now - 600)).fetchone():
                    continue
                for horizon in (900, 3600):
                    db.execute("INSERT OR IGNORE INTO pending(symbol,opened_at,price,horizon,due_at) VALUES(?,?,?,?,?)",
                               (row[0], row[2], row[3], horizon, row[2] + horizon))
                break
        # Retain the daily shadow-study aggregates. Reporting keeps its
        # original 60-day window; active catalog/selection caches stay bounded.

    def _core(self):
        return {str(symbol).upper() for symbol in list(self.core_symbols_provider() or [])[:500] if SYMBOL.fullmatch(str(symbol).upper())}

    def _rebalance(self, db, now):
        """Keep a bounded stable PAPER research roster while rotating fresh names.

        The discovery score is *not* permission to trade. It merely decides
        which instruments receive the existing engine's full entry checks.
        No additional API calls or concurrent streams are required here.
        """
        last = numeric(self._meta(db, "rebalance_at")) or 0
        if now - last < REBALANCE_INTERVAL:
            return
        generation, core = self._meta(db, "generation"), self._core()
        cutoff = now - RESEARCH_MAX_AGE
        eligible_sql = (
            "SELECT s.symbol,s.analysis_score FROM snapshots s "
            "JOIN assets a ON a.symbol=s.symbol "
            "WHERE a.generation=? AND s.eligible=1 "
            "AND s.quote_at>=? AND s.observed>=?"
        )
        params = (generation, cutoff, cutoff)
        old = [r[0] for r in db.execute(
            "SELECT symbol FROM selection ORDER BY selected_at,symbol LIMIT ?", (MAX_SELECTED,))]
        valid_old = [(r[0], r[1]) for r in db.execute(
            "SELECT r.symbol,s.analysis_score FROM selection r "
            "JOIN snapshots s ON s.symbol=r.symbol "
            "JOIN assets a ON a.symbol=r.symbol "
            "WHERE a.generation=? AND s.eligible=1 "
            "AND s.quote_at>=? AND s.observed>=?", params) if r[0] not in core]
        # At most 20 incumbent slots are protected; five slots turn over when
        # other fresh, eligible companies exist. This prevents endless lock-in.
        retained = [symbol for symbol, _ in sorted(
            valid_old, key=lambda r: (-(r[1] or 0), r[0]))[:MAX_SELECTED - MAX_NEW_SELECTED]]
        reserved = set(old) | core
        rotation = int(numeric(self._meta(db, "diversity_cycle", "0")) or 0)
        cursor = self._meta(db, "diversity_cursor")
        # All ORDER BY clauses are static. These lanes deliberately sample
        # different *observed price/liquidity patterns*, not invented sectors
        # or news-based probabilities; the unchanged risk gates still decide.
        lanes = [
            ("broad", "", "CASE WHEN s.symbol>? THEN 0 ELSE 1 END,s.symbol", (cursor,)),
            ("quality", "", "s.analysis_score DESC,s.symbol", ()),
            ("upward", " AND s.change_pct>=0", "s.change_pct DESC,s.analysis_score DESC,s.symbol", ()),
            ("pullback", " AND s.change_pct<0", "s.change_pct ASC,s.analysis_score DESC,s.symbol", ()),
            ("liquidity", "", "s.dollar_volume DESC,s.analysis_score DESC,s.symbol", ()),
            ("spread", "", "s.spread_bps ASC,s.analysis_score DESC,s.symbol", ()),
        ]
        ordering = [0] + [1 + (rotation + index) % (len(lanes) - 1) for index in range(len(lanes) - 1)]
        streams = []
        for idx in ordering:
            _name, extra, sort, extras = lanes[idx]
            streams.append(iter(db.execute(
                eligible_sql + extra + " ORDER BY " + sort + " LIMIT 192",
                (*params, *extras)).fetchall()))
        newcomers, lanes_used = [], []
        # Round-robin lanes rather than taking all five from the same
        # highest-score list. Reads at most six bounded query results.
        for _ in range(192):
            if len(newcomers) >= MAX_NEW_SELECTED:
                break
            progressed = False
            for idx, iterator in zip(ordering, streams):
                try:
                    row = next(iterator)
                except StopIteration:
                    continue
                progressed = True
                symbol = row[0]
                if symbol in reserved or symbol in newcomers:
                    continue
                newcomers.append(symbol)
                lanes_used.append(lanes[idx][0])
                if len(newcomers) >= MAX_NEW_SELECTED:
                    break
            if not progressed:
                break
        chosen = list(dict.fromkeys(retained + newcomers))
        # When the qualified market is too small to supply five genuinely new
        # names, leave proven existing candidates in place instead of shrinking
        # the roster unnecessarily.
        if len(chosen) < MAX_SELECTED:
            for symbol, _score in sorted(valid_old, key=lambda r: (-(r[1] or 0), r[0])):
                if symbol not in chosen:
                    chosen.append(symbol)
                if len(chosen) >= MAX_SELECTED:
                    break
        chosen_set = set(chosen)
        for symbol in old:
            if symbol not in chosen_set:
                db.execute("DELETE FROM selection WHERE symbol=?", (symbol,))
        additions = [s for s in chosen if s not in old]
        db.executemany("INSERT OR IGNORE INTO selection VALUES(?,?)", [(s, now) for s in additions])
        self._set_meta(db, "rebalance_at", now)
        self._set_meta(db, "diversity_cycle", rotation + 1)
        self._set_meta(db, "diversity_last_new", len(additions))
        self._set_meta(db, "diversity_last_retained", len(chosen_set & set(old)))
        self._set_meta(db, "diversity_lanes", ",".join(lanes_used))
        if newcomers:
            # Move the coverage cursor only after a successful transaction.
            self._set_meta(db, "diversity_cursor", newcomers[0])

    def scan(self, now):
        symbols, cursor = self._batch(now)
        if not symbols:
            raise DiscoveryDeferred("catalog_empty", 60)
        result = self._client()._req("GET", SNAPSHOTS_URL,
                                    params={"symbols": ",".join(symbols), "feed": "iex"}, timeout=(3, 8))
        now = max(now, time.time())  # Network latency must not make quotes falsely fresh/future.
        if not isinstance(result, dict):
            raise DiscoveryDeferred("snapshot_invalid", 60)
        records = [snapshot_record(symbol, result.get(symbol), now) for symbol in symbols]
        with closing(self._db(True)) as db, db:
            db.executemany("INSERT INTO snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET "
                           "observed=excluded.observed,quote_at=excluded.quote_at,price=excluded.price,price_source=excluded.price_source,"
                           "change_pct=excluded.change_pct,volume=excluded.volume,dollar_volume=excluded.dollar_volume,"
                           "spread_bps=excluded.spread_bps,analysis_score=excluded.analysis_score,eligible=excluded.eligible", records)
            self._process_shadow(db, records, now)
            self._rebalance(db, now)
            self._set_meta(db, "cursor", cursor)
            self._set_meta(db, "scan_at", now)
            self._set_meta(db, "last_batch_size", len(symbols))
            # Old assets no longer in the active catalog must not accumulate.
            stale = db.execute("SELECT symbol FROM snapshots WHERE symbol NOT IN (SELECT symbol FROM assets WHERE generation=?) LIMIT 100", (self._meta(db, "generation"),)).fetchall()
            db.executemany("DELETE FROM snapshots WHERE symbol=?", [(row[0],) for row in stale])
        return len(symbols)

    def tick(self, now=None):
        now = time.time() if now is None else float(now)
        if now < self._next_request or not self._tick_lock.acquire(blocking=False):
            return False
        heavy = False
        try:
            status = self._admit(now)
            heavy = HEAVY_WORK_LOCK.acquire(blocking=False)
            if not heavy:
                raise DiscoveryDeferred("other_optional_work", 30)
            self._next_request = now + SCAN_INTERVAL
            with closing(self._db()) as db:
                catalog_at = numeric(self._meta(db, "catalog_at")) or 0
            if now - catalog_at >= 86400:
                self.refresh_catalog(now)
                self._state = "CATALOG_READY"
            elif str(status.get("stock_session") or "").upper() == "REGULAR":
                self.scan(now)
                self._state = "SCANNING"
            else:
                self._state = "MARKET_CLOSED"
                self._next_request = now + 60
            self._last_error, self._failures = "", 0
            return True
        except DiscoveryDeferred as exc:
            self._state = "DISABLED" if exc.reason == "disabled" else "PAUSED"
            self._last_error = exc.reason
            self._next_request = now + exc.retry_after
            return False
        except Exception as exc:
            self._failures = min(6, self._failures + 1)
            reason = "storage_capacity" if isinstance(exc, sqlite3.DatabaseError) else "source_unavailable"
            retry = min(1800, 30 * 2 ** self._failures)
            if getattr(exc, "status_code", None) == 429:
                reason = "provider_rate_limited"
                payload = getattr(exc, "payload", {})
                delay = numeric(payload.get("retry_in_sec")) if isinstance(payload, dict) else None
                retry = max(60, min(3600, delay or 60))
            elif str(exc) == "chart_api_budget":
                reason, retry = "api_budget", 30
            self._state, self._last_error, self._next_request = "PAUSED", reason, now + retry
            return False
        finally:
            if heavy:
                HEAVY_WORK_LOCK.release()
            self._tick_lock.release()

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        def run():
            while not self._stop.is_set():
                self.tick()
                self._stop.wait(max(1, min(30, self._next_request - time.time())))
        self._thread = threading.Thread(target=run, name="paper-market-discovery", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def selected_symbols(self, limit=MAX_SELECTED, pinned_symbols=(), excluded_symbols=()):
        """A stable research roster, not entry permission or a fresh quote.

        The caller may pin only independently verified bot-owned positions or
        orders. Configured core symbols remain outside this additional roster.
        """
        limit = max(0, min(MAX_SELECTED, int(limit)))
        excluded = self._core() | {str(value).upper() for value in excluded_symbols}
        pins = list(dict.fromkeys(str(value).upper() for value in list(pinned_symbols)[:MAX_SELECTED] if SYMBOL.fullmatch(str(value).upper()) and str(value).upper() not in excluded))[:limit]
        if self.enabled_provider() is not True:
            return pins
        now = time.time()
        with closing(self._db()) as db:
            rows = db.execute("SELECT r.symbol FROM selection r JOIN snapshots s ON s.symbol=r.symbol JOIN assets a ON a.symbol=r.symbol WHERE a.generation=? AND s.eligible=1 AND s.quote_at>=? AND s.observed>=? ORDER BY r.selected_at,r.symbol LIMIT 25", (self._meta(db, "generation"), now - RESEARCH_MAX_AGE, now - RESEARCH_MAX_AGE)).fetchall()
        return (pins + [row[0] for row in rows if row[0] not in excluded and row[0] not in pins])[:limit]

    def _summary(self, db, now):
        generation = self._meta(db, "generation")
        total = db.execute("SELECT count(*) FROM assets WHERE generation=?", (generation,)).fetchone()[0]
        scanned = db.execute("SELECT count(*) FROM snapshots s JOIN assets a ON a.symbol=s.symbol WHERE a.generation=? AND s.observed>=?", (generation, now - 86400)).fetchone()[0]
        eligible = db.execute("SELECT count(*) FROM snapshots s JOIN assets a ON a.symbol=s.symbol WHERE a.generation=? AND s.eligible=1 AND s.observed>=? AND s.quote_at>=?", (generation, now - RESEARCH_MAX_AGE, now - RESEARCH_MAX_AGE)).fetchone()[0]
        core = self._core()
        roster_count = db.execute("SELECT count(*) FROM selection").fetchone()[0]
        selected = sum(row[0] not in core for row in db.execute("SELECT r.symbol FROM selection r JOIN snapshots s ON s.symbol=r.symbol JOIN assets a ON a.symbol=r.symbol WHERE a.generation=? AND s.eligible=1 AND s.quote_at>=? AND s.observed>=? LIMIT 25", (generation, now - RESEARCH_MAX_AGE, now - RESEARCH_MAX_AGE))) if self.enabled_provider() is True else 0
        shadow = {"pending": db.execute("SELECT count(*) FROM pending").fetchone()[0], "missed": 0,
                  "measured_15m": 0, "measured_60m": 0, "mean_return_15m_pct": None, "mean_return_60m_pct": None,
                  "basis": "observed_iex_midpoint_gross_return", "max_measurement_lag_sec": OUTCOME_LAG}
        cutoff=datetime.fromtimestamp(now-60*86400,UTC).date().isoformat()
        for row in db.execute("SELECT horizon,sum(measured),sum(missed),sum(sum_return) FROM shadow WHERE day>=? GROUP BY horizon",(cutoff,)):
            label = "15m" if row[0] == 900 else "60m"
            shadow["measured_" + label] = row[1]
            shadow["mean_return_" + label + "_pct"] = row[3] / row[1] if row[1] else None
            shadow["missed"] += row[2]
        return {"state": self._state, "last_error": self._last_error, "feed": "iex", "catalog_count": total,
                "scanned_24h": scanned, "eligible_count": eligible, "selected_count": selected,
                "roster_count": roster_count, "core_count": len(core),
                "last_catalog_at": iso(numeric(self._meta(db, "catalog_at"))),
                "last_scan_at": iso(numeric(self._meta(db, "scan_at"))),
                "batch_size": BATCH_SIZE, "interval_sec": SCAN_INTERVAL,
                "refresh_cycle_estimate_sec": math.ceil(total / max(1, BATCH_SIZE - selected - 20)) * SCAN_INTERVAL,
                "catalog_limit": MAX_ASSETS, "catalog_truncated": self._meta(db, "catalog_truncated", "0") == "1",
                "catalog_qualified": int(self._meta(db, "catalog_qualified", "0")),
                "candidate_rotation": "quality_upward_pullback_liquidity_spread_broad",
                "rotation_cycles": int(self._meta(db, "diversity_cycle", "0")),
                "last_new_candidates": int(self._meta(db, "diversity_last_new", "0")),
                "last_retained_candidates": int(self._meta(db, "diversity_last_retained", "0")),
                "last_candidate_lanes": self._meta(db, "diversity_lanes"),
                "selected_limit": MAX_SELECTED, "new_symbols_per_rebalance": MAX_NEW_SELECTED,
                "rebalance_interval_sec": REBALANCE_INTERVAL, "research_max_age_sec": RESEARCH_MAX_AGE,
                "entry_requires_fresh_engine_data": True, "database_bytes": self._files_bytes(),
                "database_soft_limit_bytes": DB_SOFT_BYTES, "database_hard_limit_bytes": FILES_MAX_BYTES,
                "next_attempt_at": iso(self._next_request), "shadow": shadow}

    def status(self):
        with closing(self._db()) as db:
            return self._summary(db, time.time())

    def query(self, filters=None):
        filters = filters or {}
        now = time.time()
        core, enabled = self._core(), self.enabled_provider() is True
        def integer(key, default, maximum):
            value = numeric(filters.get(key, default))
            if value is None or value != int(value) or not 0 <= value <= maximum:
                raise ValueError("invalid_" + key)
            return int(value)
        limit, offset = integer("limit", 100, 100), integer("offset", 0, MAX_ASSETS)
        if not limit:
            raise ValueError("invalid_limit")
        terms, values = ["a.generation=?"], []
        q = str(filters.get("q") or "").strip()[:60]
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            terms.append("(a.symbol LIKE ? ESCAPE '\\' OR a.name LIKE ? ESCAPE '\\')")
            values.extend(["%" + escaped + "%"] * 2)
        exchange = str(filters.get("exchange") or "").upper()
        if exchange:
            if exchange not in EXCHANGES:
                raise ValueError("invalid_exchange")
            terms.append("a.exchange=?")
            values.append(exchange)
        numeric_filters = {"min_price": ("s.price>=?", 0, 1000000), "max_price": ("s.price<=?", 0, 1000000),
                           "min_change": ("s.change_pct>=?", -100, 100000), "max_change": ("s.change_pct<=?", -100, 100000),
                           "min_volume": ("s.volume>=?", 0, 1e12), "min_dollar_volume": ("s.dollar_volume>=?", 0, 1e15),
                           "max_spread_bps": ("s.spread_bps<=?", 0, 100000)}
        for key, (clause, low, high) in numeric_filters.items():
            if filters.get(key) in (None, ""):
                continue
            value = numeric(filters[key])
            if value is None or not low <= value <= high:
                raise ValueError("invalid_" + key)
            terms.append(clause)
            values.append(value)
        if filters.get("max_age_sec") not in (None, ""):
            age = integer("max_age_sec", 3600, 7 * 86400)
            terms.append("s.quote_at>=?")
            values.append(now - age)
        sorts = {"analysis_score": "s.analysis_score", "change_pct": "s.change_pct", "dollar_volume": "s.dollar_volume",
                 "volume": "s.volume", "spread_bps": "s.spread_bps", "price": "s.price", "symbol": "a.symbol", "observed_at": "s.observed"}
        sort = str(filters.get("sort") or "analysis_score")
        order = str(filters.get("order") or "desc").lower()
        if sort not in sorts or order not in {"asc", "desc"}:
            raise ValueError("invalid_sort")
        column = sorts[sort]
        with closing(self._db()) as db:
            args = [self._meta(db, "generation"), *values]
            join = "FROM assets a LEFT JOIN snapshots s ON s.symbol=a.symbol LEFT JOIN selection r ON r.symbol=a.symbol WHERE " + " AND ".join(terms)
            total = db.execute("SELECT count(*) " + join, args).fetchone()[0]
            rows = []
            for row in db.execute("SELECT a.symbol,a.name,a.exchange,s.*,r.symbol IS NOT NULL AS candidate " + join + " ORDER BY " + column + " IS NULL," + column + " " + order + ",a.symbol LIMIT ? OFFSET ?", (*args, limit, offset)):
                age = max(0, now - row["quote_at"]) if row["quote_at"] and row["quote_at"] <= now + 2 else None
                research_current = bool(row["eligible"] and age is not None and age <= RESEARCH_MAX_AGE
                                        and row["observed"] is not None and row["observed"] >= now - RESEARCH_MAX_AGE)
                rows.append({"symbol": row["symbol"], "name": row["name"], "market": "STOCK", "exchange": row["exchange"],
                             "price": row["price"], "price_source": row["price_source"], "change_pct": row["change_pct"],
                             "volume": row["volume"], "dollar_volume": row["dollar_volume"], "spread_bps": row["spread_bps"],
                             "analysis_score": row["analysis_score"], "eligible": research_current,
                             "candidate": bool(row["candidate"] and research_current and enabled and row["symbol"] not in core),
                             "observed_at": iso(row["observed"]), "quote_at": iso(row["quote_at"]),
                             "age_sec": round(age, 1) if age is not None else None,
                             "fresh": bool(row["price"] and row["price_source"] == "IEX_QUOTE_MID" and age is not None and age <= QUOTE_MAX_AGE)})
            return {"ok": True, "source": "Alpaca IEX", "rows": rows, "total": total, "limit": limit,
                    "offset": offset, "has_more": offset + len(rows) < total, "summary": self._summary(db, now)}
