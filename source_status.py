"""Read-only public summary of the dashboard's data-source status.

Exposes only a whitelist of non-sensitive fields: source key, raw status code,
a coarse level and timestamps/ages. No account values, orders or secrets.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict

_TIME_FIELDS = ("last_success_at", "latest_published_at", "next_retry_at", "next_event_at")
_COUNT_FIELDS = ("fetched_items", "fresh_items", "accepted_items", "covered_symbols",
                 "requested_symbols", "calendar_events", "http_status")
_TEXT_FIELDS = ("kind", "state", "error_code")


def _parse(ts: Any) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(value: Any, limit: int = 80) -> str:
    return re.sub(r"[^A-Za-z0-9_:./ -]", "", str(value))[:limit]


def _us_weekend(now: datetime) -> bool:
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo("America/New_York")).weekday() >= 5


OPTIONAL_SOURCES = frozenset({"gdelt"})


def _level(raw: str, diag: Dict[str, Any], key: str = "", now: datetime | None = None) -> str:
    text = f"{raw} {diag.get('state', '')}"
    # No delayed US context bars exist on a weekend: a valid empty answer from
    # the provider (HTTP 200, no error), not a fault.
    if (key == "market_context_sip" and raw == "DEGRADED:NO_CONTEXT_BARS" and diag.get("state") == "EMPTY"
            and diag.get("http_status") == 200 and not diag.get("error")
            and _us_weekend(now or datetime.now(timezone.utc))):
        return "neutral"
    if re.match(r"(OK|CONNECTED|STREAMING)(?![A-Za-z0-9])", raw) and "DEGRADED" not in text:
        return "ok"
    # Optional, low-weight source that is rate-limited from shared cloud IPs: the
    # status text stays honest, but it does not count as needing attention.
    if key in OPTIONAL_SOURCES and re.search(r"DEGRADED|Timeout|\b429\b|RETRYING", text, re.I):
        return "neutral"
    if re.search(r"CONFIG|CONTACT_REQUIRED|ERROR|FAIL|DEGRADED|UNAVAILABLE|\b(403|429)\b|Timeout", text, re.I):
        return "warn"
    if raw.startswith("RETRYING") or diag.get("state") == "RETRYING":
        return "neutral"
    return "unknown"


def build_source_status(status: Dict[str, Any], now: datetime | None = None) -> Dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    intel = status.get("intelligence") if isinstance(status, dict) else None
    intel = intel if isinstance(intel, dict) else {}
    world = intel.get("world") if isinstance(intel.get("world"), dict) else {}
    health = {**(world.get("source_health") or {}), **(intel.get("source_health") or {})}
    diags = {**(world.get("source_diagnostics") or {}), **(intel.get("source_diagnostics") or {})}
    sources = []
    for key in sorted({*health, *diags}):
        d = diags.get(key) if isinstance(diags.get(key), dict) else {}
        raw = _clean(health.get(key, "UNKNOWN"), 120)
        item: Dict[str, Any] = {"key": _clean(key), "status": raw, "level": _level(raw, d, key, now)}
        if key in OPTIONAL_SOURCES:
            item["optional"] = True
        for f in _TEXT_FIELDS:
            if d.get(f) not in (None, ""):
                item[f] = _clean(d[f])
        for f in _COUNT_FIELDS:
            if isinstance(d.get(f), (int, float)) and not isinstance(d.get(f), bool):
                item[f] = d[f]
        for f in _TIME_FIELDS:
            if _parse(d.get(f)):
                item[f] = d[f]
        ok_at = _parse(d.get("last_success_at"))
        item["last_success_age_sec"] = max(0, int((now - ok_at).total_seconds())) if ok_at else None
        sources.append(item)
    asof = _parse(world.get("asof"))
    return {
        "ok": True,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "analysis_asof": world.get("asof") if asof else None,
        "analysis_age_sec": max(0, int((now - asof).total_seconds())) if asof else None,
        "needs_attention": sum(1 for s in sources if s["level"] == "warn"),
        "sources": sources,
    }
