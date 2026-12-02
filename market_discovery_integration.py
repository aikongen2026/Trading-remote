"""Bounded PAPER-universe handoff; discovery never submits or adopts orders."""
import math
import re
from itertools import islice

from execution_guard import OPEN_STATUSES, flatten_orders
from runtime_audit import recover_stock_entry


MAX_ADDITIONAL_STOCKS = 25


def stock_symbol(value):
    value = str(value or '').strip().upper()
    return value if re.fullmatch(r'[A-Z][A-Z0-9.\-]{0,14}', value) else ''


def position_quantity(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def owned_stock_exposure(positions, orders, plans):
    """Only independently attributable bot lots or pending bot entry orders."""
    owned, foreign, foreign_positions = set(), set(), set()
    for row in positions or []:
        if not isinstance(row, dict):
            continue
        quantity = position_quantity(row.get('qty'))
        if quantity == 0:
            continue
        symbol = stock_symbol(row.get('symbol'))
        if not symbol or str(row.get('asset_class', '')).lower() == 'crypto':
            continue
        if quantity is None or quantity < 0:
            foreign.add(symbol)
            foreign_positions.add(symbol)
            continue
        plan = (plans or {}).get('STOCK:' + symbol) or {}
        try:
            started, entry = recover_stock_entry(symbol, row, orders or [], plan)
            identity = str((entry or plan).get('client_order_id') or plan.get('entry_client_order_id') or '')
            if started is not None and identity.startswith('tbe-s'):
                owned.add(symbol)
            else:
                foreign.add(symbol)
                foreign_positions.add(symbol)
        except (TypeError, ValueError, OverflowError):
            foreign.add(symbol)
            foreign_positions.add(symbol)
    for order in flatten_orders(orders or []):
        symbol = stock_symbol(order.get('symbol'))
        if not symbol or str(order.get('status', '')).lower() not in OPEN_STATUSES:
            continue
        if str(order.get('client_order_id', '')).startswith('tbe-s') and symbol not in foreign_positions:
            owned.add(symbol)
        else:
            foreign.add(symbol)
    # Broker-generated bracket legs have their own IDs. Proven bot ownership
    # comes from the matching parent/position, not from an unrelated open order.
    owned -= foreign_positions
    return owned, foreign - owned


def expand_stock_universe(core, discovery, *, paper, enabled, positions=(), orders=(), plans=None):
    base = list(dict.fromkeys(s for raw in core for s in [stock_symbol(raw)] if s))
    metadata = {'core_stock_symbols': base, 'discovery_symbols': [],
                'retained_position_symbols': [], 'additional_limit': MAX_ADDITIONAL_STOCKS}
    if paper is not True:
        return base, metadata
    owned, foreign = owned_stock_exposure(positions, orders, plans)
    # Keep existing owned exposure observable even if discovery is paused or its
    # database is unavailable. Never import unrelated manual account positions.
    pinned = sorted(owned - set(base))
    selected = []
    if enabled and discovery is not None:
        try:
            candidates = discovery.selected_symbols(limit=MAX_ADDITIONAL_STOCKS, pinned_symbols=pinned)
            selected = list(dict.fromkeys(s for raw in islice(candidates, MAX_ADDITIONAL_STOCKS)
                                         for s in [stock_symbol(raw)] if s and s not in foreign and s not in base))
        except Exception:  # optional research cannot interrupt position protection
            selected = []
    added = list(dict.fromkeys(pinned + selected))
    metadata.update(discovery_symbols=added, retained_position_symbols=pinned)
    return base + added, metadata


def reconcile_discovery_exposure(stocks, metadata, positions, orders, plans):
    """Apply the new broker snapshot after any in-flight roster/order change."""
    core = set(metadata['core_stock_symbols'])
    owned, foreign = owned_stock_exposure(positions, orders, plans)
    keep = [s for s in stocks if s in core or s not in foreign]
    keep = list(dict.fromkeys(keep + sorted(owned - core)))
    metadata = {**metadata, 'discovery_symbols': [s for s in keep if s not in core],
                'retained_position_symbols': sorted(owned - core)}
    return keep, metadata
