"""Attach read-only P/L to a copied dashboard payload, never to trading state."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import math

from symbol_pnl import canonical_symbol, position_quantities

MAX_HISTORY_ROWS = 200
REALIZED_MAX_AGE_SEC = 660
POSITION_MAX_AGE_SEC = 15


def _number(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _date(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (float, int)) and not isinstance(value, bool):
        try:
            parsed = datetime.fromtimestamp(value, UTC) if value > 0 else None
        except (ValueError, OverflowError, OSError):
            return None
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return parsed.astimezone(UTC) if parsed is not None and parsed.tzinfo is not None else None


def reconciliation_health(meta,now):
    """A successful refresh is not proof that all realized P/L is known."""
    if not isinstance(meta,dict) or meta.get("status")!="OK":
        return "STALE" if isinstance(meta,dict) and meta.get("status")=="STALE" else "UNAVAILABLE"
    now,asof=_date(now),_date(meta.get("asof"))
    if now is None or asof is None or asof>now:
        return "UNAVAILABLE"
    if (now-asof).total_seconds()>REALIZED_MAX_AGE_SEC:
        return "STALE"
    counts=[meta.get(k) for k in ("incomplete_rows","report_incomplete_rows","history_rows_omitted")]
    if meta.get("reason") or meta.get("reconciliation_state")=="INCOMPLETE":
        return "INCOMPLETE"
    if any(type(n) is int and n>0 for n in counts):
        return "INCOMPLETE"
    if any(type(n) is not int or n<0 for n in counts):
        return "UNAVAILABLE"
    return "OK"


def dashboard_symbol_pnl(symbols, report, positions, positions_asof, *,
                         positions_reconciled=True, crypto_symbols=(), now=None, poll_sec=None):
    """Return (display_symbols, metadata) with explicit basis, age and unknowns.

    Realized amounts are supplied by the cached, reconciled fill ledger. Open
    amounts come only from the broker's position fields; table prices, submitted
    orders, and buy/sell signals cannot create a result. Historical/held rows are
    added only to this copied presentation payload after execution has finished.
    """
    now = _date(now) if now is not None else datetime.now(UTC)
    # Under the Render usage guard the loop polls slowly; readers must tolerate
    # a snapshot up to two poll cycles old instead of a fixed 30 s.
    poll = _number(poll_sec)
    open_max_age = int(min(300, max(30, 2*poll+15))) if poll and poll > 0 else 30
    if now is None:
        raise ValueError("A timezone-aware dashboard timestamp is required")
    report = report if isinstance(report, dict) else {}
    status = str(report.get("status") or "PENDING")
    realized_at = _date(report.get("asof"))
    if status == "OK":
        if realized_at is None or (now-realized_at).total_seconds() < 0:
            status = "UNAVAILABLE"
        elif (now-realized_at).total_seconds() > REALIZED_MAX_AGE_SEC:
            status = "STALE"
    records = report.get("by_symbol") if status == "OK" else {}
    records = records if isinstance(records, dict) else {}
    records = {canonical_symbol(key): value for key, value in records.items()
               if canonical_symbol(key) and isinstance(value, dict)}

    quantities = position_quantities(positions)
    position_at = _date(positions_asof)
    position_age = (now-position_at).total_seconds() if position_at else None
    position_fresh = bool(positions_reconciled and quantities is not None
                          and position_age is not None
                          and 0 <= position_age <= POSITION_MAX_AGE_SEC)
    position_map = ({canonical_symbol(row.get("symbol")): row for row in positions}
                    if quantities is not None else {})
    crypto = {canonical_symbol(symbol) for symbol in crypto_symbols}
    display = {key: dict(value) for key, value in (symbols or {}).items()
               if isinstance(value, dict)}
    present = {canonical_symbol(key) for key in display}

    def add_display_row(symbol, position=None):
        position = position or {}
        is_crypto = (symbol in crypto or str(position.get("asset_class") or "").lower() == "crypto"
                     or str(position.get("exchange") or "").upper() == "CRYPTO")
        label = str(position.get("symbol") or symbol)
        if is_crypto and symbol.endswith("USD"):
            label = symbol[:-3] + "/USD"
        market = ("CRYPTO" if is_crypto else "OPTION"
                  if str(position.get("asset_class") or "").lower() == "us_option" else "STOCK")
        display[label] = {"market": market,
                          "price": _number(position.get("current_price")),
                          "bid": None, "ask": None, "signal": None,
                          "pos_qty": float((quantities or {}).get(symbol, 0)),
                          "avg_entry": _number(position.get("avg_entry_price")),
                          "action": "POSISJON" if (quantities or {}).get(symbol) else "HISTORIKK",
                          "error": "", "debug": {}, "display_only": True}
        present.add(symbol)

    for symbol, position in position_map.items():
        if symbol not in present and (quantities or {}).get(symbol):
            add_display_row(symbol, position)
    recent = []
    for symbol, record in records.items():
        at = _date(record.get("last_exit_at"))
        if symbol not in present and at and realized_at and realized_at-timedelta(days=7) <= at <= realized_at:
            recent.append((at, symbol))
    recent.sort(reverse=True)
    for _, symbol in recent[:MAX_HISTORY_ROWS]:
        add_display_row(symbol)

    for name, row in display.items():
        symbol = canonical_symbol(name)
        record = records.get(symbol)
        pnl = {"currency": "USD", "basis": "FIFO_GROSS_USD", "window_days": 7,
               "realized_asof": realized_at.isoformat() if realized_at else None,
               "realized_gross_usd": None, "closed_count": 0,
               "realized_state": status if status != "OK" else "NO_CLOSED_TRADES"}
        if status == "OK" and record:
            pnl.update({key: record[key] for key in (
                "realized_state", "realized_reason", "closed_count", "missing_basis_qty",
                "matched_qty", "last_exit_at") if key in record})
            if pnl["realized_state"] == "OK":
                pnl["realized_gross_usd"] = _number(record.get("realized_gross_usd"))
                if pnl["realized_gross_usd"] is None:
                    pnl["realized_state"] = "UNAVAILABLE"
        pnl.update(open_asof=position_at.isoformat() if position_at else None,
                   open_max_age_sec=open_max_age,
                   unrealized_usd=None, unrealized_pct=None)
        if not position_fresh:
            pnl["open_state"] = "STALE" if quantities is not None and position_at else "UNAVAILABLE"
        elif not quantities.get(symbol):
            pnl["open_state"] = "FLAT"
        else:
            position = position_map.get(symbol) or {}
            # Local-currency trading can expose a separate USD valuation.
            usd = position.get("usd")
            values = usd if isinstance(usd, dict) else position
            currency = str(position.get("currency") or "USD").upper()
            amount = _number(values.get("unrealized_pl")) if isinstance(usd, dict) or currency == "USD" else None
            pnl["unrealized_usd"] = amount
            pnl["unrealized_pct"] = _number(values.get("unrealized_plpc")) if amount is not None else None
            pnl["open_state"] = "OK" if amount is not None else "UNAVAILABLE"
        row["pnl"] = pnl

    metadata = {key: report.get(key) for key in (
        "last_success_at", "history_since", "reason") if report.get(key) is not None}
    metadata.update(status=status, asof=realized_at.isoformat() if realized_at else None,
                    window_days=7, currency="USD", basis="FIFO_GROSS_USD", refresh_interval_sec=300,
                    history_rows_shown=min(MAX_HISTORY_ROWS, len(recent)),
                    history_rows_omitted=max(0, len(recent)-MAX_HISTORY_ROWS),
                    realized_value_rows=sum(row["pnl"]["realized_state"] == "OK" for row in display.values()),
                    open_value_rows=sum(row["pnl"]["open_state"] == "OK" for row in display.values()),
                    incomplete_rows=sum(row["pnl"]["realized_state"] == "INCOMPLETE" for row in display.values()),
                    report_incomplete_rows=sum(row.get("realized_state")=="INCOMPLETE" or
                        (row.get("realized_state")=="OK" and _number(row.get("realized_gross_usd")) is None)
                        for row in records.values()),
                    incomplete_reasons={name:(row["pnl"].get("realized_reason") or "UNKNOWN")
                        for name,row in display.items() if row["pnl"]["realized_state"]=="INCOMPLETE"},
                    positions_status="OK" if position_fresh else
                        "STALE" if quantities is not None and position_at else "UNAVAILABLE")
    if position_fresh:
        held={symbol for symbol,qty in quantities.items() if qty}
        valued={canonical_symbol(name) for name,row in display.items()
                if row["pnl"]["open_state"]=="OK"}
        metadata.update(open_positions_count=len(held),open_unverified_rows=len(held-valued))
    else:
        metadata.update(open_positions_count=None,open_unverified_rows=None)
    metadata["reconciliation_state"]=reconciliation_health(metadata,now)
    return display, metadata
