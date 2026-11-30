"""Compact, authenticated PAPER broker export, independent of trading decisions.

Reads existing broker APIs only. Never submits orders or reads credential fields.
An incomplete endpoint is reported explicitly instead of silently returning zero.
"""
from datetime import datetime, timedelta, timezone
from trade_export import _fetch_orders, _fetch_activities, _parse_ts, _iso
from broker_history import clean_order

PAPER = "https://paper-api.alpaca.markets"
ACCOUNT_FIELDS = {"status","currency","cash","equity","portfolio_value","last_equity","buying_power","created_at","trading_blocked","account_blocked","crypto_status"}
ACTIVITY_FIELDS = {"id","activity_type","activity_sub_type","type","order_id","order_status","transaction_time","created_at","date","symbol","side","qty","cum_qty","leaves_qty","price","net_amount","per_share_amount","currency","status","commission","fee"}
POSITION_FIELDS = {"symbol","asset_class","exchange","qty","side","avg_entry_price","market_value","cost_basis","unrealized_pl","unrealized_plpc","current_price","qty_available"}

def _select(row, fields):
    return {k: v for k,v in row.items() if k in fields}

def _order(row):
    out = clean_order(row)
    for k in ("notional", "commission", "fee", "extended_hours"):
        if k in row:
            out[k] = row[k]
    if isinstance(row.get("legs"), list):
        out["legs"] = [_order(x) for x in row["legs"] if isinstance(x,dict)]
    return out

def build_broker_export(api, period="all", now=None):
    if not api.cfg.paper or api.cfg.trading_base.rstrip("/") != PAPER:
        raise PermissionError("PAPER endpoint required")
    now = now or datetime.now(timezone.utc)
    errors = {}
    account = api.account()
    if not isinstance(account,dict) or not account.get("status"):
        raise ValueError("Unverified PAPER account response")
    created = _parse_ts(account.get("created_at"))
    if period == "all":
        since = created if created and created <= now else now-timedelta(days=365)
        if created is None or created > now:
            errors["coverage"] = "Account creation time unavailable; requested last 365 days only."
    elif period in ("90","365"):
        since = now-timedelta(days=int(period))
        if created and since < created <= now:
            since = created
    else:
        raise ValueError("Invalid period")
    orders, activities, positions = [], [], []
    try:
        orders = [_order(o) for o in _fetch_orders(api,since,until=now) if isinstance(o,dict)]
    except Exception as exc:
        errors["orders"] = type(exc).__name__ + ": history not verified"
    try:
        activities = [_select(a,ACTIVITY_FIELDS) for a in _fetch_activities(api,since,now) if isinstance(a,dict)]
    except Exception as exc:
        errors["activities"] = type(exc).__name__ + ": history not verified"
    try:
        rows = api.positions()
        if not isinstance(rows,list):
            raise ValueError("Invalid positions response")
        positions = [_select(p,POSITION_FIELDS) for p in rows if isinstance(p,dict)]
    except Exception as exc:
        errors["positions"] = type(exc).__name__
    fills = [a for a in activities if a.get("activity_type") == "FILL"]
    def ids(rows):
        return {o.get("id") for o in rows} | {i for o in rows for i in ids(o.get("legs") or [])}
    known = ids(orders)
    missing = sorted({str(a["order_id"]) for a in fills if a.get("order_id")} - known)
    return {"format":"TradingBot-PAPER-broker-history-v1","paper":True,"broker_endpoint":PAPER,
            "range_start_utc":_iso(since),"range_end_utc":_iso(now),"requested_period":period,
            "complete":not errors,"errors":errors,
            "counts":{"orders":len(orders),"fill_events":len(fills),"activities":len(activities),"positions":len(positions)},
            "missing_order_ids_for_fills":missing,
            "notes":["Orders are paged by submission timestamp; fill activities can refer to older orders.",
                     "Account history is limited to records returned by the broker; manual and automated orders are both included.",
                     "Fill events are not round trips and may be partial; reconcile fees separately."],
            "account":_select(account,ACCOUNT_FIELDS),"positions":positions,"orders":orders,"activities":activities,"fills":fills}
