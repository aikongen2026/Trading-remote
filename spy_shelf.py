"""S&P 500 shelf: part of the idle cash in SPY while SPY is above its 200-day average. PAPER only.

Owner decision 28 Dec 2026 (backtest claude/mer-penger/, 2017-26): 20 % of the idle cash
(account value minus every other position), about 16 % of the account today, sits in SPY
while the last completed close is above the 200-day average and is sold when it is not.
Nothing is forced: a signal flip is the only reason to trade, and a blocked buy is simply
skipped until the next day.

Own rules, separate from the stock and crypto engines:

* at most ``MAX_EQUITY_FRACTION`` of the account in SPY, whatever the idle cash says,
* hard stop after a 15 % loss on the shelf's own cost (``trend_risk`` kill rule), then it
  sells and stays off until the owner clears ``killed`` in the state file,
* new buys wait for the owner's controls (armed, not paused, not killed), the 5 % account
  drawdown guard and the flag ``spy_shelf_enabled`` in control.json (false = no new buys;
  an open position is still sold by the signal),
* orders carry the client order id prefix ``tbp-spyshelf-`` and are accounted once.

SPY is claimed only when the account holds no SPY and has no open SPY order, and the
stock engine does not own it. The old engine and the stock engine skip it from then on.
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import drawdown_guard
import trend_risk
import trend_shadow
from crypto_trend_paper import TERMINAL, _event, _f, _reconcile, key
from stock_trend_paper import _session_ready, _positions, _open_order_symbols

SCHEMA = 'spy_shelf_v1'
STATE_FILE = 'spy_shelf.json'
PAPER_BASE = 'https://paper-api.alpaca.markets'
TAG = 'tbp-spyshelf-'
SYMBOL = 'SPY'
SMA_DAYS = 200
IDLE_FRACTION = 0.20            # share of the idle cash
MAX_EQUITY_FRACTION = 0.20      # hard cap on the account
KIND = 'stocks'                 # kill rule: 15 % loss on the shelf's cost
FLAG = 'spy_shelf_enabled'

_owned_cache = {'mtime': None, 'owned': frozenset()}


def read_state(root):
    try:
        data = json.loads((Path(root) / STATE_FILE).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) and data.get('schema') == SCHEMA else {}
    except (OSError, ValueError):
        return {}


def write_state(root, state):
    path = Path(root) / STATE_FILE
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, separators=(',', ':'), sort_keys=True), encoding='utf-8')
    os.replace(tmp, path)


def owned_symbols(root):
    """Names the shelf owns, for the other engines to skip (cached by file time)."""
    path = Path(root) / STATE_FILE
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return _owned_cache['owned']
    if mtime != _owned_cache['mtime']:
        state = read_state(root)
        if state:
            _owned_cache['owned'] = frozenset(key(s) for s in state.get('owned') or [])
            _owned_cache['mtime'] = mtime
    return _owned_cache['owned']


def enabled(root):
    try:
        value = json.loads((Path(root) / 'control.json').read_text(encoding='utf-8')).get(FLAG)
    except (OSError, ValueError, AttributeError):
        return True
    return value is not False


def signal(closes):
    """True when the last close is above the 200-day average, None when history is short."""
    avg = trend_shadow._sma(closes, SMA_DAYS)
    return None if avg is None or not closes else closes[-1] > avg


def target_notional(equity, positions):
    """20 % of the idle cash, never above 20 % of the account. Idle = equity minus other positions."""
    equity = _f(equity)
    other = sum(_f(p.get('market_value')) for s, p in positions.items() if s != key(SYMBOL))
    idle = max(0.0, equity - other)
    return max(0.0, min(IDLE_FRACTION * idle, MAX_EQUITY_FRACTION * equity))


def _submit(api, state, side, day, *, notional=None, qty=None, now=None):
    cid = f'{TAG}{key(SYMBOL).lower()}-{day.replace("-", "")}-{side[0]}'
    if cid in (state.get('orders') or {}):
        return None
    rec = {'symbol': SYMBOL, 'side': side, 'day': day, 'accounted': False, 'kind': 'market', 'submitted_at': now}
    if notional is not None:
        notional = math.floor(notional * 100) / 100  # never round above the limit
        rec['notional'] = notional
    state.setdefault('orders', {})[cid] = rec
    try:
        if side == 'buy':
            api.submit_notional_order(SYMBOL, 'buy', notional, tif='day', order_type='market', client_order_id=cid)
        else:
            api.submit_order(SYMBOL, 'sell', qty, tif='day', order_type='market', client_order_id=cid)
    except Exception as exc:  # noqa: BLE001 - reconciled by client order id next tick
        rec['submit_error'] = type(exc).__name__
    return cid


def _recover(api, state, positions, now):
    """State file lost: take back SPY if our own client order ids show we bought it. Never orders."""
    try:
        history = api.get_orders(limit=500, status='all', nested=False) or []
    except Exception:  # noqa: BLE001 - retried next tick while the state stays empty
        return False
    mine = [o for o in history if isinstance(o, dict) and str(o.get('client_order_id') or '').startswith(TAG)]
    if not mine:
        return False
    qty, flows, orders = 0.0, 0.0, {}
    for o in mine:
        side = str(o.get('side') or '')
        status = str(o.get('status') or '')
        filled = _f(o.get('filled_qty'))
        notional = filled * _f(o.get('filled_avg_price'))
        sign = 1.0 if side == 'buy' else -1.0
        terminal = status in TERMINAL
        orders[str(o['client_order_id'])] = {'symbol': SYMBOL, 'side': side, 'day': '', 'accounted': terminal,
                                             'kind': 'market', 'status': status, 'recovered': True,
                                             'submitted_at': now}
        if terminal:
            flows += sign * notional
        qty += sign * filled
    state['orders'] = dict(orders, **(state.get('orders') or {}))
    if qty > 1e-9 and key(SYMBOL) in positions:
        state['owned'] = [SYMBOL]
    state['net_cash_out'] = _f(state.get('net_cash_out')) + flows
    _event(state, event='RECOVERED', owned=state.get('owned') or [], net_cash_out=round(flows, 2))
    return True


def _stock_engine_owns(root):
    try:
        import stock_trend_paper
        state = stock_trend_paper.read_state(root)
    except Exception:  # noqa: BLE001 - unknown means do not claim
        return True
    return key(SYMBOL) in {key(s) for s in (state.get('owned') or [])}


def tick(root, now=None, *, paper=False, trading_base='', api=None, fetch=None):
    """Check once per day, during the regular session, from completed daily bars."""
    def report(status, **kw):
        return {'schema': SCHEMA, 'state': status, 'paper_only': True, **kw}
    if paper is not True or str(trading_base).rstrip('/') != PAPER_BASE:
        return report('PAPER_REQUIRED')
    if api is None:
        return report('NO_API')
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, UTC)
    day = stamp.strftime('%Y-%m-%d')
    state = read_state(root)
    state_lost = not state
    state = state or {'schema': SCHEMA, 'owned': [], 'orders': {}, 'net_cash_out': 0.0, 'killed': False, 'history': []}
    positions = _positions(api)
    if state_lost and _recover(api, state, positions, now):
        write_state(root, state)
    _reconcile(api, state, now)
    pending = sum(1 for r in (state.get('orders') or {}).values() if not r.get('accounted'))
    pos = positions.get(key(SYMBOL))
    holding = pos is not None
    owned = key(SYMBOL) in {key(s) for s in (state.get('owned') or [])}
    value = _f(pos.get('market_value')) if (pos and owned) else 0.0
    pnl = value - _f(state.get('net_cash_out')) if owned else 0.0
    budget = _f(state.get('budget_usd'))
    sent = []
    session_ok = None

    def session():
        nonlocal session_ok
        if session_ok is None:
            try:
                session_ok = _session_ready(api.clock(), now)
            except Exception:  # noqa: BLE001 - no session, no orders
                session_ok = False
        return session_ok

    if not pending and not state.get('killed') and owned and trend_risk.kill_hit(pnl, budget, KIND):
        state['killed'] = True
        _event(state, event='KILL_SWITCH', pnl=round(pnl, 2), budget=round(budget, 2))
    if owned and not holding and not pending:
        # Flat again: book the round trip and start the next one clean, so one bad
        # whipsaw cannot add up to the 15 % stop.
        state['realized_usd'] = round(_f(state.get('realized_usd')) - _f(state.get('net_cash_out')), 2)
        state['net_cash_out'] = 0.0
        state['owned'] = []
        owned = False
        pnl = 0.0
    if state.get('killed') and owned and holding and not pending and session():
        cid = _submit(api, state, 'sell', day, qty=pos.get('qty'), now=now)
        if cid:
            sent.append(cid)

    def done(status, **kw):
        write_state(root, state)
        return report(status, pending_orders=pending, owned=state.get('owned') or [], pnl_usd=round(pnl, 2),
                      budget_usd=round(budget, 2), orders_sent=sent, **kw)

    if state.get('killed'):
        return done('KILLED')
    if pending or fetch is None or state.get('checked_day') == day or not session():
        return done('MONITORED')

    start = datetime.fromtimestamp(now - trend_shadow.LOOKBACK_DAYS * 86400, UTC).strftime('%Y-%m-%dT00:00:00Z')
    yesterday = datetime.fromtimestamp(now - 86400, UTC).strftime('%Y-%m-%d')
    bars = trend_shadow._completed_closes(fetch('stocks', [SYMBOL], start), yesterday)
    closes = [c for _, c in bars.get(SYMBOL, [])]
    bar_day = bars[SYMBOL][-1][0] if bars.get(SYMBOL) else None
    on = signal(closes)
    if on is None:
        return done('DATA_UNAVAILABLE')
    state['checked_day'] = day
    state['signal'] = 'ON' if on else 'OFF'
    action, why = 'NONE', ''
    if holding and owned and not on:
        cid = _submit(api, state, 'sell', day, qty=pos.get('qty'), now=now)
        if cid:
            sent.append(cid)
            action = 'SELL'
    elif on and not holding:
        reason = ''
        if not enabled(root):
            reason = 'AV_BRYTER'
        elif not trend_risk.control_allows_entries(root):
            reason = 'KONTROLL_AV'
        elif drawdown_guard.buy_blocked(root, now)[0]:
            reason = 'FEMPROSENTSTOPP_' + drawdown_guard.buy_blocked(root, now)[1]
        elif key(SYMBOL) in _open_order_symbols(api) or _stock_engine_owns(root):
            reason = 'ALLEREDE_EID_ELLER_ORDRE'
        else:
            try:
                acct = api.account() or {}
            except Exception:  # noqa: BLE001 - unknown account, no buy
                acct = {}
            equity = _f(acct.get('equity'))
            notional = target_notional(equity, positions)
            if acct.get('cash') is not None:
                notional = min(notional, 0.95 * _f(acct.get('cash')))
            if equity <= 0:
                reason = 'KONTO_UKJENT'
            elif notional < trend_risk.MIN_NOTIONAL:
                reason = 'FOR_LITE_ROM'
            else:
                state['owned'] = [SYMBOL]      # claim before the order, as the other engines do
                state['budget_usd'] = budget = round(notional, 2)
                write_state(root, state)
                cid = _submit(api, state, 'buy', day, notional=notional, now=now)
                if cid:
                    sent.append(cid)
                    action = 'BUY'
        why = reason
    _event(state, event='CHECK', bar_day=bar_day, signal=state['signal'], action=action, blocked=why or None,
           close=round(closes[-1], 2), sma200=round(trend_shadow._sma(closes, SMA_DAYS), 2), pnl=round(pnl, 2))
    return done('CHECKED', signal=state['signal'], action=action, blocked=why or None)
