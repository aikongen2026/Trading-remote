"""Read-only public summary for the fixed controls (/api/kontroll).

Whitelisted fields only: trend-engine decisions from the status snapshot and
the last 24h of Alpaca PAPER orders/positions. No ids, keys, account numbers
or other secrets are ever copied. Never places or changes orders.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List

_ORDER_FIELDS = ("symbol", "side", "type", "status", "qty", "filled_qty", "filled_avg_price",
                 "limit_price", "submitted_at", "filled_at", "canceled_at", "expired_at", "failed_at")
_POS_FIELDS = ("symbol", "qty", "side", "market_value", "unrealized_pl", "unrealized_plpc")
_CLOSED = {"filled", "canceled", "expired", "replaced", "done_for_day"}
_PENDING = {"new", "accepted", "pending_new", "partially_filled", "pending_cancel", "pending_replace",
            "held", "accepted_for_bidding", "stopped", "calculated"}


def _clean(v: Any, limit: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9_:./+ -]", "", str(v))[:limit]


def _order(o: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: _clean(o[k]) for k in _ORDER_FIELDS if o.get(k) not in (None, "")}
    coid = str(o.get("client_order_id") or "")
    m = re.match(r"(tbp-[a-z]+)-", coid)
    out["source"] = m.group(1) if m else "other"
    return out


def _pos(p: Dict[str, Any]) -> Dict[str, Any]:
    return {k: _clean(p[k]) for k in _POS_FIELDS if p.get(k) not in (None, "")}


def _engine(block: Any) -> Dict[str, Any]:
    if not isinstance(block, dict):
        return {}
    ev = block.get("last_event") if isinstance(block.get("last_event"), dict) else {}
    keep = ("at", "event", "bar_day", "entries", "exits", "held", "blocked", "pnl", "regime", "week")
    return {"killed": bool(block.get("killed")), "decided_utc_day": block.get("decided_utc_day"),
            "decided_week": block.get("decided_week"), "owned": list(block.get("owned") or [])[:20],
            "budget_usd": block.get("budget_usd"),
            "last_event": {k: ev[k] for k in keep if k in ev}}


def build_control_summary(status: Dict[str, Any], fetch_orders: Callable[[str], List[Dict[str, Any]]] | None = None,
                          fetch_positions: Callable[[], List[Dict[str, Any]]] | None = None,
                          now: datetime | None = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    shadow = status.get("trend_shadow") if isinstance(status.get("trend_shadow"), dict) else {}
    out: Dict[str, Any] = {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "crypto_trend_paper": _engine(status.get("crypto_trend_paper")),
        "stock_trend_paper": _engine(status.get("stock_trend_paper")),
        "trend_shadow": {"days": shadow.get("days"), "last": shadow.get("last") or {}},
    }
    since = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        orders = [_order(o) for o in (fetch_orders(since) if fetch_orders else []) if isinstance(o, dict)]
        out["orders_24h"] = {
            "since": since, "total": len(orders),
            "rejected": [o for o in orders if o.get("status") == "rejected"],
            "pending": [o for o in orders if o.get("status") in _PENDING],
            "filled": [o for o in orders if o.get("status") == "filled"],
            "other_count": sum(1 for o in orders if o.get("status") in {"canceled", "expired", "replaced", "done_for_day"}),
        }
        out["positions"] = [_pos(p) for p in (fetch_positions() if fetch_positions else []) if isinstance(p, dict)]
        out["alpaca_ok"] = True
    except Exception as exc:  # error class only: never echo URLs or headers
        out["alpaca_ok"] = False
        out["alpaca_error"] = type(exc).__name__
    return out


_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def cached_summary(status: Dict[str, Any], make_api: Callable[[], Any], ttl: float = 60.0) -> Dict[str, Any]:
    if _CACHE["data"] is not None and time.time() - _CACHE["at"] < ttl:
        return _CACHE["data"]
    api = None

    def get_api():
        nonlocal api
        if api is None:
            api = make_api()
        return api

    def orders(since):
        a = get_api()
        return a._req("GET", f"{a.cfg.trading_base}/v2/orders",
                      params={"status": "all", "limit": 200, "direction": "desc", "after": since})

    try:
        data = build_control_summary(status, orders, lambda: get_api().positions())
    finally:
        if api is not None:
            try:
                api.s.close()
            except Exception:
                pass
    _CACHE.update(at=time.time(), data=data)
    return data
