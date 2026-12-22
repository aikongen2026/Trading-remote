"""Read-only public history view (/api/historikk): Alpaca PAPER equity over time and orders.

Whitelisted fields only. No ids, keys, account numbers or other secrets. Never
places or changes orders. Result is cached and size-bounded to keep traffic low.
"""
from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from typing import Any, Callable, Dict, List

CACHE_SECONDS = 600
MAX_ORDERS = 300
MAX_POINTS = 400
_ORDER_FIELDS = ("symbol", "side", "type", "status", "qty", "filled_qty", "filled_avg_price",
                 "submitted_at", "filled_at")
_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def _clean(v: Any, limit: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9_:./+ -]", "", str(v))[:limit]


def _slim_order(o: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: _clean(o[k]) for k in _ORDER_FIELDS if o.get(k) not in (None, "")}
    m = re.match(r"(tbp-[a-z]+)-", str(o.get("client_order_id") or ""))
    out["source"] = m.group(1) if m else "other"
    return out


def equity_series(history: Dict[str, Any]) -> List[List[Any]]:
    rows = []
    for t, e in zip((history or {}).get("timestamp") or [], (history or {}).get("equity") or []):
        try:
            e = float(e)
            if e > 0:
                rows.append([datetime.fromtimestamp(float(t), UTC).strftime("%Y-%m-%d"), round(e, 2)])
        except (TypeError, ValueError, OSError):
            continue
    return rows


def equity_summary(rows: List[List[Any]]) -> Dict[str, Any]:
    if not rows:
        return {"available": False}
    first, last = rows[0][1], rows[-1][1]
    peak, max_dd = rows[0][1], 0.0
    for _, e in rows:
        peak = max(peak, e)
        max_dd = min(max_dd, e / peak - 1)
    return {"available": True, "first_day": rows[0][0], "last_day": rows[-1][0], "start_equity": first,
            "last_equity": last, "change_usd": round(last - first, 2), "change_pct": round((last / first - 1) * 100, 2),
            "peak_equity": peak, "max_drawdown_pct": round(max_dd * 100, 2)}


def order_history(orders: List[Dict[str, Any]]) -> Dict[str, Any]:
    filled = [o for o in orders if str(o.get("status")) == "filled"]
    filled.sort(key=lambda o: str(o.get("filled_at") or ""), reverse=True)
    aep = [o for o in filled if str(o.get("symbol")) == "AEP"]
    first = min((str(o.get("submitted_at") or "") for o in orders if o.get("submitted_at")), default=None)
    return {"orders_total": len(orders), "filled_total": len(filled), "oldest_order": first,
            "aep_filled": [_slim_order(o) for o in aep][:20],
            "recent_filled": [_slim_order(o) for o in filled[:MAX_ORDERS]]}


def build(fetch_history: Callable[[], Dict[str, Any]], fetch_orders: Callable[[], List[Dict[str, Any]]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"ok": True, "paper_only": True,
                           "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        rows = equity_series(fetch_history())
        out["equity"] = equity_summary(rows)
        out["equity_daily"] = rows[-MAX_POINTS:]
    except Exception as exc:  # class name only: never echo URLs or headers
        out["equity_error"] = type(exc).__name__
    try:
        out["orders"] = order_history([o for o in fetch_orders() if isinstance(o, dict)])
    except Exception as exc:
        out["orders_error"] = type(exc).__name__
    out["ok"] = "equity" in out or "orders" in out
    return out


def cached_build(make_api: Callable[[], Any], ttl: float = CACHE_SECONDS) -> Dict[str, Any]:
    if _CACHE["data"] is not None and time.time() - _CACHE["at"] < ttl:
        return _CACHE["data"]
    import control_summary
    api = make_api()
    try:
        data = build(
            lambda: api.portfolio_history("1A", "1D", continuous=False),
            lambda: control_summary.fetch_all_orders(
                lambda p: api._req("GET", f"{api.cfg.trading_base}/v2/orders", params=p)),
        )
    finally:
        try:
            api.s.close()
        except Exception:
            pass
    if data.get("ok"):
        _CACHE.update(at=time.time(), data=data)
    return data
