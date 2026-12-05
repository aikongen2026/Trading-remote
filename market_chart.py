"""Bounded, read-only market charts using existing PAPER data and archives.

No order methods, trading controls, subscriptions or source-database writes.
The chart is an observation surface; missing prices and protection stay unknown.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from contextlib import closing
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

from memory_runtime import export_memory_status
from trade_health import canonical_bar, stamp

MAX_BARS = 600
MAX_MARKERS = 120
CACHE_ENTRIES = 6
CACHE_TTL = 30
INTERVALS = {"1m": ("1Min", 60, 14), "5m": ("5Min", 300, 60),
             "15m": ("15Min", 900, 90), "1h": ("1Hour", 3600, 365),
             "1d": ("1Day", 86400, 365 * 5)}


def number(value):
    if value is None or isinstance(value, bool) or value == "":
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


def symbol_key(value):
    return str(value or "").upper().replace("/", "").replace("-", "")


def requested_symbol(value, status):
    value = str(value or "").strip().upper()
    if not value or len(value) > 25:
        raise ValueError("invalid_symbol")
    matching = next(((name, row) for name, row in (status.get("symbols") or {}).items()
                     if symbol_key(name) == symbol_key(value) and isinstance(row, dict)), None)
    crypto = "/" in value or symbol_key(value) in {"BTCUSD", "ETHUSD", "SOLUSD"}
    if matching:
        if str(matching[1].get("market", "")).upper() == "OPTION":
            raise ValueError("unsupported_chart_market")
        crypto = str(matching[1].get("market", "")).upper() == "CRYPTO" or crypto
    if crypto:
        compact = symbol_key(value)
        if not re.fullmatch(r"[A-Z0-9]{2,12}(?:/|-)?USD", value):
            raise ValueError("invalid_symbol")
        return compact[:-3] + "/USD", "CRYPTO"
    if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,14}", value):
        raise ValueError("invalid_symbol")
    return value, "STOCK"


def candles(rows, seconds, now):
    """Canonical real timestamps only. Do not fill gaps or invent forming bars."""
    by_time, rejected = {}, 0
    for index, raw in enumerate(rows or []):
        if index >= MAX_BARS * 2:
            break
        bar = canonical_bar(raw)
        at = stamp(bar.get("t")) if bar else None
        volume = number(bar.get("v")) if bar else None
        if bar is None or at is None or at != int(at) or at > now or volume is None or volume < 0:
            rejected += 1
            continue
        # Native daily bars follow the provider's market session, not UTC midnight.
        if seconds < 86400 and at + seconds > now:
            continue
        by_time[at] = {"time": int(at), "open": bar["o"], "high": bar["h"],
                       "low": bar["l"], "close": bar["c"], "volume": volume}
    return [by_time[t] for t in sorted(by_time)][-MAX_BARS:], rejected


def aggregate_minutes(rows, seconds, now):
    """Aggregate observed 1m bars, excluding partial and missing-minute windows.

    A short cache cannot establish a full trading day. Missing minutes may mean
    no IEX trades or a delivery gap; neither warrants inventing an OHLC value.
    """
    if seconds == 60:
        return rows, 0
    if seconds >= 86400:
        return [], 0
    groups = {}
    for row in rows:
        bucket = row["time"] // seconds * seconds
        groups.setdefault(bucket, []).append(row)
    result, incomplete = [], 0
    for bucket, group in sorted(groups.items()):
        if bucket + seconds > now:
            continue
        expected = list(range(bucket, bucket + seconds, 60))
        if [row["time"] for row in group] != expected:
            incomplete += 1
            continue
        result.append({"time": bucket, "open": group[0]["open"],
                       "high": max(row["high"] for row in group),
                       "low": min(row["low"] for row in group),
                       "close": group[-1]["close"],
                       "volume": sum(row["volume"] for row in group)})
    return result[-MAX_BARS:], incomplete


def readonly_db(path, *, timeout=.6):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout)
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA cache_size=-512")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA mmap_size=0")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 256 * 1024)
    deadline = time.monotonic() + timeout
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
    return db


class MarketChart:
    def __init__(self, state_dir, read_json, api_factory=None, live_bars_provider=None, api_budget_provider=None):
        self.root = Path(state_dir)
        self.read_json = read_json
        self.api_factory = api_factory
        self.live_bars_provider = live_bars_provider
        self.api_budget_provider = api_budget_provider
        self.cache = OrderedDict()
        self.cache_lock = threading.Lock()
        self.collection_lock = threading.Lock()
        self.last_api_attempt = -math.inf
        self.provider_retry_until = 0.0
        self.api = None  # One bounded client; preserve its rate-limit cooldowns.

    def snapshot(self, filename, maximum=4 * 1024 * 1024):
        path = self.root / filename
        try:
            if path.stat().st_size > maximum:
                return {}
            data = self.read_json(path, {})
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def local_bars(self, symbol, market, interval, now):
        """Reuse only explicitly known minute data from the existing bot/cache.

        runtime_audit.bars has no interval provenance and may contain both IEX
        and SIP. Reading it as 1m would mislabel historical data. Large research
        gzip files are deliberately not loaded by this optional UI endpoint.
        """
        rows, warnings = [], []
        source, feed = "alpaca_stream", ""
        if self.live_bars_provider:
            try:
                live = self.live_bars_provider(symbol)
                if isinstance(live, dict):
                    source = str(live.get("source") or source)[:60]
                    # Legacy stream callbacks are known-minute by contract.
                    # An explicitly different/unknown timeframe fails closed.
                    if str(live.get("interval", "1m")).lower() not in {"1m", "1min"}:
                        return [], {}, 0, ["local_chart_timeframe_unavailable"]
                    feed = str(live.get("feed") or "").lower()
                    live = live.get("bars", [])
                for index, row in enumerate(live or []):
                    if index >= MAX_BARS:
                        break
                    rows.append(row)
            except Exception:  # noqa: BLE001 - injected optional cache must not expose internal errors.
                warnings.append("live_chart_cache_unavailable")
        clean, rejected = candles(rows, 60, now)
        minute_count = len(clean)
        clean, incomplete = aggregate_minutes(clean, INTERVALS[interval][1], now)
        if clean:
            warnings.append("local_chart_partial_history")
            if interval != "1m":
                warnings.append("local_chart_aggregated")
            if incomplete:
                warnings.append("local_chart_gaps")
        label = "Alpaca" + (" " + feed.upper() if feed in {"iex", "sip", "crypto"} else "")
        return clean, {"id": source, "label": label + " · botens kursbuffer", "feed": feed,
                       "local": True, "base_interval": "1m", "available_1m_bars": minute_count,
                       "fallback": True}, rejected, warnings

    def deferred(self, reason, code=503, local_source=None):
        """A truthful, bounded retry hint; no transport exception data leaves us."""
        delays = {"chart_api_budget": 15, "chart_api_budget_unavailable": 15,
                  "chart_memory_pressure": 30, "chart_resource_budget": 60,
                  "market_data_unavailable": 30, "no_market_data": 60}
        delay = delays.get(reason, 5)
        if reason == "chart_refresh_limited":
            delay = max(1, math.ceil(5 - (time.monotonic() - self.last_api_attempt)))
        if reason == "chart_provider_rate_limited":
            delay = max(1, math.ceil(self.provider_retry_until - time.monotonic()))
        data = {"ok": False, "error": reason}
        if code == 503:
            data["retry_after_sec"] = max(1, min(3600, delay))
            # Offer an explicit, truthful interval change when sparse IEX data
            # cannot establish a complete aggregate. Never silently relabel
            # minute prices as a 5m/15m/1h/day candle.
            local_source = local_source or {}
            count = local_source.get("available_1m_bars", 0)
            if local_source.get("base_interval") == "1m" and isinstance(count, int) and 0 < count <= MAX_BARS:
                data.update(available_interval="1m", available_intervals=["1m"], available_bars=count)
        return data, code

    def native_bars(self, symbol, market, interval, status, now):
        if self.api_factory is None:
            raise RuntimeError("market_data_not_configured")
        policy = str(self.snapshot("render_usage.json").get("policy") or "").upper()
        if policy in {"HARD", "OVER"}:
            raise RuntimeError("chart_resource_budget")
        render = os.getenv("RENDER", "").strip().lower() in {"1", "true", "yes", "on"}
        try:
            budget = self.api_budget_provider() if self.api_budget_provider else None
        except Exception:  # noqa: BLE001 - unknown live budget fails closed on Render.
            budget = None
        if not isinstance(budget, dict):
            budget = {} if render else (status.get("alpaca_edge_v49") or {}).get("api_budget") or {}
        used, limit = number(budget.get("calls_last_60s")), number(budget.get("soft_limit_per_min"))
        if render and (used is None or limit is None or used < 0 or limit <= 10):
            raise RuntimeError("chart_api_budget_unavailable")
        if used is not None and limit is not None and used >= limit - 10:
            raise RuntimeError("chart_api_budget")
        if not export_memory_status(reserve_mb=64)["allowed"]:
            raise RuntimeError("chart_memory_pressure")
        if time.monotonic() < self.provider_retry_until:
            raise RuntimeError("chart_provider_rate_limited")
        if time.monotonic() - self.last_api_attempt < 5:
            raise RuntimeError("chart_refresh_limited")
        self.last_api_attempt = time.monotonic()
        if self.api is None:
            self.api = self.api_factory()
            # The shared wrapper atomically reserves optional chart capacity
            # without waiting behind the trading engine's essential calls.
            self.api._chart_budget_reserve = 10
        api = self.api
        cfg = api.cfg
        if getattr(cfg, "paper", None) is not True or str(getattr(cfg, "trading_base", "")).rstrip("/") != "https://paper-api.alpaca.markets":
            raise RuntimeError("paper_only_required")
        timeframe, seconds, days = INTERVALS[interval]
        params = {"symbols": symbol, "timeframe": timeframe, "limit": MAX_BARS,
                  "start": iso(now - days * 86400), "end": iso(now), "sort": "desc"}
        feed = "crypto"
        if market == "STOCK":
            feed = str((status.get("market_data") or {}).get("stock_feed") or getattr(cfg, "stock_feed", "iex")).lower()
            feed = feed if feed in {"iex", "sip"} else "iex"
            params.update(feed=feed, adjustment="raw")
            url = "https://data.alpaca.markets/v2/stocks/bars"
        else:
            url = "https://data.alpaca.markets/v1beta3/crypto/us/bars"
        # One logical existing-client request. No extra retry or pagination loop.
        result = api._req("GET", url, params=params, timeout=(2, 5))
        if not isinstance(result, dict) or not isinstance(result.get("bars"), dict):
            raise TypeError("market_data_invalid")
        raw = result["bars"].get(symbol, [])
        if not isinstance(raw, list):
            raise TypeError("market_data_invalid")
        clean, rejected = candles(raw[:MAX_BARS], seconds, now)
        source = {"id": "alpaca_" + feed, "label": "Alpaca " + ("Crypto" if market == "CRYPTO" else feed.upper()),
                  "feed": feed, "local": False, "fallback": False}
        return clean, source, rejected, bool(result.get("next_page_token"))

    def fill_markers(self, symbol, chart, seconds, now, status):
        coverage = {"markers_returned": 0, "markers_limit": MAX_MARKERS, "invalid_fills": 0,
                    "markers_omitted": 0, "marker_history_available": False, "marker_corrections_verified": False,
                    "marker_asof": (status.get("broker_history") or {}).get("last_sync_utc")}
        path = self.root / "broker_history.sqlite"
        if not chart or not path.is_file():
            return [], coverage, ["fill_archive_unavailable"]
        times = [row["time"] for row in chart]
        low, high = times[0], min(now, times[-1] + seconds)
        markers, seen, warnings = [], set(), []
        # Activities are per-execution FILL records. Do not also count order
        # summaries or cumulative trade_update snapshots as additional fills.
        valid = "CASE WHEN json_valid(payload) THEN payload ELSE '{}' END"
        try:
            with closing(readonly_db(path)) as db:
                query = (f"SELECT id,payload FROM activities WHERE upper(json_extract({valid},'$.activity_type'))='FILL' "
                         f"AND replace(replace(upper(json_extract({valid},'$.symbol')),'/',''),'-','')=? "
                         f"AND julianday(json_extract({valid},'$.transaction_time')) BETWEEN julianday(?) AND julianday(?) "
                         f"ORDER BY julianday(json_extract({valid},'$.transaction_time')) DESC LIMIT ?")
                rows = list(db.execute(query, (symbol_key(symbol), iso(low), iso(high), MAX_MARKERS + 1)))
                parsed = [(identity, json.loads(raw)) for identity, raw in rows[:MAX_MARKERS]]
                order_ids = sorted({str(row["order_id"]) for _, row in parsed if row.get("order_id")})
                corrected_orders = set()
                if order_ids:
                    # Stream corrections can arrive after the displayed candle
                    # window; activities are not deleted after a trade bust.
                    # Read only correction evidence, never cumulative fills.
                    placeholders = ",".join("?" for _ in order_ids)
                    query = (f"SELECT DISTINCT json_extract({valid},'$.order.id') FROM trade_events "
                             f"WHERE lower(json_extract({valid},'$.event')) IN ('trade_bust','trade_correct') "
                             f"AND json_extract({valid},'$.order.id') IN ({placeholders}) "
                             "AND julianday(ts) BETWEEN julianday(?) AND julianday(?) LIMIT ?")
                    corrected_orders = {str(row[0]) for row in db.execute(query, (*order_ids, iso(low), iso(now), MAX_MARKERS))}
                coverage["marker_corrections_verified"] = True
            coverage["marker_history_available"] = True
            if len(rows) > MAX_MARKERS:
                coverage["markers_omitted"] = 1  # At least one; do not scan all history just to count.
            correction_ids = set()
            for identity, row in parsed:
                flags = {str(row.get(field) or "").strip().lower() for field in ("execution_type", "type", "event")}
                if flags & {"trade_bust", "trade_correct", "bust", "correction"}:
                    correction_ids.add(identity)
                    if row.get("order_id"):
                        corrected_orders.add(str(row["order_id"]))
            if correction_ids or corrected_orders:
                warnings.append("fill_correction_unresolved")
            for identity, row in parsed:
                if identity in correction_ids or str(row.get("order_id") or "") in corrected_orders:
                    coverage["markers_omitted"] += 1
                    continue
                at = stamp(row.get("transaction_time"))
                price, qty = number(row.get("price")), number(row.get("qty"))
                side = str(row.get("side") or "").lower()
                if not row.get("order_id") or at is None or side not in {"buy", "sell"} or price is None or price <= 0 or qty is None or qty <= 0:
                    coverage["invalid_fills"] += 1
                    continue
                key = str(row.get("id") or identity or (row.get("order_id"), at, side, price, qty))
                if key in seen:
                    continue
                seen.add(key)
                index = bisect_right(times, at) - 1
                # Never move a fill across a session/data gap to an unrelated bar.
                if index < 0 or at >= times[index] + seconds:
                    coverage["markers_omitted"] += 1
                    continue
                markers.append({"id": key, "time": times[index], "fill_time": str(row["transaction_time"]),
                                "fill_epoch": at, "side": side, "price": price, "qty": qty,
                                "source": "broker_activity"})
            markers.sort(key=lambda row: (row["fill_epoch"], row["id"]))
        except (sqlite3.Error, ValueError, TypeError, KeyError):
            warnings.append("fill_archive_unavailable")
        if not (status.get("broker_history") or {}).get("sync_complete"):
            warnings.append("fill_archive_sync_pending")
        synced_at = stamp(coverage["marker_asof"])
        if synced_at is None or not 0 <= now - synced_at <= 600:
            warnings.append("fill_archive_stale")
        if coverage["markers_omitted"]:
            warnings.append("fill_markers_partial")
        if coverage["invalid_fills"]:
            warnings.append("fill_records_invalid")
        coverage["markers_returned"] = len(markers)
        if not any(code in warnings for code in ("fill_archive_unavailable","fill_archive_sync_pending",
                                                "fill_archive_stale","fill_correction_unresolved")):
            from broker_history import BrokerHistory
            BrokerHistory.chart_sales(self.root,symbol,markers,now)
        return markers, coverage, warnings

    @staticmethod
    def position_levels(symbol, status, now):
        row = next((row for name, row in (status.get("symbols") or {}).items()
                    if symbol_key(name) == symbol_key(symbol) and isinstance(row, dict)), {})
        pnl = row.get("pnl") or {}
        at = stamp(pnl.get("open_asof"))
        state = str(pnl.get("open_state") or "UNAVAILABLE")
        if at is None or not 0 <= now - at <= 15:
            state = "STALE" if at is not None else "UNAVAILABLE"
        fresh = state in {"OK", "FLAT"}
        qty = 0 if state == "FLAT" else number(row.get("pos_qty")) if fresh else None
        if state == "OK" and (qty is None or qty == 0):
            state, fresh, qty = "UNAVAILABLE", False, None
        average = number(row.get("avg_entry")) if fresh and qty else None
        position = {"qty": qty, "avg_entry": average, "unrealized_usd": number(pnl.get("unrealized_usd")) if state == "OK" else None,
                    "unrealized_pct": number(pnl.get("unrealized_pct")) if state == "OK" else None,
                    "state": state, "asof": pnl.get("open_asof")}
        levels = []
        if average is not None and average > 0:
            levels.append({"kind": "entry", "price": average, "label": "Gjennomsnittlig inngang", "source": "broker_position"})
        updated = stamp(status.get("last_update"))
        broker_fresh = bool((status.get("trade_activity") or {}).get("broker_fresh"))
        can_check = bool(fresh and qty and updated is not None and 0 <= now - updated <= 15 and broker_fresh)
        if can_check:
            from execution_guard import flatten_orders
            seen = set()
            orders = status.get("orders") if isinstance(status.get("orders"), list) else []
            for order in flatten_orders(orders[:30]):
                identity = str(order.get("id") or "")
                if not identity or identity in seen or symbol_key(order.get("symbol")) != symbol_key(symbol):
                    continue
                seen.add(identity)
                if str(order.get("status") or "").lower() not in {"new", "accepted", "partially_filled", "pending_new", "held"}:
                    continue
                if order.get("side") != ("sell" if qty > 0 else "buy"):
                    continue
                amount, filled = number(order.get("qty")), number(order.get("filled_qty", 0))
                if amount is None or filled is None or amount <= filled:
                    continue
                order_type = str(order.get("type") or order.get("order_type") or "").lower()
                kind = "stop" if order_type in {"stop", "stop_limit"} else "target" if order_type == "limit" else None
                price = number(order.get("stop_price" if kind == "stop" else "limit_price")) if kind else None
                if price is not None and price > 0:
                    order_status = str(order.get("status") or "").lower()
                    label = "Meglerens stopordre" if kind == "stop" else "Meglerens limitordre"
                    if order_status in {"pending_new", "held"}:
                        label += " (venter)"
                    levels.append({"kind": kind, "price": price, "label": label,
                                   "source": "broker_order_snapshot", "order_status": order_status,
                                   "remaining_qty": amount - filled})
        return position, levels, bool(can_check)

    def cached_response(self, cached, symbol, interval, status, now, reason=None):
        data = deepcopy(cached[1])
        data["cached"] = True
        # Price cache hits must not freeze execution history. Activities can
        # arrive on the next archive sync, and a later correction/bust must
        # invalidate an old marker even when no new price request is allowed.
        data["markers"], marker_coverage, marker_warnings = self.fill_markers(
            symbol, data["candles"], INTERVALS[interval][1], now, status)
        data["coverage"].update(marker_coverage)
        data["warnings"] = sorted(set([code for code in data["warnings"] if not code.startswith("fill_")] + marker_warnings))
        now = time.time()
        age = max(0, now - data["candles"][-1]["time"])
        data["age_sec"] = round(age, 1)
        data["market_session"] = "24/7" if data["market"]=="CRYPTO" else str(status.get("stock_session") or "UNKNOWN")
        data["stale"] = bool(reason) or age > max(180, INTERVALS[interval][1] * 3)
        data["position"], data["levels"], data["coverage"]["levels_snapshot_verified"] = self.position_levels(symbol, status, now)
        if reason:
            data["source"]["fallback"] = True
            data["warnings"] = sorted(set(data["warnings"] + [reason, "cached_chart_fallback"]))
        return data, 200

    def get(self, value, interval):
        if interval not in INTERVALS:
            return {"ok": False, "error": "invalid_interval"}, 400
        now = time.time()
        status = self.snapshot("status.json")
        if status.get("paper") is False:
            return {"ok": False, "error": "paper_only_required"}, 403
        try:
            symbol, market = requested_symbol(value, status)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}, 400
        key = (symbol, interval)
        with self.cache_lock:
            cached = self.cache.get(key)
            if cached:
                self.cache.move_to_end(key)
                if time.monotonic() - cached[0] < CACHE_TTL:
                    return self.cached_response(cached, symbol, interval, status, now)
        if not self.collection_lock.acquire(blocking=False):
            if cached:
                return self.cached_response(cached, symbol, interval, status, time.time(), "chart_busy")
            return self.deferred("chart_busy")
        try:
            if not export_memory_status(reserve_mb=64)["allowed"]:
                if cached:
                    return self.cached_response(cached, symbol, interval, status, time.time(), "chart_memory_pressure")
                return self.deferred("chart_memory_pressure")
            seconds = INTERVALS[interval][1]
            local, local_source, local_rejected, local_warnings = self.local_bars(symbol, market, interval, now) if status.get("paper") is True else ([], {}, 0, [])
            # Rich local history serves immediately without a network call.
            # A short history can still render a useful chart when the shared
            # REST budget is busy, without blocking or raising a paid quota.
            wanted = max(120, len(cached[1]["candles"]) if cached else 0)
            use_local = bool(local and len(local) >= wanted and now - local[-1]["time"] <= max(180, seconds * 3))
            warnings, cached_view = [], False
            clipped = True
            if use_local:
                chart, source, rejected = local, local_source, local_rejected
                source["fallback"] = False
                warnings.extend(local_warnings)
            else:
                try:
                    chart, source, rejected, clipped = self.native_bars(symbol, market, interval, status, now)
                except Exception as exc:  # noqa: BLE001 - never return transport secrets or paths to the UI.
                    allowed = {"market_data_not_configured", "chart_resource_budget", "chart_api_budget", "chart_api_budget_unavailable", "chart_memory_pressure", "chart_refresh_limited", "paper_only_required", "market_data_invalid", "chart_provider_rate_limited"}
                    reason = str(exc) if str(exc) in allowed else "market_data_unavailable"
                    if getattr(exc, "status_code", None) == 429:
                        retry = getattr(exc, "payload", {})
                        retry = number(retry.get("retry_in_sec")) if isinstance(retry, dict) else None
                        self.provider_retry_until = max(self.provider_retry_until, time.monotonic() + max(60, retry or 60))
                        reason = "chart_provider_rate_limited"
                    if reason == "paper_only_required":
                        return self.deferred(reason, 403)
                    if cached:
                        # Preserve native history depth. New complete minute
                        # aggregates may extend it only when feed provenance
                        # matches exactly; never blend SIP with IEX prices.
                        previous = cached[1]
                        feed = local_source.get("feed")
                        if local and feed in {"iex", "sip", "crypto"} and feed == previous["source"].get("feed") and local[-1]["time"] > previous["candles"][-1]["time"]:
                            indexed = {row["time"]: row for row in previous["candles"]}
                            indexed.update({row["time"]: row for row in local})
                            chart = [indexed[at] for at in sorted(indexed)][-MAX_BARS:]
                            source = {**local_source, "label": "Alpaca " + feed.upper() + " · historikk og kursbuffer"}
                            rejected, cached_view = local_rejected, True
                            warnings.append("cached_chart_fallback")
                        else:
                            return self.cached_response(cached, symbol, interval, status, time.time(), reason)
                    elif not local:
                        return self.deferred(reason, local_source=local_source if interval != "1m" else None)
                    else:
                        chart, source, rejected = local, local_source, local_rejected
                    warnings.extend([reason, *local_warnings])
            if not chart:
                if local:
                    chart, source, rejected = local, local_source, local_rejected
                    warnings.extend(["no_market_data", *local_warnings])
                    clipped = True
                elif cached:
                    return self.cached_response(cached, symbol, interval, status, time.time(), "no_market_data")
                else:
                    return self.deferred("no_market_data", local_source=local_source if interval != "1m" else None)
            markers, coverage, marker_warnings = self.fill_markers(symbol, chart, seconds, now, status)
            # Network/SQLite reads may outlast the 15-second broker freshness
            # window. Re-evaluate using observation time, never request time.
            now = time.time()
            position, levels, verified = self.position_levels(symbol, status, now)
            age = max(0, now - chart[-1]["time"])
            session = "24/7" if market == "CRYPTO" else str(status.get("stock_session") or "UNKNOWN")
            coverage.update(bars_returned=len(chart), bars_limit=MAX_BARS, invalid_bars=rejected,
                            history_complete=not clipped, bounded_view=True, levels_snapshot_verified=verified,
                            levels_complete=False, local_price_bars=len(local) if source.get("local") else 0)  # Existing status carries at most 30 orders.
            payload = {"ok": True, "paper": True, "symbol": symbol, "market": market, "interval": interval,
                       "source": source, "asof": iso(now), "last_bar_at": iso(chart[-1]["time"]), "age_sec": round(age, 1),
                       "stale": age > max(180, seconds * 3), "market_session": session, "candles": chart,
                       "markers": markers, "position": position, "levels": levels, "coverage": coverage,
                       "warnings": sorted(set(warnings + marker_warnings)), "cached": cached_view}
            with self.cache_lock:
                self.cache[key] = (time.monotonic(), deepcopy(payload))
                self.cache.move_to_end(key)
                while len(self.cache) > CACHE_ENTRIES:
                    self.cache.popitem(last=False)
            return payload, 200
        finally:
            self.collection_lock.release()


def register_market_chart(app, state_dir, read_json, api_factory=None, live_bars_provider=None, api_budget_provider=None):
    from flask import Response, jsonify, request
    service = MarketChart(state_dir, read_json, api_factory, live_bars_provider, api_budget_provider)
    app.extensions["market_chart"] = service

    @app.get("/api/market-chart")
    def market_chart_get():
        if request.method == "HEAD":
            return Response(status=405, headers={"Allow": "GET"})
        payload, code = service.get(request.args.get("symbol", ""), request.args.get("interval", "1m"))
        response = jsonify(payload)
        response.status_code = code
        response.headers["Cache-Control"] = "private, no-cache"
        if code == 200:
            response.set_etag(hashlib.sha256(response.get_data()).hexdigest())
            response.make_conditional(request)
        elif code == 503:
            response.headers["Retry-After"] = str(payload.get("retry_after_sec", 5))
        return response

    return service
