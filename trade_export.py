#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a self-contained TradingBot analysis ZIP for 1-30 days.

The export is intentionally read-only. It never submits/cancels orders and it
never writes API keys/passwords to the archive. Data comes from Alpaca account
history plus the bot's own decision journal/state so the ZIP can be reviewed
later to diagnose execution quality, strategy behaviour, fees and P/L.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
import sqlite3
from statistics import median
from contextlib import closing
from runtime_audit import read_evidence, storage_health
from broker_history import archived_evidence
from state_storage import health as backup_health
import time
import tempfile
import zipfile
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple, Optional

import trading_bot
from symbol_pnl import canonical_symbol, position_quantities, _cash_activity
from report_streaming import (ReportStore, DiskRows, OrderMap, FieldCounts, journal_rows, runtime_evidence,
                              broker_evidence, timestamp as report_timestamp, check_report_deadline)

SENSITIVE_KEYS = {
    "alpaca_key", "alpaca_secret", "apca_api_key_id", "apca_api_secret_key",
    "dashboard_password", "dashboard_secret_key", "password", "secret",
    "api_key", "api_secret", "authorization",
    "access_token", "refresh_token", "client_secret",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _sanitize(obj: Any) -> Any:
    """Remove secrets recursively while keeping analytical identifiers."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key = str(k)
            low = key.lower()
            if low in SENSITIVE_KEYS or "api_secret" in low or "secret_key" in low or "api-key-secret" in low:
                continue
            # Scalar values need no recursive function call. Nested values
            # keep exactly the same recursive redaction and tuple/list rules.
            out[key] = _sanitize(v) if isinstance(v, (dict, list, tuple)) else v
        return out
    if isinstance(obj, (list, tuple)):
        return [_sanitize(x) for x in obj]
    return obj


def _json_bytes(obj: Any) -> bytes:
    return json.dumps(_sanitize(obj), ensure_ascii=False, indent=2, default=str).encode("utf-8")


def _cell(v: Any) -> Any:
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(_sanitize(v), ensure_ascii=False, separators=(",", ":"), default=str)
    if v is None:
        return ""
    return v


def _rows_to_csv(rows: Iterable[Dict[str, Any]]) -> str:
    rows = [dict(r) for r in rows if isinstance(r, dict)]
    if not rows:
        return ""
    preferred = [
        "transaction_time", "date", "activity_type", "type", "symbol", "side", "qty", "price", "net_amount",
        "order_id", "id", "submitted_at", "filled_at", "canceled_at", "status", "filled_qty", "filled_avg_price",
        "client_order_id", "order_class", "time_in_force", "notional", "commission", "fee", "description",
    ]
    keys = []
    seen = set()
    all_keys = set()
    for r in rows:
        all_keys.update(str(k) for k in r.keys())
    for k in preferred + sorted(all_keys):
        if k in all_keys and k not in seen:
            keys.append(k); seen.add(k)
    sio = io.StringIO(newline="")
    w = csv.DictWriter(sio, fieldnames=keys, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: _cell(r.get(k)) for k in keys})
    return sio.getvalue()


def _fetch_orders(api: Any, since: datetime, max_records: int = 50000, until: datetime | None = None, *, _store=None) -> List[Dict[str, Any]]:
    """Page orders by timestamp window, independent of undocumented order-id cursors."""
    out = _store.rows("orders") if _store else []
    seen = set()
    record_count = 0
    cursor_until = until or _now()
    for _ in range(240):
        params: Dict[str, Any] = {
            "status": "all", "limit": 500, "direction": "desc", "nested": "true",
            "after": _iso(since), "until": _iso(cursor_until),
        }
        check_report_deadline()
        page = api._req("GET", f"{api.cfg.trading_base}/v2/orders", params=params)
        check_report_deadline()
        if not isinstance(page, list):
            raise RuntimeError("Order history incomplete: unexpected response type")
        if not page:
            break
        oldest = None
        added = 0
        for row in page:
            if not isinstance(row, dict):
                continue
            dt = _parse_ts(row.get("submitted_at") or row.get("created_at"))
            if dt is None or dt < since or dt > (until or cursor_until):
                continue
            oid = str(row.get("id") or "")
            if not _store and oid and oid in seen:
                continue
            if not _store and oid:
                seen.add(oid)
            if _store:
                inserted = int(out.append(row, identity=oid or None))
                added += inserted
                record_count += inserted
            else:
                out.append(row); added += 1
                record_count += 1
            if oldest is None or dt < oldest:
                oldest = dt
            if record_count >= max_records:
                raise RuntimeError("Order history incomplete: record limit reached")
        if len(page) < 500 or oldest is None:
            break
        next_until = oldest
        if next_until >= cursor_until:
            raise RuntimeError("Order history incomplete: ambiguous timestamp boundary")
        cursor_until = next_until
        if not added and cursor_until <= since:
            break
    else:
        raise RuntimeError("Order history incomplete: page limit reached")
    if _store:
        _store.db.commit()
        return out.select(order="stamp DESC,seq")
    return sorted(out, key=lambda x: str(x.get("submitted_at") or x.get("created_at") or ""), reverse=True)


def _fetch_activities(api: Any, since: datetime, until: datetime, max_records: int = 50000, *, _store=None) -> List[Dict[str, Any]]:
    out = _store.rows("activities") if _store else []
    seen = {}
    record_count = 0
    token: str | None = None
    for _ in range(600):
        params: Dict[str, Any] = {
            "after": _iso(since), "until": _iso(until), "direction": "desc", "page_size": 100,
        }
        if token:
            params["page_token"] = token
        check_report_deadline()
        page = api._req("GET", f"{api.cfg.trading_base}/v2/account/activities", params=params)
        check_report_deadline()
        if not isinstance(page, list):
            raise RuntimeError("Activity history incomplete: unexpected response type")
        if not page:
            break
        for row in page:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("id") or "")
            if not _store and rid:
                # A duplicate page can contain a conflicting correction.
                # Never discard it and pronounce the history complete.
                import hashlib
                fingerprint=hashlib.sha256(json.dumps(row,sort_keys=True,separators=(',',':')).encode()).digest()
                if rid in seen:
                    if seen[rid]!=fingerprint:
                        raise RuntimeError("Activity history incomplete: conflicting duplicate ID")
                    continue
                seen[rid]=fingerprint
            dt = _parse_ts(row.get("transaction_time") or row.get("created_at") or row.get("date"))
            if dt is not None and not (since <= dt <= until):
                continue
            if _store:
                record_count += int(out.append(row, identity=rid or None))
            else:
                out.append(row)
                record_count += 1
            if record_count >= max_records:
                raise RuntimeError("Activity history incomplete: record limit reached")
        if len(page) < 100:
            break
        last = page[-1] if isinstance(page[-1], dict) else {}
        next_token = str(last.get("id") or "")
        if not next_token or next_token == token:
            raise RuntimeError("Activity history incomplete: pagination stalled")
        token = next_token
    else:
        raise RuntimeError("Activity history incomplete: page limit reached")
    if _store:
        _store.db.commit()
    return out


def _portfolio_rows(history: Dict[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(history, dict):
        return []
    ts = history.get("timestamp") or []
    eq = history.get("equity") or []
    pl = history.get("profit_loss") or []
    pp = history.get("profit_loss_pct") or []
    rows: List[Dict[str, Any]] = []
    for i, raw_ts in enumerate(ts):
        dt = _parse_ts(raw_ts)
        rows.append({
            "timestamp": _iso(dt) if dt else raw_ts,
            "equity": eq[i] if i < len(eq) else None,
            "profit_loss": pl[i] if i < len(pl) else None,
            "profit_loss_pct": pp[i] if i < len(pp) else None,
            "base_value": history.get("base_value"),
            "timeframe": history.get("timeframe"),
        })
    return rows


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            raise RuntimeError("REPORT_ROW_TOO_LARGE")
        return json.loads(path.read_text(encoding="utf-8"))
    except (RuntimeError, MemoryError):
        raise
    except Exception:
        return default


def _learning_rows(state_dir: Path, since: datetime, until: datetime | None = None) -> List[Dict[str, Any]]:
    path = state_dir / "learning_v3.sqlite"
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(str(path), timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "decisions" not in names:
                return []
            rows = db.execute("SELECT * FROM decisions WHERE julianday(ts) >= julianday(?) AND julianday(ts) <= julianday(?) ORDER BY julianday(ts) ASC", (_iso(since),_iso(until or _now())))
            return [dict(r) for r in rows]
    except Exception:
        return []



_FIFO_EPS = 1e-12
_OPENING_EPS = 1e-9
_LONG_ONLY_CAVEAT = ("Unreconciled long-only FIFO reference; pre-window inventory, short sales and "
                     "quantity/basis adjustments may make matched results incomplete.")
_RECONCILED_CAVEAT = ("FIFO reconciled to a position snapshot: inventory held before the window is an "
                      "unknown-cost lot (never priced from later buys); buys that cover a short are not "
                      "long lots; short P/L is not computed.")


def _ledger_fill(fill):
    """Validated (instant, display symbol, canonical symbol, side, qty, price) or None."""
    if not isinstance(fill, dict):
        return None
    dt = _parse_ts(fill.get("transaction_time") or fill.get("date"))
    display = str(fill.get("symbol") or "").strip().upper()
    sym = canonical_symbol(display)
    side = str(fill.get("side") or "").lower()
    qty, price = _num(fill.get("qty")), _num(fill.get("price"))
    if not dt or not sym or side not in {"buy", "sell"} or qty <= 0 or price <= 0:
        return None
    return dt, display, sym, side, qty, price


def _opening_inventory(positions, net):
    """Signed quantity held before the first fill, or None when not reconciled.

    ``positions`` must describe the same cutoff as the complete fill history.
    """
    if positions is None:
        return None
    quantities = position_quantities(positions)
    if quantities is None:
        return None
    return {sym: float(quantities.get(sym, 0)) - net.get(sym, 0.0) for sym in net}


class _MemoryLots:
    def __init__(self):
        from collections import defaultdict, deque
        self.queues = defaultdict(deque)

    def push(self, sym, qty, price, ts, order_id):
        self.queues[sym].append([qty, price, ts, order_id])

    def head(self, sym):
        queue = self.queues[sym]
        if not queue:
            return None
        lot = queue[0]
        return lot, float(lot[0]), lot[1], lot[2], lot[3]

    def consume(self, sym, key, available, take):
        key[0] = available - take
        if key[0] <= _FIFO_EPS:
            self.queues[sym].popleft()

    def priced_remaining(self):
        out = {}
        for sym, queue in self.queues.items():
            priced = [lot[0] for lot in queue if lot[1] is not None]
            if priced:
                out[sym] = sum(priced)
        return out


class _DiskLots:
    def __init__(self, db):
        self.db = db

    def push(self, sym, qty, price, ts, order_id):
        self.db.execute("INSERT INTO fifo_lots(symbol,qty,price,ts,order_id) VALUES(?,?,?,?,?)",
                        (sym, qty, price, ts, order_id))

    def head(self, sym):
        lot = self.db.execute("SELECT seq,qty,price,ts,order_id FROM fifo_lots WHERE symbol=? ORDER BY seq LIMIT 1",
                              (sym,)).fetchone()
        return None if lot is None else (lot[0], float(lot[1]), lot[2], lot[3], lot[4])

    def consume(self, sym, key, available, take):
        if available - take <= _FIFO_EPS:
            self.db.execute("DELETE FROM fifo_lots WHERE seq=?", (key,))
        else:
            self.db.execute("UPDATE fifo_lots SET qty=? WHERE seq=?", (available - take, key))

    def priced_remaining(self):
        return dict(self.db.execute("SELECT symbol,SUM(qty) FROM fifo_lots WHERE price IS NOT NULL GROUP BY symbol"))


def _run_fifo(ordered_fills, lots, rows, seen_identity, positions, coverage, prepass):
    """Shared FIFO core for the in-memory and disk ledgers.

    ``prepass`` yields the same fills (any order) so that crypto aliases are
    matched and opening inventory can be derived before the ordered pass.
    """
    net = Counter()
    display = {}
    pre_seen = set()
    reconcilable = True
    for fill in prepass:
        parsed = _ledger_fill(fill)
        if parsed is None:
            reconcilable = False
            continue
        identity = str(fill.get("id") or "")
        if not identity:
            reconcilable = False
        elif identity in pre_seen:
            # Upstream history deduplicates exact repeats. A residual duplicate
            # cannot certify complete, nonconflicting inventory evidence.
            reconcilable = False
            continue
        else:
            pre_seen.add(identity)
        _, shown, sym, side, qty, _ = parsed
        if "/" in shown or sym not in display:
            display[sym] = shown
        net[sym] += qty if side == "buy" else -qty
    del pre_seen
    opening = _opening_inventory(positions, net) if reconcilable else None
    reconciled = opening is not None
    short = Counter()
    opening_lots, covered, missing_basis, unmatched = Counter(), Counter(), Counter(), Counter()
    for sym, qty in sorted((opening or {}).items()):
        if qty > _OPENING_EPS:
            lots.push(sym, qty, None, None, "")
            opening_lots[display[sym]] += qty
        elif qty < -_OPENING_EPS:
            short[sym] = -qty
    unmatched_count = invalid = duplicates = 0
    for fill in ordered_fills:
        parsed = _ledger_fill(fill)
        if parsed is None:
            invalid += 1
            continue
        identity = str(fill.get("id") or "")
        if identity and not seen_identity(identity):
            duplicates += 1
            continue
        dt, _, sym, side, qty, price = parsed
        shown = display[sym]
        ts = _iso(dt)
        order_id = str(fill.get("order_id") or "")
        if side == "buy":
            cover = min(qty, short[sym]) if reconciled else 0.0
            if cover > _FIFO_EPS:
                short[sym] -= cover
                covered[shown] += cover
                qty -= cover
            if qty > _FIFO_EPS:
                lots.push(sym, qty, price, ts, order_id)
            continue
        remain = qty
        while remain > _FIFO_EPS:
            lot = lots.head(sym)
            if lot is None:
                break
            key, available, entry_price, entry_time, entry_order = lot
            take = min(remain, available)
            if entry_price is None:
                missing_basis[shown] += take
            else:
                entry_price = float(entry_price)
                rows.append({
                    "symbol": shown, "qty": take, "entry_time": entry_time, "entry_price": entry_price,
                    "exit_time": ts, "exit_price": price, "hold_sec": (dt - _parse_ts(entry_time)).total_seconds(),
                    "gross_pnl_usd": round((price - entry_price) * take, 6),
                    "gross_return_pct": round((price / entry_price - 1) * 100, 6),
                    "entry_order_id": entry_order, "exit_order_id": order_id,
                })
            lots.consume(sym, key, available, take)
            remain -= take
        if remain > _FIFO_EPS:
            unmatched[shown] += remain
            unmatched_count += 1
            if reconciled:
                short[sym] += remain
    if coverage is not None:
        coverage.update(
            unmatched_sell_fills=unmatched_count,
            unmatched_sell_qty_by_symbol=dict(unmatched),
            unclosed_buy_qty_by_symbol={display[sym]: qty for sym, qty in lots.priced_remaining().items()},
            invalid_fill_rows=invalid, duplicate_fill_ids=duplicates,
            inventory_reconciled=reconciled,
            opening_unknown_basis_qty_by_symbol=dict(opening_lots),
            missing_basis_sell_qty_by_symbol=dict(missing_basis),
            short_cover_qty_by_symbol=dict(covered),
            inventory_caveat=_RECONCILED_CAVEAT if reconciled else _LONG_ONLY_CAVEAT,
        )


def _trade_ledger(fills: List[Dict[str, Any]], coverage: Optional[Dict[str, Any]] = None, *,
                  positions: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """FIFO fill ledger; retain explicit evidence of unmatched inventory.

    Without ``positions`` this is long-only, as before. With a position
    snapshot taken at the same cutoff as the complete fills, pre-window
    inventory and shorts are kept out of priced round trips.
    """
    if isinstance(fills, DiskRows):
        return _disk_trade_ledger(fills, coverage, positions=positions)
    keyed, invalid_rows = [], []
    for index, fill in enumerate(fills):
        parsed = _ledger_fill(fill)
        if parsed is None:
            invalid_rows.append(fill)
        else:
            keyed.append((parsed[0], index, fill))
    # Stable time ordering uses actual UTC instants, not ISO text ordering.
    keyed.sort(key=lambda item: (item[0], item[1]))
    ordered = [fill for _, _, fill in keyed] + invalid_rows
    seen = set()

    def first(identity):
        if identity in seen:
            return False
        seen.add(identity)
        return True

    rows: List[Dict[str, Any]] = []
    _run_fifo(ordered, _MemoryLots(), rows, first, positions, coverage, ordered)
    return rows


def _disk_trade_ledger(fills, coverage=None, *, positions=None):
    """FIFO on the private spool, including unclosed lots and deduplication."""
    store = fills.store
    db = store.db
    db.execute("DELETE FROM fifo_lots")
    db.execute("DELETE FROM fill_ids")
    db.execute("DELETE FROM report_rows WHERE collection='trade_ledger'")
    rows = store.rows("trade_ledger")

    def first(identity):
        return bool(db.execute("INSERT OR IGNORE INTO fill_ids VALUES(?)", (identity,)).rowcount)

    _run_fifo(fills.select(order="stamp,seq"), _DiskLots(db), rows, first, positions, coverage,
              fills.select(order="stamp,seq"))
    db.commit()
    return rows


def _position_snapshot(api):
    """A complete, readable position list, or None. Read-only."""
    try:
        positions = api.positions()
    except Exception as exc:
        if isinstance(exc, MemoryError):
            raise
        return None
    return positions if isinstance(positions, list) and position_quantities(positions) is not None else None


def _stable_positions(before, after, activities, bracket_start, cutoff):
    """Reconcile only a complete fill stream bracketed by equal snapshots.

    Equal quantities alone do not prove the cutoff: reject boundary fills
    and any quantity/basis event that this long-only ledger cannot allocate.
    Keep the original activities; no additional provider calls or guessed lots.
    """
    left, right = position_quantities(before), position_quantities(after)
    if left is None or right is None or left != right or cutoff < bracket_start:
        return None
    for index, row in enumerate(activities):
        if index % 256 == 0:
            check_report_deadline()
        if not isinstance(row, dict):
            return None
        kind = str(row.get("activity_type") or row.get("type") or "").upper()
        if kind == "FILL":
            stamp = _parse_ts(row.get("transaction_time"))
            if not row.get("id") or _ledger_fill(row) is None or stamp is None:
                return None
            if bracket_start <= stamp <= cutoff or stamp > cutoff:
                return None
        elif not _cash_activity(row, kind):
            # Coin fees, corporate actions and unknown movements are not
            # priced from later buys or inferred as an opening short.
            return None
    return after


def realized_winning_trades(api: Any, days: int, max_items: int = 50) -> Dict[str, Any]:
    """Return actual profitable FIFO round-trip legs closed in the selected window.

    We fetch a wider history than the selected window so a position opened before
    the window but closed inside it can still be matched.  Values are gross P/L
    from actual Alpaca FILL prices; account/crypto fees are intentionally not
    guessed or allocated to individual trades.
    """
    days = max(1, min(7, int(days)))
    bracket_start = _now()
    positions_before = _position_snapshot(api)
    now = _now()
    window_start = now - timedelta(days=days)
    # Bot trades are short-lived, but 30d gives enough context for positions that
    # were opened before the selected 1/3/7-day result window.
    history_start = now - timedelta(days=30)
    activities = _fetch_activities(api, history_start, now)
    positions = _stable_positions(positions_before, _position_snapshot(api),
                                  activities, bracket_start, now)
    fills = (activities.select("UPPER(event_kind)='FILL'") if isinstance(activities, DiskRows) else
             [x for x in activities if str(x.get("activity_type") or x.get("type") or "").upper() == "FILL"])
    coverage: Dict[str, Any] = {}
    ledger = _trade_ledger(fills, coverage, positions=positions)
    closed: List[Dict[str, Any]] = []
    for row in ledger:
        exit_dt = _parse_ts(row.get("exit_time"))
        if not exit_dt or exit_dt < window_start or exit_dt > now:
            continue
        pnl = float(row.get("gross_pnl_usd") or 0.0)
        if pnl <= 0:
            continue
        out = dict(row)
        out["gross_pnl_usd"] = round(pnl, 6)
        closed.append(out)
    closed.sort(key=lambda x: str(x.get("exit_time") or ""), reverse=True)
    return {
        "days": days,
        "generated_at": _iso(now),
        "fill_matching_coverage": coverage,
        "winner_count": len(closed),
        "gross_profit_usd": round(sum(float(x.get("gross_pnl_usd") or 0) for x in closed), 6),
        "trades": closed[:max(1, min(200, int(max_items)))],
        "shown": min(len(closed), max(1, min(200, int(max_items)))),
        "note": "Realisert brutto P/L fra faktiske Alpaca fills. Gebyrer er ikke fordelt per trade, og portfolio-resultatet over inkluderer ogsaa aapne posisjoner.",
    }


def _summary(days: int, orders: List[Dict[str, Any]], activities: List[Dict[str, Any]], decisions: List[Dict[str, Any]], portfolio_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    order_status = Counter(str(x.get("status") or "unknown") for x in orders)
    activity_types = Counter(str(x.get("activity_type") or x.get("type") or "unknown") for x in activities)
    fills = (activities.select("UPPER(event_kind)='FILL'") if isinstance(activities, DiskRows) else
             [x for x in activities if str(x.get("activity_type") or x.get("type") or "").upper() == "FILL"])
    buy_fills = sum(1 for x in fills if str(x.get("side") or "").lower() == "buy")
    sell_fills = sum(1 for x in fills if str(x.get("side") or "").lower() == "sell")
    canceled_zero = sum(1 for x in orders if str(x.get("status") or "").lower() == "canceled" and float(x.get("filled_qty") or 0) == 0)
    action_counts = (FieldCounts(decisions, "$.action") if isinstance(decisions, DiskRows) else
                     Counter(str(x.get("action") or "") for x in decisions if x.get("action") is not None))
    start_eq = end_eq = None
    for r in portfolio_rows:
        try:
            val = float(r.get("equity"))
        except Exception:
            continue
        if start_eq is None:
            start_eq = val
        end_eq = val
    return {
        "selected_days": days,
        "orders": len(orders),
        "order_status_counts": dict(order_status),
        "activities": len(activities),
        "activity_type_counts": dict(activity_types),
        "fill_events": len(fills),
        "buy_fill_events": buy_fills,
        "sell_fill_events": sell_fills,
        "canceled_orders_with_zero_fill": canceled_zero,
        "bot_decisions": len(decisions),
        "decision_action_counts": action_counts if isinstance(action_counts, FieldCounts) else dict(action_counts),
        "portfolio_equity_start": start_eq,
        "portfolio_equity_end": end_eq,
        "portfolio_equity_change": (end_eq - start_eq) if start_eq is not None and end_eq is not None else None,
        "important_note": "Equity change includes open-position mark-to-market and account cash movements. Use fills/activities/fees for execution-level analysis.",
    }


def _csv_compatible_rows(rows, *, inplace=False):
    keys = {str(key) for row in rows for key in row}
    if isinstance(rows, DiskRows):
        return rows.converted(lambda row: {key: str(_cell(row.get(key))) for key in keys})
    converted = rows if inplace else []
    for row in rows:
        values = {key: str(_cell(row.get(key))) for key in keys}
        if inplace:
            row.clear()
            row.update(values)
        else:
            converted.append(values)
    return converted


def _json_chunks(value: Any):
    """Sanitize while encoding, without copying the entire evidence payload."""
    if isinstance(value, Mapping):
        yield "{"
        separator = ""
        for key, item in value.items():
            key = str(key)
            low = key.lower()
            if low in SENSITIVE_KEYS or "api_secret" in low or "secret_key" in low or "api-key-secret" in low:
                continue
            yield separator
            yield json.dumps(key, ensure_ascii=False)
            yield ":"
            yield from _json_chunks(item)
            separator = ","
        yield "}"
    elif isinstance(value, DiskRows):
        # DiskRows yields one already size-bounded JSON row. Serialize the
        # sanitized row once instead of emitting hundreds of tiny fragments.
        # Never materialize the complete collection or the ZIP in memory.
        yield "["
        for index,item in enumerate(value):
            if index:
                yield ","
            yield json.dumps(_sanitize(item),ensure_ascii=False,separators=(",",":"),default=str)
        yield "]"
    elif isinstance(value, (list, tuple)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from _json_chunks(item)
        yield "]"
    else:
        yield json.dumps(value, ensure_ascii=False, default=str)


def _write_json_member(archive, name, value):
    with archive.open(name, "w", force_zip64=True) as member:
        with io.TextIOWrapper(io.BufferedWriter(member, buffer_size=65536), encoding="utf-8") as text:
            text.writelines(_json_chunks(value))


def _write_csv_member(archive, name, rows):
    if not isinstance(rows, DiskRows):
        rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        archive.writestr(name, "")
        return
    preferred = [
        "transaction_time", "date", "activity_type", "type", "symbol", "side", "qty", "price", "net_amount",
        "order_id", "id", "submitted_at", "filled_at", "canceled_at", "status", "filled_qty", "filled_avg_price",
        "client_order_id", "order_class", "time_in_force", "notional", "commission", "fee", "description",
    ]
    all_keys = {str(key) for row in rows for key in row}
    keys = list(dict.fromkeys(key for key in preferred + sorted(all_keys) if key in all_keys))
    with archive.open(name, "w", force_zip64=True) as member:
        with io.TextIOWrapper(io.BufferedWriter(member, buffer_size=65536), encoding="utf-8", newline="") as text:
            writer = csv.DictWriter(text, fieldnames=keys, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({key: _cell(row.get(key)) for key in keys})


def _collect_analysis_data(days, state_dir, bot_version, api=None, *, store=None):
    days = max(1, min(30, int(days)))
    now = _now()
    since = now - timedelta(days=days)
    state = Path(state_dir)
    errors: List[str] = []

    if store:
        store.stage("BROKER_HISTORY")
    if api is None:
        cfg = trading_bot.load_cfg()
        api = trading_bot.AlpacaRest(cfg)

    check_report_deadline()
    try:
        account_raw = api.account()
    except Exception as exc:
        if isinstance(exc, MemoryError):
            raise
        account_raw = {}; errors.append(f"account: {exc}")
    check_report_deadline()
    bracket_start = _now()
    positions_ok = False
    try:
        positions = api.positions()
        if not isinstance(positions, list): positions = []
        else: positions_ok = True
    except Exception as exc:
        if isinstance(exc, MemoryError):
            raise
        positions = []; errors.append(f"positions: {exc}")
    now = _now()
    since = now - timedelta(days=days)
    try:
        orders = _fetch_orders(api, since, until=now, _store=store)
    except Exception as exc:
        if isinstance(exc, MemoryError) or str(exc).startswith(("REPORT_", "MEMORY_STATUS_UNAVAILABLE")):
            raise
        orders = []; errors.append(f"orders: {exc}")
    try:
        activities = _fetch_activities(api, since, now, _store=store)
    except Exception as exc:
        if isinstance(exc, MemoryError) or str(exc).startswith(("REPORT_", "MEMORY_STATUS_UNAVAILABLE")):
            raise
        activities = []; errors.append(f"activities: {exc}")
        positions_ok = False
    # FIFO inventory is reconciled only to a snapshot that did not move while
    # the fill history was read; an empty list after an error is not "flat".
    ledger_positions = _stable_positions(positions if positions_ok else None,
                                         _position_snapshot(api) if positions_ok else None,
                                         activities, bracket_start, now)
    # Bracket exits may fill during this range although created before it.
    order_index = _flatten_order_map(orders)
    missing_ids=sorted({str(a.get("order_id")) for a in activities if a.get("order_id") and str(a["order_id"]) not in order_index})
    if len(missing_ids)>1000:
        errors.append("Order detail lookup incomplete: over 1000 missing orders")
    for oid in missing_ids[:1000]:
        try:
            check_report_deadline()
            order=api._req("GET", f"{api.cfg.trading_base}/v2/orders/{oid}")
            check_report_deadline()
            if isinstance(order,dict) and order.get("id"): orders.append(order)
            else: errors.append("Missing order detail: " + oid)
        except Exception as exc:
            check_report_deadline()
            if isinstance(exc, MemoryError):
                raise
            errors.append(f"order_detail:{oid}:{type(exc).__name__}")
    check_report_deadline()
    try:
        history = api.portfolio_history(f"{days}D", "1H", continuous=True)
        if not isinstance(history, dict): history = {}
    except Exception as exc:
        if isinstance(exc, MemoryError):
            raise
        history = {}; errors.append(f"portfolio_history: {exc}")

    check_report_deadline()
    api_errors = list(errors)
    portfolio_rows = _portfolio_rows(history)
    if store:
        store.stage("DECISION_JOURNAL")
    decisions = (store.add("decisions", journal_rows(state, "decisions", _iso(since), _iso(now), errors)).select(order="stamp,seq")
                 if store else _learning_rows(state, since, now))
    status = _read_json(state / "status.json", {})
    control = _read_json(state / "control.json", {})
    execution_state = _read_json(state / "execution_state_v4_2.json", {})
    trade_plans = _read_json(state / "trade_plans_v4.json", {})

    # Account fields useful for performance analysis, without account number/id.
    keep_account = {
        k: v for k, v in (account_raw or {}).items()
        if k in {
            "status", "currency", "cash", "portfolio_value", "equity", "last_equity", "long_market_value",
            "short_market_value", "buying_power", "regt_buying_power", "daytrading_buying_power", "initial_margin",
            "maintenance_margin", "pattern_day_trader", "daytrade_count", "trading_blocked", "transfers_blocked",
            "account_blocked", "created_at", "multiplier", "crypto_status",
        }
    }

    fills = (activities.select("UPPER(event_kind)='FILL'") if isinstance(activities, DiskRows) else
             [x for x in activities if str(x.get("activity_type") or x.get("type") or "").upper() == "FILL"])
    fee_types = {"FEE", "CFEE", "REGFEE", "TAF", "SEC", "ACATC"}
    fee_rows = (x for x in activities if str(x.get("activity_type") or x.get("type") or "").upper() in fee_types or "fee" in str(x.get("description") or "").lower())
    fees = store.add("fees", fee_rows) if store else list(fee_rows)
    fill_coverage: Dict[str, Any] = {}
    trade_ledger = _trade_ledger(fills, fill_coverage, positions=ledger_positions)
    summary = _summary(days, orders, activities, decisions, portfolio_rows)
    summary["fill_matching_coverage"] = fill_coverage
    summary["matched_round_trip_legs"] = len(trade_ledger)
    summary["matched_round_trip_gross_pnl_usd"] = round(sum(float(x.get("gross_pnl_usd") or 0) for x in trade_ledger), 6)

    manifest = {
        "export_schema": "tradingbot-analysis-v1",
        "bot_version": bot_version,
        "generated_at_utc": _iso(now),
        "range_start_utc": _iso(since),
        "range_end_utc": _iso(now),
        "days": days,
        "paper": bool(getattr(getattr(api, "cfg", None), "paper", status.get("paper", True))),
        "contains_secrets": False,
        "errors": errors,
        "api_errors": api_errors,
    }

    return {
        "days": days,
        "orders": orders,
        "activities": activities,
        "decisions": decisions,
        "portfolio_rows": portfolio_rows,
        "keep_account": keep_account,
        "positions": positions,
        "history": history,
        "status": status,
        "control": control,
        "execution_state": execution_state,
        "trade_plans": trade_plans,
        "fills": fills,
        "fees": fees,
        "trade_ledger": trade_ledger,
        "summary": summary,
        "manifest": manifest,
        "errors": errors,
    }


def build_analysis_export(days: int, state_dir: str | Path, bot_version: str, api: Any | None = None, *, output=None):
    with ReportStore() as store:
        store.check_resources()
        return _build_analysis_export(days, state_dir, bot_version, api, output=output, store=store)


def _build_analysis_export(days, state_dir, bot_version, api=None, *, output=None, store):
    data = _collect_analysis_data(days, state_dir, bot_version, api, store=store)
    days = data["days"]
    orders = data["orders"]
    activities = data["activities"]
    decisions = data["decisions"]
    portfolio_rows = data["portfolio_rows"]
    keep_account = data["keep_account"]
    positions = data["positions"]
    history = data["history"]
    status = data["status"]
    control = data["control"]
    execution_state = data["execution_state"]
    trade_plans = data["trade_plans"]
    fills = data["fills"]
    fees = data["fees"]
    trade_ledger = data["trade_ledger"]
    summary = data["summary"]
    manifest = data["manifest"]
    errors = data["errors"]
    since = _parse_ts(manifest["range_start_utc"])
    now = _parse_ts(manifest["range_end_utc"])
    readme = f"""TRADINGBOT ANALYSE-EKSPORT\n===========================\n\nPeriode: siste {days} dag(er)\nFra: {_iso(since)}\nTil: {_iso(now)}\nBotversjon: {bot_version}\n\nHENSIKT\n-------\nDenne ZIP-en er laget for detaljert analyse av hva boten faktisk gjorde: ordre, fills, gebyrer, kontoutvikling, botens egne beslutningssignaler, execution-guard og trade plans.\n\nFILER\n-----\n00_manifest.json              Versjon/periode/feil under eksport\n01_summary.json               Hurtigstatistikk og kontrolltall\n02_account_snapshot.json      Sanitert kontosnapshot (ingen API-noekler/passord)\n03_positions_snapshot.csv     Aapne posisjoner ved eksporttidspunkt\n03_positions_snapshot.json    Samme som JSON\n04_orders.csv/json            Alpaca-ordre i valgt periode, inkl. canceled/filled/bracket-data\n05_activities.csv/json        Alle kontoaktiviteter i valgt periode\n06_fills.csv                  Kun faktiske fill-hendelser; order_id binder fill til ordre\n07_fees.csv                   Gebyr-/fee-aktiviteter som kan identifiseres\n08_portfolio_history.csv/json Kontoequity/P&L gjennom perioden\n09_bot_decisions.csv          Botens journal: score, signal, EV, sannsynlighet, outcomes m.m.\n10_status_snapshot.json       Dashboard/status ved eksport\n11_control_snapshot.json      Kontrollinnstillinger (sanitert)\n12_execution_state.json       Ordresikkerhet / paagaaende exit-tilstand\n13_trade_plans.json           Lagrede TP/SL/edge-planer\n\nANALYSE\n-------\nLast opp hele ZIP-en i ChatGPT og be om f.eks.:\n\"Analyser denne TradingBot-eksporten. Beregn netto resultat, vinn/tap, profit factor, holdetid, kostnader, slippage, raske reverseringer, gjentatte ordre og hvilke signal-/EV-/score-kombinasjoner som fungerer best. Kom med konkrete kodeendringer.\"\n\nVIKTIG\n------\nPortfolio equity inkluderer urealisert P/L og kontobevegelser. Fills og aktiviteter er derfor med slik at realisert execution-resultat og gebyrer kan analyseres separat. Kryptogebyrer kan vaere i krypto eller USD og skal ikke blandes som samme enhet.\n"""

    files: Dict[str, Any] = {
        "README_ANALYSE.txt": readme,
        "00_manifest.json": ("json", manifest),
        "01_summary.json": ("json", summary),
        "02_account_snapshot.json": ("json", keep_account),
        "03_positions_snapshot.json": ("json", positions),
        "03_positions_snapshot.csv": ("csv", positions),
        "04_orders.json": ("json", orders),
        "04_orders.csv": ("csv", orders),
        "05_activities.json": ("json", activities),
        "05_activities.csv": ("csv", activities),
        "06_fills.csv": ("csv", fills),
        "07_fees.csv": ("csv", fees),
        "08_portfolio_history.json": ("json", history),
        "08_portfolio_history.csv": ("csv", portfolio_rows),
        "09_bot_decisions.csv": ("csv", decisions),
        "09b_trade_ledger.csv": ("csv", trade_ledger),
        "10_status_snapshot.json": ("json", status),
        "11_control_snapshot.json": ("json", control),
        "12_execution_state.json": ("json", execution_state),
        "13_trade_plans.json": ("json", trade_plans),
    }
    if errors:
        files["EXPORT_ERRORS.txt"] = "\n".join(errors) + "\n"

    buf = output if output is not None else io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for name, payload in files.items():
            if isinstance(payload, tuple):
                kind, value = payload
                if kind == "json":
                    _write_json_member(zf, name, value)
                else:
                    _write_csv_member(zf, name, value)
            else:
                zf.writestr(name, payload)
    return (buf.getvalue() if output is None else buf), manifest


# ---------------------------------------------------------------------------
# V4.4.2 single-file AI audit export
# ---------------------------------------------------------------------------
def _csv_payload_rows(payload: bytes) -> List[Dict[str, Any]]:
    try:
        txt = payload.decode("utf-8-sig", errors="replace")
        return list(csv.DictReader(io.StringIO(txt)))
    except Exception:
        return []

def _parse_dt_any(value: Any) -> Optional[datetime]:
    try:
        if not value:
            return None
        v = str(value).replace("Z", "+00:00")
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None

def _num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        number = float(v)
        return number if math.isfinite(number) else default
    except Exception:
        return default

def _flatten_order_map(orders: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    disk_rows = orders.store.rows("order_index") if isinstance(orders, DiskRows) else None
    out = OrderMap(disk_rows) if disk_rows is not None else {}
    def rec(o: Dict[str, Any], parent_id: str = "") -> None:
        if not isinstance(o, dict):
            return
        row = dict(o)
        row["parent_order_id"] = parent_id or None
        oid = str(row.get("id") or "")
        if oid:
            if disk_rows is not None:
                disk_rows.append(row, identity=oid, replace=True)
            else:
                out[oid] = row
        for leg in row.get("legs") or []:
            if isinstance(leg, dict):
                rec(leg, oid)
    for o in orders:
        if isinstance(o, dict):
            rec(o)
    return out

def _client_version_tag(cid: Any) -> Optional[str]:
    m = re.search(r"-(?:s|c)(v\d+)-", str(cid or ""), flags=re.I)
    return m.group(1).lower() if m else None

def _decision_window(decisions: List[Dict[str, Any]], symbol: str, when: Optional[datetime], seconds: int = 180) -> Optional[Dict[str, Any]]:
    if when is None:
        return None
    if isinstance(decisions, DiskRows):
        row = decisions.select("symbol=? AND stamp>=? AND stamp<=?",
                               (str(symbol or "").upper(), when.timestamp()-seconds, when.timestamp()),
                               order="stamp DESC,seq", limit=1).first()
        if row is not None:
            row["distance_sec"] = round((when-_parse_dt_any(row.get("ts"))).total_seconds(), 3)
        return row
    best = None
    best_abs = None
    for d in decisions:
        if str(d.get("symbol") or "").upper() != str(symbol or "").upper():
            continue
        dt = _parse_dt_any(d.get("ts"))
        if dt is None:
            continue
        # Only information available at or before the fill can explain the decision.
        delta = (when - dt).total_seconds()
        if 0 <= delta <= seconds and (best_abs is None or delta < best_abs):
            best, best_abs = d, delta
    if best is None:
        return None
    x = dict(best)
    x["distance_sec"] = round(float(best_abs or 0.0), 3)
    return x

def _pre_fill_decision_price(decision: Optional[Dict[str, Any]], fill_time: Optional[datetime]) -> float:
    if not decision or fill_time is None:
        return 0.0
    stamp = _parse_dt_any(decision.get("ts"))
    if stamp is None or stamp > fill_time:
        return 0.0
    return _num(decision.get("price"), 0.0)


def _exact_decision(decisions, kind, order):
    oid, cid = order.get("id"), order.get("client_order_id")
    if not oid and not cid:
        return None
    if isinstance(decisions, DiskRows):
        return decisions.first_order_event(kind, oid, cid)
    return next((d for d in decisions if d.get("event_type") == kind and
                 ((cid and d.get("client_order_id") == cid) or (oid and d.get("order_id") == oid))), None)


def _attach_exit_intent(row, event):
    """Report original intent separately from later risk supervision.

    Exact identity does not by itself establish causal timing or a known
    original intent. Preserve older and adopted events as contextual evidence.
    Never replace a separately classified broker protection exit.
    """
    row["exit_risk_event_exact"] = None
    evidence = {"state": "NO_EVENT", "initial_reason": None,
                "supervision_reason": None, "observed_before_or_at_fill": False}
    row["exit_intent_evidence"] = evidence
    if not isinstance(event, dict):
        return
    data = event.get("data")
    if not isinstance(data, dict):
        evidence["state"] = "INVALID_EVENT"
        return
    # An ID match must not conceal a contradictory second ID or symbol.
    symbol = str(row.get("symbol") or "").upper()
    oid, cid = row.get("exit_order_id"), row.get("exit_client_order_id")
    eo, ec = data.get("order_id"), data.get("client_order_id")
    if (not symbol or str(event.get("symbol") or "").upper() != symbol
            or event.get("kind") != "RISK_EXIT"
            or (oid and eo and str(oid) != str(eo))
            or (cid and ec and str(cid) != str(ec))
            or not ((oid and eo and str(oid) == str(eo))
                    or (cid and ec and str(cid) == str(ec)))):
        evidence["state"] = "IDENTITY_CONFLICT"
        return
    row["exit_risk_event_exact"] = event
    stamp = _parse_dt_any(event.get("ts"))
    entry = _parse_dt_any(row.get("entry_time"))
    fill = _parse_dt_any(row.get("exit_time"))
    timely = bool(stamp is not None and entry is not None and fill is not None
                  and entry <= stamp <= fill)
    evidence.update(supervision_reason=data.get("reason"),
                    observed_before_or_at_fill=timely,
                    first_local_reason=data.get("first_local_exit_intent_reason"),
                    latest_reason=data.get("latest_exit_intent_reason"))
    origin = data.get("exit_intent_origin")
    if origin == "ADOPTED_UNKNOWN" or data.get("exit_intent_adopted") is True:
        evidence["state"] = "ADOPTED_UNKNOWN"
        return
    if origin is None:
        evidence["state"] = "LEGACY_UNKNOWN"
        return
    reason = data.get("initial_exit_intent_reason")
    if (origin != "LOCAL_INTENT" or data.get("exit_intent_adopted") is not False
            or not isinstance(reason, str) or not reason
            or reason != data.get("first_local_exit_intent_reason")):
        evidence["state"] = "UNKNOWN"
        return
    evidence["initial_reason"] = reason
    if not timely:
        evidence["state"] = "OUTSIDE_TRADE_WINDOW"
        return
    evidence["state"] = "LOCAL_INTENT"
    # Do not contradict an exact journal match or confirmed protective leg.
    inferred = row.get("exit_reason_inferred")
    if row.get("exit_decision_exact_match"):
        if inferred != reason:
            evidence["state"] = "CONFLICTING_JOURNAL_INTENT"
        return
    if inferred in ("MARKET_EXIT_UNVERIFIED", "BROKER_LIMIT_EXIT"):
        row["exit_reason_inferred"] = reason


def _metric_block(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    if isinstance(rows, DiskRows):
        sql, params = rows._select("pnl,hold")
        count, winners, losers, total, gross_profit, gross_loss, hold_count = rows.store.db.execute(
            "SELECT COUNT(*),COALESCE(SUM(pnl>0),0),COALESCE(SUM(pnl<0),0),COALESCE(SUM(pnl),0),"
            "COALESCE(SUM(CASE WHEN pnl>0 THEN pnl ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN pnl<0 THEN pnl ELSE 0 END),0),COALESCE(SUM(hold>=0),0) FROM (" + sql + ")", params).fetchone()
        median_hold = None
        if hold_count:
            offset = (hold_count-1)//2
            take = 2 if hold_count % 2 == 0 else 1
            middle = rows.store.db.execute("SELECT hold FROM (" + sql + ") WHERE hold>=0 ORDER BY hold LIMIT ? OFFSET ?",
                                           (*params, take, offset)).fetchall()
            median_hold = sum(x[0] for x in middle)/len(middle)
        pf = gross_profit/abs(gross_loss) if gross_loss < 0 else (999.0 if gross_profit > 0 else None)
        return {"trades": count, "winners": winners, "losers": losers,
                "win_rate_pct": round(winners/count*100, 2) if count else None,
                "gross_pnl_usd": round(total, 6), "gross_profit_usd": round(gross_profit, 6),
                "gross_loss_usd": round(gross_loss, 6), "profit_factor": round(pf, 4) if pf is not None else None,
                "avg_win_usd": round(gross_profit/winners, 6) if winners else None,
                "avg_loss_usd": round(gross_loss/losers, 6) if losers else None,
                "expectancy_usd_per_trade": round(total/count, 6) if count else None,
                "median_hold_sec": round(median_hold, 3) if median_hold is not None else None}
    pnls = [_num(r.get("gross_pnl_usd")) for r in rows]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    gross_profit = sum(wins)
    gross_loss = sum(losses)
    pf = (gross_profit / abs(gross_loss)) if gross_loss < 0 else (999.0 if gross_profit > 0 else None)
    holds = [_num(r.get("hold_sec"), -1) for r in rows if _num(r.get("hold_sec"), -1) >= 0]
    med_hold = median(holds) if holds else None
    return {
        "trades": len(rows), "winners": len(wins), "losers": len(losses),
        "win_rate_pct": round((len(wins)/len(rows)*100.0), 2) if rows else None,
        "gross_pnl_usd": round(sum(pnls), 6), "gross_profit_usd": round(gross_profit, 6),
        "gross_loss_usd": round(gross_loss, 6), "profit_factor": round(pf, 4) if pf is not None else None,
        "avg_win_usd": round(sum(wins)/len(wins), 6) if wins else None,
        "avg_loss_usd": round(sum(losses)/len(losses), 6) if losses else None,
        "expectancy_usd_per_trade": round(sum(pnls)/len(rows), 6) if rows else None,
        "median_hold_sec": round(med_hold, 3) if med_hold is not None else None,
    }

def _trade_diagnostics(trades: List[Dict[str, Any]], positions: List[Dict[str, Any]], portfolio_rows: List[Dict[str, Any]], decisions: List[Dict[str, Any]], status: Dict[str, Any], manifest: Dict[str, Any]) -> Dict[str, Any]:
    by_symbol: Dict[str, List[Dict[str, Any]]] = {}
    by_exit: Dict[str, List[Dict[str, Any]]] = {}
    buckets = [(0,30,"<30s"),(30,60,"30-60s"),(60,120,"1-2m"),(120,300,"2-5m"),(300,600,"5-10m"),(600,1800,"10-30m"),(1800,10**12,">30m")]
    by_hold: Dict[str, List[Dict[str, Any]]] = {name: [] for _,_,name in buckets}
    if isinstance(trades, DiskRows):
        by_symbol = {symbol: trades.select("symbol=?", (symbol,)) for symbol in trades.distinct("symbol")}
        by_exit = {kind: trades.select("exit_type=?", (kind,)) for kind in trades.distinct("exit_type")}
        by_hold = {name: trades.select("hold>=? AND hold<?", (lo, hi)) for lo, hi, name in buckets}
    else:
        for t in trades:
            by_symbol.setdefault(str(t.get("symbol") or "?"), []).append(t)
            by_exit.setdefault(str(t.get("exit_type") or "unknown"), []).append(t)
            h = _num(t.get("hold_sec"), -1)
            for lo, hi, name in buckets:
                if lo <= h < hi:
                    by_hold[name].append(t); break
    stop_rows = by_exit.get("stop", [])
    all_losses = abs(sum(min(0.0, _num(t.get("gross_pnl_usd"))) for t in trades))
    stop_losses = abs(sum(min(0.0, _num(t.get("gross_pnl_usd"))) for t in stop_rows))
    if isinstance(decisions, DiskRows):
        bounds = decisions.bounds()
        jstart, jend = (datetime.fromtimestamp(t, timezone.utc) if t is not None else None for t in bounds)
    else:
        dts = [_parse_dt_any(d.get("ts")) for d in decisions]
        dts = [d for d in dts if d is not None]
        jstart, jend = (min(dts), max(dts)) if dts else (None, None)
    period_start = _parse_dt_any(manifest.get("range_start_utc")); period_end = _parse_dt_any(manifest.get("range_end_utc"))
    coverage_sec = max(0.0, (jend-jstart).total_seconds()) if jstart and jend else 0.0
    period_sec = max(1.0, (period_end-period_start).total_seconds()) if period_start and period_end else 1.0
    post_rows = []
    if jstart:
        post_rows = (trades.select("julianday(json_extract(payload,'$.entry_time'))>=julianday(?)", (_iso(jstart),))
                     if isinstance(trades, DiskRows) else
                     [t for t in trades if (_parse_dt_any(t.get("entry_time")) or datetime.min.replace(tzinfo=timezone.utc)) >= jstart])
    open_unrealized = sum(_num(p.get("unrealized_pl")) for p in positions)
    open_intraday = sum(_num(p.get("unrealized_intraday_pl")) for p in positions)
    top_losses = (list(trades.select(order="pnl,seq", limit=10)) if isinstance(trades, DiskRows) else
                  sorted(trades, key=lambda x:_num(x.get("gross_pnl_usd")))[:10])
    top_winners = (list(trades.select(order="pnl DESC,seq", limit=10)) if isinstance(trades, DiskRows) else
                   sorted(trades, key=lambda x:_num(x.get("gross_pnl_usd")), reverse=True)[:10])
    cr = status.get("cloud_runtime") if isinstance(status.get("cloud_runtime"), dict) else {}
    return {
        "all_matched_trades": _metric_block(trades),
        "post_decision_journal_start": _metric_block(post_rows),
        "by_symbol": {k:_metric_block(v) for k,v in sorted(by_symbol.items())},
        "by_exit_type": {k:_metric_block(v) for k,v in sorted(by_exit.items())},
        "by_hold_bucket": {k:_metric_block(v) for k,v in by_hold.items()},
        "stop_exit_loss_share_pct": round(stop_losses/all_losses*100.0, 2) if all_losses else 0.0,
        "top_losses": top_losses, "top_winners": top_winners,
        "open_positions_unrealized_pnl_usd": round(open_unrealized, 6),
        "open_positions_intraday_pnl_usd": round(open_intraday, 6),
        "decision_journal": {
            "rows": len(decisions), "start_utc": _iso(jstart) if jstart else None, "end_utc": _iso(jend) if jend else None,
            "coverage_seconds": round(coverage_sec, 1), "selected_period_seconds": round(period_sec, 1),
            "coverage_ratio_pct": round(min(100.0, coverage_sec/period_sec*100.0), 2),
            "warning": "Detailed decision history may reset on Render Free/redeploy; raw Alpaca orders/fills remain authoritative." if not cr.get("always_on_expected") else None,
        },
        "cloud_runtime": cr,
        "source_health": ((status.get("intelligence") or {}).get("source_health") if isinstance(status.get("intelligence"), dict) else {}),
        "global_risk": ((status.get("intelligence") or {}).get("global_risk") if isinstance(status.get("intelligence"), dict) else None),
        "market_regime": ((status.get("intelligence") or {}).get("regime_label") if isinstance(status.get("intelligence"), dict) else None),
    }

def _bar_dt(bar: Dict[str, Any]) -> Optional[datetime]:
    return _parse_dt_any(bar.get("t") or bar.get("timestamp"))

def _bar_close_at_or_after(bars: List[Dict[str, Any]], target: Optional[datetime], max_delay_sec: int = 180) -> Optional[float]:
    if target is None:
        return None
    best = None
    best_delta = None
    for b in bars:
        dt = _bar_dt(b)
        if dt is None or dt < target:
            continue
        delta = (dt-target).total_seconds()
        if delta > max_delay_sec:
            break
        if best_delta is None or delta < best_delta:
            best_delta = delta; best = _num(b.get("c"), 0.0)
    return best if best and best > 0 else None

def _complete_hold_path(et, xt, ep, xp, sources):
    """Validate selected full holding minutes before lossy chart merging.

    The already-spooled local and historical sources remain independent
    during validation. A second bounded indexed read uses no new API calls
    and does not materialize the whole report or replace original evidence.
    """
    # Only whole minutes inside the actual holding interval. Keep the legacy
    # approximate marks separately and never use a partial exit-minute high
    # as evidence of profit available while the position was open.
    first_full = math.ceil(et.timestamp()/60)*60
    end_full = math.floor(xt.timestamp()/60)*60
    expected = max(0, (end_full-first_full)//60)
    bounded = 0 < expected <= 1440
    interior = {}
    feeds = set()
    problem = None
    if bounded:
        for source in sources:
            if isinstance(source, DiskRows):
                source = source.select("stamp>=? AND stamp<?", (first_full, end_full))
            for bar in source:
                dt = _bar_dt(bar)
                if dt is None:
                    continue
                if bounded and first_full <= dt.timestamp() < end_full:
                    stamp = dt.timestamp()
                    feed = bar.get("audit_feed")
                    values = tuple(_num(bar.get(k), float("nan")) for k in ("o", "h", "l", "c", "v"))
                    o, h, l, close, volume = values
                    if (stamp % 60 or not all(math.isfinite(v) for v in values)
                            or not 0 < l <= min(o, close) <= max(o, close) <= h
                            or volume <= 0):
                        problem = problem or "INVALID_BAR"
                    elif not isinstance(feed, str) or feed not in ("iex", "sip", "delayed_sip", "crypto"):
                        problem = problem or "UNKNOWN_FEED"
                    else:
                        record = (feed, *values)
                        feeds.add(feed)
                        if stamp in interior:
                            previous = interior[stamp]
                            if previous[0] == feed and previous != record:
                                problem = problem or "CONFLICTING_BAR"
                        else:
                            interior[stamp] = record
    state = ("NO_FULL_MINUTES" if not expected else
             "HORIZON_UNSUPPORTED" if not bounded else
             problem or ("MIXED_FEED" if len(feeds) > 1 else
                         "COMPLETE_INTERIOR" if len(interior) == expected else "INCOMPLETE"))
    strict = {"state": state, "feed": next(iter(feeds)) if len(feeds) == 1 else None,
              "expected_minutes": expected, "measured_minutes": len(interior),
              "mfe_pct": None, "mae_pct": None, "positive_profit_giveback_pct": None}
    if state == "COMPLETE_INTERIOR":
        high = max(row[2] for row in interior.values())
        low = min(row[3] for row in interior.values())
        peak_profit = max(0., (high/ep-1.)*100.)
        strict["mfe_pct"] = round(peak_profit, 4)
        strict["mae_pct"] = round(min(0., (low/ep-1.)*100.), 4)
        if xp > 0:
            strict["positive_profit_giveback_pct"] = round(
                max(0., peak_profit-max(0., (xp/ep-1.)*100.)), 4)
    return strict


def _trade_path_stats(trade: Dict[str, Any], bars: List[Dict[str, Any]], *, strict_sources=None) -> Dict[str, Any]:
    et = _parse_dt_any(trade.get("entry_time")); xt = _parse_dt_any(trade.get("exit_time"))
    ep = _num(trade.get("entry_price"), 0.0); xp = _num(trade.get("exit_price"), 0.0)
    if not et or not xt or ep <= 0:
        return {}
    if isinstance(bars, DiskRows):
        bars = bars.select("stamp>=? AND stamp<=?", (et.timestamp(), max(et, xt).timestamp()+60*60+240))
    count = 0
    highest = lowest = None
    targets = {f"entry_outcome_{mins}m_pct": (et+timedelta(minutes=mins), ep) for mins in (5,15,60)}
    if xp > 0:
        targets.update({f"post_exit_{mins}m_pct": (xt+timedelta(minutes=mins), xp) for mins in (5,15,60)})
    outcomes = {}
    for bar in bars:
        dt = _bar_dt(bar)
        if dt is None:
            continue
        if et <= dt <= xt:
            count += 1
            high, low = _num(bar.get("h")), _num(bar.get("l"))
            if high > 0:
                highest = high if highest is None else max(highest, high)
            if low > 0:
                lowest = low if lowest is None else min(lowest, low)
        for key, (target, basis) in targets.items():
            delta = (dt-target).total_seconds()
            if 0 <= delta <= 240 and (key not in outcomes or delta < outcomes[key][0]):
                outcomes[key] = (delta, _num(bar.get("c")), basis)
    out: Dict[str, Any] = {
        "bars_during_hold": count,
        "mfe_pct": round((highest/ep-1.0)*100.0, 4) if highest else None,
        "mae_pct": round((lowest/ep-1.0)*100.0, 4) if lowest else None,
    }
    for key in targets:
        match = outcomes.get(key)
        out[key] = round((match[1]/match[2]-1.0)*100, 4) if match and match[1] > 0 else None
    out["complete_hold_path"] = _complete_hold_path(
        et, xt, ep, xp, strict_sources if strict_sources is not None else (bars,))
    return out

def _fetch_trade_bars(api: Any, trades: List[Dict[str, Any]], manifest: Dict[str, Any], days: int, *, _store=None) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str]]:
    errors: List[str] = []
    syms = sorted({str(t.get("symbol") or "").upper() for t in trades if t.get("symbol")})
    stock = [s for s in syms if "/" not in s]
    crypto = [s for s in syms if "/" in s]
    out: Dict[str, List[Dict[str, Any]]] = {}
    start = str(manifest.get("range_start_utc") or "")
    end = str(manifest.get("range_end_utc") or "")
    limit = max(1200, int(days)*1440 + 1440)
    feed = getattr(getattr(api, "cfg", None), "stock_feed", "iex")
    if feed not in {"iex", "sip", "delayed_sip"}:
        try:
            feed = api.resolve_stock_feed()
        except Exception:
            feed = "iex"
    if _store is not None:
        # Page directly into the spool. The engine's convenience bars() method
        # accumulates every page for every symbol before returning it.
        rows = _store.rows("historical_bars")
        data_base = getattr(getattr(api, "cfg", None), "data_base", None)
        for symbol in syms:
            try:
                if data_base and hasattr(api, "_req"):
                    token = None
                    endpoint = "/v1beta3/crypto/us/bars" if "/" in symbol else "/v2/stocks/bars"
                    for _ in range(1000):
                        params = {"symbols": symbol, "timeframe": "1Min", "limit": 1000,
                                  "start": start, "end": end, "sort": "asc"}
                        if "/" not in symbol:
                            params.update(feed=feed, adjustment="raw")
                        if token:
                            params["page_token"] = token
                        check_report_deadline()
                        result = api._req("GET", f"{data_base}{endpoint}", params=params)
                        check_report_deadline()
                        if not isinstance(result, dict) or not isinstance(result.get("bars", {}), dict):
                            raise RuntimeError("unexpected market-bar response")
                        page = result.get("bars", {}).get(symbol) or []
                        if not isinstance(page, list):
                            raise RuntimeError("unexpected market-bar rows")
                        for bar in page:
                            rows.append({**bar, "symbol": symbol,
                                         "audit_feed": "crypto" if "/" in symbol else feed},
                                        identity=symbol + "|" + str(bar.get("t") or bar.get("timestamp")), replace=True)
                        following = result.get("next_page_token")
                        if not following:
                            break
                        if following == token:
                            raise RuntimeError("market-bar pagination stalled")
                        token = following
                    else:
                        raise RuntimeError("market-bar page limit reached")
                else:
                    # Offline API adapters remain supported, one symbol at a
                    # time. Production Alpaca uses the paged path above.
                    result = (api.crypto_bars([symbol], "1Min", limit, start, end) if "/" in symbol else
                              api.bars([symbol], "1Min", limit, start, end, feed))
                    for bar in (result or {}).get(symbol, []):
                        rows.append({**bar, "symbol": symbol,
                                     "audit_feed": "crypto" if "/" in symbol else feed},
                                    identity=symbol + "|" + str(bar.get("t") or bar.get("timestamp")), replace=True)
                out[symbol] = rows.select("symbol=?", (symbol,), order="stamp,seq")
            except Exception as exc:
                if isinstance(exc, MemoryError) or str(exc).startswith(("REPORT_", "MEMORY_STATUS_UNAVAILABLE")):
                    raise
                errors.append(f"market_bars:{symbol}:{type(exc).__name__}:{str(exc)[:120]}")
        return out, errors
    def chunks(xs: List[str], n: int = 10):
        for i in range(0, len(xs), n): yield xs[i:i+n]
    for chunk in chunks(stock):
        try:
            got = api.bars(chunk, "1Min", limit, start, end, feed)
            if isinstance(got, dict): out.update(got)
        except Exception as exc:
            errors.append(f"stock_bars:{','.join(chunk)}:{type(exc).__name__}:HTTP {getattr(exc, 'status_code', 'unknown')}:feed={feed}")
    for chunk in chunks(crypto):
        try:
            got = api.crypto_bars(chunk, "1Min", limit, start, end)
            if isinstance(got, dict): out.update(got)
        except Exception as exc:
            errors.append(f"crypto_bars:{','.join(chunk)}:{type(exc).__name__}")
    return out, errors

def _shadow_rows(state_dir: str | Path, start_utc: Any, end_utc: Any) -> List[Dict[str, Any]]:
    path = Path(state_dir) / "learning_v3.sqlite"
    if not path.exists():
        return []
    start = str(start_utc or "")
    end = str(end_utc or "")
    try:
        import sqlite3
        with closing(sqlite3.connect(path, timeout=3)) as db, db:
            cols = [x[1] for x in db.execute("PRAGMA table_info(shadow_signals)").fetchall()]
            if not cols:
                return []
            rows = db.execute(
                "SELECT * FROM shadow_signals WHERE julianday(ts)>=julianday(?) AND julianday(ts)<=julianday(?) ORDER BY id", (start, end)
            ).fetchall()
        return [dict(zip(cols, r)) for r in rows]
    except Exception:
        return []


def build_ai_analysis_export(days: int, state_dir: str | Path, bot_version: str, api: Any | None = None, *, output=None):
    """Build ONE uploadable ZIP containing ONE comprehensive AI_ANALYSE.json.

    The payload deliberately contains both precomputed diagnostics and the raw
    sanitized evidence needed to independently recalculate them. The user can
    upload the ZIP as-is; there is no need to unpack 15+ files.
    """
    with ReportStore() as store:
        store.check_resources()
        return _build_ai_analysis_export(days, state_dir, bot_version, api, output=output, store=store)


def _build_ai_analysis_export(days, state_dir, bot_version, api=None, *, output=None, store):
    if api is None:
        cfg = trading_bot.load_cfg()
        api = trading_bot.AlpacaRest(cfg)
    data = _collect_analysis_data(days, state_dir, bot_version, api, store=store)
    manifest = data["manifest"]
    summary = data["summary"]
    account = data["keep_account"]
    positions = data["positions"]
    orders = data["orders"]
    activities = data["activities"]
    history = data["history"]
    status = data["status"]
    control = data["control"]
    execution = data["execution_state"]
    plans = data["trade_plans"]
    decisions = data["decisions"]
    fills = data["fills"]
    fees = data["fees"]
    portfolio_rows = data["portfolio_rows"]
    ledger = data.get("trade_ledger")
    if ledger is None:
        ledger = _trade_ledger(fills)
    store.stage("TRADE_DIAGNOSTICS")
    # Preserve the historical CSV-derived field types without serializing an
    # intermediate archive or keeping duplicate raw byte buffers in memory.
    decisions = _csv_compatible_rows(decisions, inplace=True)
    fills = _csv_compatible_rows(fills)
    fees = _csv_compatible_rows(fees)
    portfolio_rows = _csv_compatible_rows(portfolio_rows)
    del data
    cutoff = _parse_dt_any(manifest.get("range_end_utc"))
    decisions = (decisions.select("stamp<=?", (cutoff.timestamp(),)) if isinstance(decisions, DiskRows) else
                 [d for d in decisions if (_parse_dt_any(d.get("ts")) is not None and _parse_dt_any(d["ts"]) <= cutoff)])
    omap = _flatten_order_map(orders)
    enriched = store.rows("enriched_before_path")
    for t in ledger:
        row = dict(t)
        eo = omap.get(str(row.get("entry_order_id") or ""), {})
        xo = omap.get(str(row.get("exit_order_id") or ""), {})
        et = _parse_dt_any(row.get("entry_time")); xt = _parse_dt_any(row.get("exit_time"))
        entry_dec = _decision_window(decisions, str(row.get("symbol") or ""), et)
        exit_dec = _decision_window(decisions, str(row.get("symbol") or ""), xt)
        entry_exact = _exact_decision(decisions, "ENTRY", eo)
        exit_exact = _exact_decision(decisions, "EXIT_REQUEST", xo)
        entry_dec = entry_exact or entry_dec
        exit_dec = exit_exact or exit_dec
        legs = eo.get("legs") or []
        tp_leg = next((x for x in legs if str(x.get("order_type") or x.get("type") or "").lower()=="limit" and str(x.get("side") or "").lower()=="sell"), {}) if isinstance(legs,list) else {}
        sl_leg = next((x for x in legs if str(x.get("order_type") or x.get("type") or "").lower()=="stop" and str(x.get("side") or "").lower()=="sell"), {}) if isinstance(legs,list) else {}
        exit_type = str(xo.get("order_type") or xo.get("type") or "unknown").lower()
        # Missing order metadata must not be classified as a bot market exit.
        inferred = {"stop": "BROKER_STOP", "limit": "BROKER_LIMIT_EXIT",
                    "market": "MARKET_EXIT_UNVERIFIED"}.get(exit_type, "UNKNOWN_EXIT")
        if exit_type == "limit" and tp_leg.get("id") and tp_leg.get("id") == xo.get("id"):
            inferred = "BROKER_TAKE_PROFIT"
        if exit_exact and exit_exact.get("exit_reason"):
            inferred = str(exit_exact.get("exit_reason"))
        # Exact IDs identify the order, but a post-fill journal row is not a
        # valid pre-execution reference price. Context-only matches are also
        # not proof of a decision price; keep the original evidence separately.
        edp = _pre_fill_decision_price(entry_exact, et)
        xdp = _pre_fill_decision_price(exit_exact, xt)
        ep = _num(row.get("entry_price"), 0.0); xp = _num(row.get("exit_price"), 0.0)
        row.update({
            "entry_order_type": eo.get("order_type") or eo.get("type"),
            "entry_order_class": eo.get("order_class"),
            "entry_client_order_id": eo.get("client_order_id"),
            "entry_version_tag": _client_version_tag(eo.get("client_order_id")),
            "planned_take_profit_price": tp_leg.get("limit_price"),
            "planned_stop_price": sl_leg.get("stop_price"),
            "exit_order_type": xo.get("order_type") or xo.get("type"),
            "exit_type": exit_type,
            "exit_reason_inferred": inferred,
            "exit_order_class": xo.get("order_class"),
            "exit_client_order_id": xo.get("client_order_id"),
            "exit_version_tag": _client_version_tag(xo.get("client_order_id")),
            "entry_decision_nearest": entry_dec,
            "exit_decision_nearest": exit_dec,
            "entry_decision_exact_match": entry_exact is not None,
            "exit_decision_exact_match": exit_exact is not None,
            "entry_slippage_vs_decision_bps": round((ep/edp-1.0)*10000.0, 3) if ep>0 and edp>0 else None,
            "exit_slippage_vs_decision_bps": round((xp/xdp-1.0)*10000.0, 3) if xp>0 and xdp>0 else None,
        })
        enriched.append(row)
    store.stage("MARKET_PATHS")
    trade_bars, bar_errors = _fetch_trade_bars(api, enriched, manifest, days, _store=store)
    store.stage("RUNTIME_AUDIT")
    evidence = runtime_evidence(store, state_dir, manifest.get("range_start_utc"), manifest.get("range_end_utc"))
    store.stage("TRADE_DIAGNOSTICS")
    path_sources = {}
    strict_path_sources = {}
    for symbol in {str(t.get("symbol") or "").upper() for t in enriched}:
        historical = trade_bars.get(symbol) or []
        local = evidence["bars"].get(symbol) or []
        strict_path_sources[symbol] = (local, historical)
        combined = store.rows("combined_bars").select("symbol=?", (symbol,), order="stamp,seq")
        for source in (local, historical):
            for bar in source:
                bar = {**bar, "symbol": symbol}
                combined.append(bar, identity=symbol + "|" + str(bar.get("t") or bar.get("timestamp")), replace=True)
        trade_bars[symbol] = combined
        path_sources[symbol] = {"historical_bars": len(historical), "local_bars": len(local),
                                "combined_bars": len(combined)}
    completed = store.rows("completed_trades")
    for row in enriched:
        symbol = str(row.get("symbol") or "").upper()
        row["market_path"] = _trade_path_stats(
            row, trade_bars.get(symbol, []), strict_sources=strict_path_sources.get(symbol, ()))
        risk_event = evidence["events"].first_order_event(
            "RISK_EXIT", row.get("exit_order_id"), row.get("exit_client_order_id"), latest_sequence=True)
        _attach_exit_intent(row, risk_event)
        completed.append(row)
    enriched = completed
    diagnostics = _trade_diagnostics(enriched, positions if isinstance(positions,list) else [], portfolio_rows, decisions, status, manifest)
    diagnostics["market_path_errors"] = bar_errors
    diagnostics["path_data_coverage"] = path_sources
    diagnostics["storage_health"] = storage_health(state_dir)
    diagnostics["storage_backup"] = backup_health(state_dir)
    diagnostics["broker_history"] = status.get("broker_history", {})
    diagnostics["fill_matching_coverage"] = summary.get("fill_matching_coverage", {})
    usd_fees = sum(_num(f.get("net_amount")) for f in fees if str(f.get("currency") or "").upper()=="USD")
    diagnostics["recorded_costs"] = {"usd_fee_cashflows":round(usd_fees,6),
        "gross_plus_recorded_usd_fee_cashflows":round(sum(_num(t.get("gross_pnl_usd")) for t in enriched)+usd_fees,6),
        "non_usd_fee_rows":sum(1 for f in fees if str(f.get("currency") or "").upper()!="USD"),
        "note":"Account fee posting period may differ from trade period. Non-USD fees are not converted or assumed zero."}
    diagnostics["by_entry_version"] = {
        version: _metric_block(enriched.select("version=?", (version,)))
        for version in enriched.distinct("version")}
    store.stage("SHADOW_HISTORY")
    shadow_rows = store.add("shadow", journal_rows(state_dir, "shadow_signals", manifest.get("range_start_utc"),
                                                  manifest.get("range_end_utc"), manifest["errors"]))
    shadow_summary: Dict[str, Any] = {}
    for model in (m for m in shadow_rows.distinct("model") if m):
        count = wins = 0
        total = 0.0
        for row in shadow_rows.select("model=?", (model,)):
            if row.get("outcome_15m") is not None:
                value = _num(row["outcome_15m"])
                count += 1; wins += int(value > 0); total += value
        if count:
            shadow_summary[model] = {
                "samples": count,
                "win_rate_pct": round(wins / count * 100.0, 2),
                "avg_return_bps": round(total / count * 10000.0, 3),
            }
        else:
            shadow_summary[model] = {"samples": 0, "win_rate_pct": None, "avg_return_bps": None}
    diagnostics["champion_challenger"] = shadow_summary
    store.stage("BROKER_ARCHIVE")
    archive = broker_evidence(store, state_dir, manifest.get("range_start_utc"), manifest.get("range_end_utc"))
    diagnostics["api_history_complete"] = not bool(manifest.get("api_errors", manifest.get("errors")))
    diagnostics["evidence_read_complete"] = not bool(manifest.get("errors") or evidence["errors"] or archive.get("warning"))
    coverage_warning = diagnostics.get("decision_journal", {}).get("warning")
    payload = {
        "format": "TradingBot-AI-Audit-v3",
        "meta": manifest,
        "executive_summary": summary,
        "diagnostics": diagnostics,
        "analysis_limitations": [x for x in [
            coverage_warning,
            "Portfolio equity includes unrealized P/L and cash/account movements; matched fills are used for execution P/L.",
            "Fees are included only when Alpaca exposes them as account activities; gross trade P/L is kept separate.",
            "Nearest decisions are pre-fill contextual evidence only. Slippage versus decision is reported only for an exact order-linked decision timestamped at or before the fill.",
            ("Historical 1-minute path data had fetch errors: " + "; ".join(bar_errors)) if bar_errors else None
        ] if x],
        "completed_trades": enriched,
        "open_positions": positions,
        "account_snapshot": account,
        "portfolio_history_raw": history,
        "portfolio_history_rows": portfolio_rows,
        "orders_raw": orders,
        "fills_raw": fills,
        "activities_raw": activities,
        "fees_raw": fees,
        "bot_decisions_raw": decisions,
        "shadow_challenger_raw": shadow_rows,
        "status_snapshot": status,
        "control_snapshot": control,
        "execution_state": execution,
        "trade_plans": plans,
        "runtime_events": evidence["events"],
        "local_market_bars": evidence["bars"],
        "audit_read_errors": evidence["errors"],
        "broker_archive": archive,
        "model_limitations": "P(up) is a directional model, not a validated probability of TP before SL. EV is hypothetical; time/signal exits may differ.",
        "market_path_note": "MFE/MAE use 1-minute bars, not tick paths; missing data remains null. Local fallback may have gaps. Complete hold paths require all interior minutes, positive volume, valid OHLC and one known feed. Local and retrieved reference series are checked before their legacy display merge; contradictory selected bars are not silently replaced. Partial endpoint minutes are excluded. Retrieved/revised reference highs are not executable prices. The positive-profit giveback is a descriptive comparison with the actual exit price.",
    }
    ai_manifest = dict(manifest)
    ai_manifest["export_schema"] = "tradingbot-ai-audit-v3"
    ai_manifest["single_upload_file"] = True
    ai_manifest["compression"] = "deflate-fast"
    ai_manifest["inside_zip"] = ["AI_ANALYSE.json"]
    ai_manifest["build_id"] = status.get("build_id")
    ai_manifest["server_started_at_utc"] = status.get("server_started_at_utc")
    ai_manifest["working_data_storage"] = "temporary_disk_sqlite"
    ai_manifest["memory_policy"] = {"sqlite_cache_kib": 512, "market_bar_page_rows": 1000,
                                    "minimum_headroom_mib": 64, "partial_report_on_resource_pressure": False}
    payload["meta"] = ai_manifest
    out = output if output is not None else io.BytesIO()
    store.stage("ZIP_WRITING")
    # Ordinary ZIP/DEFLATE remains lossless. Prefer the fastest compression
    # level on the shared low-CPU trading service; do not omit any evidence.
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        _write_json_member(zf, "AI_ANALYSE.json", payload)
    return (out.getvalue() if output is None else out), ai_manifest


def build_ai_analysis_export_file(days, state_dir, bot_version, api=None):
    """Return an anonymous disk-backed ZIP; closing it automatically frees disk.

    The HTTP response owns the handle after a successful build. An exception
    closes it here, and the OS also removes it if the process terminates.
    """
    output = tempfile.TemporaryFile(mode="w+b")
    try:
        _, manifest = build_ai_analysis_export(days, state_dir, bot_version, api=api, output=output)
        output.seek(0)
        return output, manifest
    except BaseException:
        output.close()
        raise


