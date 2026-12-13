"""One-off, owner-approved PAPER fix: close the old -1 XLV short.

Owner decision 13 Dec 2026: close the legacy -1 XLV short position on
Alpaca PAPER with one buy order of 1 share when the market opens on Monday
14 Dec 2026. The order is sent once, only while the regular session is open,
only if the position is still exactly -1, and only on the paper endpoint.
It never sells and never touches any other symbol. The outcome is stored in
xlv_short_fix.json and the order is found again by its client order id.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

PAPER_BASE = 'https://paper-api.alpaca.markets'
STATE_FILE = 'xlv_short_fix.json'
SYMBOL = 'XLV'
EXPECTED_QTY = -1.0
CID = 'tbp-fix-xlv-short-20261214'
NOT_BEFORE = 1797258600.0  # 2026-12-14 14:30 UTC, the US open on Monday
EXPIRES = NOT_BEFORE + 5 * 86400


def _read(root):
    try:
        data = json.loads((Path(root) / STATE_FILE).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(root, data):
    path = Path(root) / STATE_FILE
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, sort_keys=True), encoding='utf-8')
    os.replace(tmp, path)


def tick(root, api, *, paper, trading_base, now=None):
    now = time.time() if now is None else now
    if paper is not True or str(trading_base).rstrip('/') != PAPER_BASE:
        return {'state': 'PAPER_REQUIRED'}
    state = _read(root)
    if state.get('state') in {'SUBMITTED', 'DONE', 'SKIPPED'}:
        if state.get('state') == 'SUBMITTED':
            order = api.get_order_by_client_order_id(CID)
            if order and str(order.get('status')) in {'filled', 'canceled', 'expired', 'rejected'}:
                state.update(state='DONE', order_status=order.get('status'))
                _write(root, state)
        return state
    if now < NOT_BEFORE:
        return {'state': 'WAITING'}
    if now > EXPIRES:
        state = {'state': 'SKIPPED', 'reason': 'expired'}
        _write(root, state)
        return state
    if not (api.clock() or {}).get('is_open'):
        return {'state': 'MARKET_CLOSED'}
    if api.get_order_by_client_order_id(CID):
        state = {'state': 'SUBMITTED', 'reason': 'found_existing_order'}
        _write(root, state)
        return state
    pos = next((p for p in api.positions() or [] if str(p.get('symbol')).upper() == SYMBOL), None)
    try:
        qty = float(pos.get('qty')) if pos else 0.0
    except (TypeError, ValueError):
        qty = None
    if qty != EXPECTED_QTY:
        state = {'state': 'SKIPPED', 'reason': 'position_changed', 'qty': qty}
        _write(root, state)
        return state
    _write(root, {'state': 'SUBMITTING'})
    try:
        api.submit_order(SYMBOL, 'buy', 1, tif='day', order_type='market', client_order_id=CID)
        state = {'state': 'SUBMITTED'}
    except Exception as exc:  # noqa: BLE001 - reconciled by client order id next tick
        state = {'state': 'SUBMIT_ERROR', 'error': type(exc).__name__}
    _write(root, state)
    return state
