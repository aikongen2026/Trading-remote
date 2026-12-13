"""Classify a broker position before any entry or flat-only cleanup.

Only a verified flat position may receive a new entry. A short (negative qty),
a long without a usable cost basis, or an unreadable quantity is held: new
entries stay latched, and saved exit intents and trade plans are kept. Nothing
here sends an order, covers a short or opens a new short.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict

FLAT = "FLAT"
LONG = "LONG"
SHORT = "SHORT"
LONG_BASIS_MISSING = "LONG_BASIS_MISSING"
UNKNOWN = "UNKNOWN"
QTY_EPSILON = 1e-9

_HOLD = {
    SHORT: ("SHORT_POSITION_UNSUPPORTED", "short_position_unsupported"),
    LONG_BASIS_MISSING: ("POSITION_BASIS_MISSING", "position_basis_missing"),
    UNKNOWN: ("POSITION_UNKNOWN", "position_unknown"),
}


def _finite(value: Any):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None

 
def validate_broker_positions(rows):
    """Keep an invalid or contradictory broker response distinct from flat."""
    from symbol_pnl import position_quantities
    if position_quantities(rows) is None:
        raise ValueError("Invalid broker position snapshot")
    for row in rows:
        quantity = _finite(row.get("qty"))
        side = str(row.get("side") or "").lower()
        if (quantity is None or side not in ("", "long", "short")
                or (side == "short" and quantity > 0)
                or (side == "long" and quantity < 0)):
            raise ValueError("Invalid broker position quantity or side")
    return rows


def position_state(qty: Any, avg_entry: Any, *, price: Any = None,
                   require_price: bool = False) -> str:
    quantity = _finite(qty)
    if quantity is None:
        return UNKNOWN
    if quantity == 0:
        return FLAT
    if quantity < 0:
        return SHORT
    basis = _finite(avg_entry)
    if basis is None or basis <= 0:
        return LONG_BASIS_MISSING
    if require_price:
        mark = _finite(price)
        if mark is None or mark <= 0:
            return LONG_BASIS_MISSING
    return LONG


def entry_position_allowed(state: str) -> bool:
    return state == FLAT


def hold_non_flat_position(st: Dict[str, Any], state: str, *, market: str, symbol: str,
                           guard: Any, advance_existing_exit: Callable[[], str]) -> str:
    """Hold a non-flat position that normal long management cannot handle.

    Only an already requested exit of a real long is continued, through the
    caller's existing exit path for the real long quantity. Shorts and unknown
    quantities never reach an order path from here.
    """
    action, latch = _HOLD.get(state, _HOLD[UNKNOWN])
    guard.block_entry(market, symbol, latch)
    if state == LONG_BASIS_MISSING and guard.get_exit(market, symbol):
        action = advance_existing_exit()
    st["action"] = action
    st.setdefault("debug", {})["position_state"] = state
    return action
