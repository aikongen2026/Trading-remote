"""Read-only trade/data health diagnostics; no orders or API requests."""
from datetime import datetime, timezone
import math

def stamp(value):
    try:
        if isinstance(value, (int, float)):
            return float(value) if math.isfinite(value) else None
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None

def quote_health(bid, ask, timestamp, now, max_age):
    t = stamp(timestamp)
    age = now - t if t is not None else None
    try:
        b, a = float(bid), float(ask)
        valid = math.isfinite(b) and math.isfinite(a) and 0 < b <= a
    except (ValueError, TypeError, OverflowError):
        valid = False
    return {"fresh": bool(valid and age is not None and -2 <= age <= max_age),
            "age_sec": round(age, 3) if age is not None else None,
            "limit_sec": max_age, "valid_book": valid}

def bar_health(bars, now, timeframe_sec):
    last = bars[-1] if bars else {}
    t = stamp(last.get("t") or last.get("timestamp"))
    age = now - t if t is not None else None
    limit = max(180, timeframe_sec * 3)
    return {"fresh": bool(age is not None and -2 <= age <= limit),
            "age_sec": round(age, 3) if age is not None else None, "limit_sec": limit}

def order_activity(orders, now, broker_fresh, *, history_may_be_capped=False):
    # Cached broker orders only. Count filled orders rather than every fill event.
    # Missing broker data must not be reported as a confirmed zero.
    if not broker_fresh:
        return {"broker_fresh": False, "orders_24h": None, "filled_orders_24h": None, "last_fill_utc": None}
    unique = {str(o["id"]): o for o in orders if isinstance(o, dict) and o.get("id")}
    new = filled = 0
    last = None
    for o in unique.values():
        t = stamp(o.get("created_at") or o.get("submitted_at"))
        if t is not None and 0 <= now-t <= 86400:
            new += 1
        ft = stamp(o.get("filled_at"))
        if str(o.get("status") or "").lower() == "filled" and ft is not None and ft <= now:
            last = max(last, ft) if last is not None else ft
            if now-ft <= 86400:
                filled += 1
    return {"broker_fresh": True, "orders_24h": new, "filled_orders_24h": filled,
            "last_fill_utc": datetime.fromtimestamp(last, timezone.utc).isoformat() if last is not None else None,
            "history_may_be_capped": bool(history_may_be_capped or len(unique) >= 500)}


def stale_broker_supervision(positions):
    """Report unverified stock holdings, without any execution or API side effects."""
    result = {"actions": {}, "unknown_positions": [], "missing_protection": [],
              "unmanaged_positions": {}, "broker_data_fresh": False}
    for pos in positions if isinstance(positions, list) else []:
        if not isinstance(pos, dict):
            continue
        symbol = str(pos.get("symbol") or "").upper()
        if not symbol or "/" in symbol or str(pos.get("asset_class") or "").lower() == "crypto" or str(pos.get("exchange") or "").upper() == "CRYPTO":
            continue
        try:
            qty = float(pos.get("qty") or 0)
        except (ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(qty) and qty > 0:
            result["unknown_positions"].append(symbol)
            result["unmanaged_positions"][symbol] = {"qty": qty, "protection_status": "BROKER_DATA_STALE",
                                                      "open_stop_orders": None, "open_stop_qty": None}
    return result
