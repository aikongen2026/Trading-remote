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
    keep = ("at", "event", "bar_day", "entries", "exits", "held", "blocked", "pnl", "regime", "week", "signal", "action")
    return {"killed": bool(block.get("killed")), "decided_utc_day": block.get("decided_utc_day"),
            "decided_week": block.get("decided_week"), "owned": list(block.get("owned") or [])[:20],
            "budget_usd": block.get("budget_usd"),
            "last_event": {k: ev[k] for k in keep if k in ev}}


def _is_crypto(o: Dict[str, Any]) -> bool:
    return str(o.get("asset_class") or "").lower() == "crypto" or "/" in str(o.get("symbol") or "")


def trade_counts(orders: List[Dict[str, Any]], now: datetime | None = None) -> Dict[str, Any]:
    """Count executed (filled) orders per asset class: today (UTC), last 7 days and total."""
    now = now or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: Dict[str, Any] = {k: {"today": 0, "week": 0, "total": 0, "buys": 0, "sells": 0} for k in ("stocks", "crypto")}
    first = None
    for o in orders:
        if not isinstance(o, dict) or o.get("status") != "filled":
            continue
        b = out["crypto" if _is_crypto(o) else "stocks"]
        when = str(o.get("filled_at") or o.get("submitted_at") or "")
        b["total"] += 1
        if o.get("side") in ("buy", "sell"):
            b["buys" if o["side"] == "buy" else "sells"] += 1
        if when[:10] == today:
            b["today"] += 1
        if when >= week_ago:
            b["week"] += 1
        if when and (first is None or when < first):
            first = when
    out["first_fill"] = first[:10] if first else None
    return out


def build_control_summary(status: Dict[str, Any], fetch_orders: Callable[[str], List[Dict[str, Any]]] | None = None,
                          fetch_positions: Callable[[], List[Dict[str, Any]]] | None = None,
                          now: datetime | None = None,
                          fetch_all_orders: Callable[[], List[Dict[str, Any]]] | None = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    shadow = status.get("trend_shadow") if isinstance(status.get("trend_shadow"), dict) else {}
    out: Dict[str, Any] = {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "read_only": True,
        "crypto_trend_paper": _engine(status.get("crypto_trend_paper")),
        "stock_trend_paper": _engine(status.get("stock_trend_paper")),
        "spy_shelf": _engine(status.get("spy_shelf")),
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
        positions = [p for p in (fetch_positions() if fetch_positions else []) if isinstance(p, dict)]
        out["positions"] = [_pos(p) for p in positions]
        n_crypto = sum(1 for p in positions if _is_crypto(p))
        out["open_positions"] = {"stocks": len(positions) - n_crypto, "crypto": n_crypto, "total": len(positions)}
        out["alpaca_ok"] = True
        if fetch_all_orders is not None:
            try:  # totals are best effort: never fail the whole summary
                out["trades"] = trade_counts(fetch_all_orders(), now)
            except Exception as exc:
                out["trades_error"] = type(exc).__name__
    except Exception as exc:  # error class only: never echo URLs or headers
        out["alpaca_ok"] = False
        out["alpaca_error"] = type(exc).__name__
    return out


_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_ALL_PAGES = 20  # 20 x 500 orders is far above what the paper account has traded


def fetch_all_orders(req: Callable[[Dict[str, Any]], List[Dict[str, Any]]], pages: int = _ALL_PAGES) -> List[Dict[str, Any]]:
    """Page through all Alpaca orders (newest first) with the `until` cursor. Read only."""
    out: List[Dict[str, Any]] = []
    until = None
    for _ in range(pages):
        params: Dict[str, Any] = {"status": "all", "limit": 500, "direction": "desc"}
        if until:
            params["until"] = until
        batch = [o for o in req(params) if isinstance(o, dict)]
        out.extend(batch)
        if len(batch) < 500:
            break
        nxt = str(batch[-1].get("submitted_at") or "")
        if not nxt or nxt == until:
            break
        until = nxt
    return out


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

    def all_orders():
        a = get_api()
        return fetch_all_orders(lambda params: a._req("GET", f"{a.cfg.trading_base}/v2/orders", params=params))

    try:
        data = build_control_summary(status, orders, lambda: get_api().positions(), fetch_all_orders=all_orders)
    finally:
        if api is not None:
            try:
                api.s.close()
            except Exception:
                pass
    _CACHE.update(at=time.time(), data=data)
    return data
