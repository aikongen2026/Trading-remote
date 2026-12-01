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


def canonical_bar(row):
    """One completed-price record per real UTC timestamp, independent of ISO spelling."""
    if not isinstance(row, dict):
        return None
    t = stamp(row.get("t") or row.get("timestamp"))
    try:
        if t is None or t <= 0:
            return None
        prices = {k: float(row[k]) for k in ("o", "h", "l", "c")}
        if not all(math.isfinite(v) and v > 0 for v in prices.values()):
            return None
        if prices["l"] > min(prices["o"], prices["c"]) or prices["h"] < max(prices["o"], prices["c"]):
            return None
        out = dict(row)
        out.update(prices, t=datetime.fromtimestamp(t, timezone.utc).isoformat())
        return out
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def canonical_bars(rows, limit=0):
    by_time = {}
    for row in rows or []:
        bar = canonical_bar(row)
        if bar is not None:
            by_time[stamp(bar["t"])] = bar
    ordered = [by_time[t] for t in sorted(by_time)]
    return ordered[-limit:] if limit > 0 else ordered


def same_bar_price(left, right):
    if left is None or right is None:
        return False
    return all(left.get(k) == right.get(k) for k in ("o", "h", "l", "c", "v"))


def order_audit(orders, positions, now, broker_fresh):
    """Broker snapshot diagnostics; never attribute or modify a position."""
    if not broker_fresh:
        return {"verified": False}
    unique = {str(o["id"]): o for o in orders if isinstance(o, dict) and o.get("id")}
    recent = []
    for o in unique.values():
        t = stamp(o.get("updated_at") or o.get("created_at") or o.get("submitted_at"))
        if t is not None and 0 <= now-t <= 86400:
            recent.append(o)
    client_ids = {}
    for o in unique.values():
        cid = o.get("client_order_id")
        if cid:
            client_ids.setdefault(str(cid), set()).add(str(o["id"]))
    return {"verified": True, "rejected_24h": sum(o.get("status") == "rejected" for o in recent),
            "partially_filled_open": sum(o.get("status") == "partially_filled" for o in unique.values()),
            "duplicate_client_ids": sum(len(ids)>1 for ids in client_ids.values()),
            "broker_positions": len(positions), "snapshot_order_count": len(unique),
            "note": "Snapshot only; not a full execution/ownership audit."}


def entry_control_allows(control, market, expected_mode, *, research_entry=False):
    """Recheck current user controls directly before submitting a new entry."""
    return (isinstance(control, dict) and control.get("armed") is True
            and not control.get("paused") and not control.get("kill") and not control.get("test_mode")
            and (not research_entry or (control.get("paper_edge_research", True) is True and control.get("activity_profile", "active") == "active"))
            and control.get("market_mode", "auto") == expected_mode
            and expected_mode in (("auto", "stocks") if market == "STOCK" else ("auto", "crypto")))


def stock_rank_tier(fresh, spread_ok, signal, intelligence_allowed, plan_allowed):
    """Prioritize existing qualified signals without changing any entry gate."""
    if not fresh or not spread_ok or signal <= 0:
        return 0
    return 2 if intelligence_allowed and plan_allowed else 1


def rank_gate_summary(symbols_state):
    """Independent diagnostics; never feeds order decisions."""
    from collections import Counter
    failures, first, strategies = Counter(), Counter(), {}
    positive = 0
    for symbol, state in symbols_state.items():
        debug = state.get("debug") or {}
        trace = debug.get("rank_gate_trace")
        if not trace or not trace.get("positive") or (state.get("pos_qty") or 0) > 0:
            continue
        positive += 1
        strategy = str(debug.get("effective_strategy") or "unknown")
        group = strategies.setdefault(strategy, Counter())
        group["positive"] += 1
        first[str(state.get("action") or "NONE").split(":")[0]] += 1
        for gate in ("fresh", "spread_ok", "score_ok", "intel_ok", "edge_ok"):
            if not trace.get(gate):
                failures[gate] += 1
                group["fail_"+gate] += 1
        if not debug.get("universe_active"):
            failures["universe"] += 1
            group["fail_universe"] += 1
        if all(trace.get(k) for k in ("fresh", "spread_ok", "intel_ok", "edge_ok")):
            group["rank_qualified"] += 1
    return {"positive_flat_stocks": positive, "independent_failures": dict(failures),
            "first_actions": dict(first), "by_strategy": {k:dict(v) for k,v in strategies.items()}}

def paper_stock_research_selection(rows, fraction=5/7):
    """Target 45/63 positive signals without replacing hard execution gates.

    Strict passes never lose admission. Rank only plans already permitted by
    the bounded research policy. No fabricated positives, no order quota.
    """
    positive = [(s, r) for s, r in rows.items()
                if r[4] > 0 and float(r[0].get("pos_qty") or 0) <= 0]
    target = math.ceil(len(positive) * fraction)
    strict = [(s, r) for s, r in positive if r[6] is not None and r[6].strict_allowed]
    research = [(s, r) for s, r in positive if r[6] is not None
                and r[6].allowed and r[6].entry_policy == "paper_stock_exploration"]
    # Prefer stronger estimates. Symbol tie-break makes equal scores deterministic.
    def rank(item):
        trace = item[1][0].get("debug", {}).get("rank_gate_trace", {})
        executable = all(trace.get(k) for k in ("fresh", "spread_ok", "intel_ok"))
        return (not executable, -item[1][6].expected_value_bps, -item[1][6].score, item[0])
    research.sort(key=rank)
    selected = {s for s, _ in research[:max(0, target-len(strict))]}
    return selected, {"positive": len(positive), "target": target, "strict": len(strict),
                      "research_available": len(research), "research_selected": len(selected),
                      "admission_shortfall": max(0, target-len(strict)-len(selected))}


def edge_admission_summary(symbols_state):
    """Compare strict and actual admission, without conflating admission with orders."""
    result = {}
    for st in symbols_state.values():
        if st.get("market") not in ("STOCK", "CRYPTO") or int(st.get("signal") or 0) <= 0 or float(st.get("pos_qty") or 0) > 0:
            continue
        d = st.get("debug") or {}
        m = result.setdefault(st["market"], {"positive": 0, "planned": 0, "strict_pass": 0,
            "research_pass": 0, "total_pass": 0, "other_gates_pass": 0, "other_gates_and_edge_pass": 0})
        m["positive"] += 1
        planned = d.get("strict_edge_allowed") is not None
        strict = d.get("strict_edge_allowed") is True
        research = d.get("edge_policy") in ("paper_stock_exploration", "paper_crypto_positive_edge")
        m["planned"] += int(planned)
        m["strict_pass"] += int(strict)
        m["research_pass"] += int(research)
        m["total_pass"] += int(strict or research)
        if st["market"] == "STOCK":
            t = d.get("rank_gate_trace") or {}
            other = all(t.get(k) for k in ("fresh", "spread_ok", "intel_ok"))
            m["other_gates_pass"] += int(other)
            m["other_gates_and_edge_pass"] += int(other and bool(t.get("edge_ok")))
    return result
