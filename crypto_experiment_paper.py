"""Crypto experiment sleeve (PAPER only): short trend without the 200-day filter.

Owner decision 20 Dec 2026 (option A): learn on PAPER with a small, separate
sleeve that follows its own rules and logs as its own strategy. It does not
touch the trend engine (PR 205) or the stress filter (PR 207); it has no
stress filter of its own either.

Rules (backtest Binance 2019-2026, claude/krypto-eksperiment-2026-12-20.md):
* entry: yesterday's close is at or above the highest close of the 20 days
  before it, and above its 50-day average (no 200-day requirement);
* exit: close at or below the lowest close of the 10 days before it, or a
  fixed 10 % stop from the entry price (checked on every tick);
* size: 2 % of equity per coin, sleeve budget 5 % of equity;
* hard stop: the sleeve closes and stops for good after losing 2 % of equity;
* counts inside the shared crypto limits: at most 20 % of equity in all
  crypto together and 7 % per coin, and a coin already held by anything else
  (trend engine, old engine, open order) is never bought here.

One flag turns it off: environment variable CRYPTO_EXPERIMENT_ENABLED=0
(no new buys; exits and the stop are still managed). Never LIVE, no forced
trades. Orders carry the client order id prefix ``tbp-cexp-``.
"""
from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import trend_risk
import trend_shadow
from crypto_trend_paper import (PAPER_BASE, _event, _f, _open_order_symbols, _positions, _reconcile,
                                key)

SCHEMA = 'crypto_experiment_paper_v1'
STATE_FILE = 'crypto_experiment_paper.json'
TAG = 'tbp-cexp-'
BREAKOUT_DAYS = 20
EXIT_DAYS = 10
SMA_DAYS = 50
POS_STOP_PCT = 0.10          # fixed stop per position, from entry price
BUDGET_PCT = 0.05            # sleeve budget, share of equity
PER_SYMBOL_PCT = 0.02        # per coin, share of equity
KILL_LOSS_PCT = 0.02         # sleeve closes for good after losing this share of equity
CRYPTO_TOTAL_PCT = trend_risk.LIMITS['crypto']['total']      # 20 % all crypto together
CRYPTO_SYMBOL_PCT = trend_risk.LIMITS['crypto']['per_symbol']  # 7 % per coin
MIN_NOTIONAL = trend_risk.MIN_NOTIONAL
DUE_MINUTE_UTC = 10
CLAIM_WAIT_SEC = 30
SYMBOLS = trend_shadow.CRYPTO_CORE  # market orders: no thin coins

_owned_cache = {'mtime': None, 'owned': frozenset()}


def enabled():
    return os.environ.get('CRYPTO_EXPERIMENT_ENABLED', '1').strip().lower() not in ('0', 'false', 'no', 'off')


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
    """Coins this sleeve owns, for the old engine to skip (last known set kept on read errors)."""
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


def held_value(root):
    """Last known market value of the sleeve, so the trend engine can leave room for it."""
    return max(0.0, _f(read_state(root).get('held_value')))


def signals(closes):
    """(entry, exit) for one coin from completed daily closes, oldest first."""
    if len(closes) < max(BREAKOUT_DAYS + 1, SMA_DAYS):
        return False, False
    last = closes[-1]
    entry = last >= max(closes[-1 - BREAKOUT_DAYS:-1]) and last > sum(closes[-SMA_DAYS:]) / SMA_DAYS
    exit_ = last <= min(closes[-1 - EXIT_DAYS:-1])
    return entry, exit_


def _entry_price(pos):
    p = _f(pos.get('avg_entry_price'))
    if p > 0:
        return p
    qty = _f(pos.get('qty'))
    return _f(pos.get('cost_basis')) / qty if qty > 0 else 0.0


def _last_price(pos):
    p = _f(pos.get('current_price'))
    if p > 0:
        return p
    qty = _f(pos.get('qty'))
    return _f(pos.get('market_value')) / qty if qty > 0 else 0.0


def _sell(api, state, symbol, day, qty, now, suffix=''):
    cid = f'{TAG}{key(symbol).lower()}-{day.replace("-", "")}-s{suffix}'
    if cid in (state.get('orders') or {}):
        return None
    state.setdefault('orders', {})[cid] = {'symbol': symbol, 'side': 'sell', 'day': day,
                                           'accounted': False, 'kind': 'market', 'submitted_at': now}
    try:
        api.submit_order(symbol, 'sell', qty, tif='gtc', order_type='market', client_order_id=cid)
    except Exception as exc:  # noqa: BLE001 - reconciled by client order id next tick
        state['orders'][cid]['submit_error'] = type(exc).__name__
    return cid


def _buy(api, state, symbol, day, notional, now):
    cid = f'{TAG}{key(symbol).lower()}-{day.replace("-", "")}-b'
    if cid in (state.get('orders') or {}):
        return None
    state.setdefault('orders', {})[cid] = {'symbol': symbol, 'side': 'buy', 'day': day, 'accounted': False,
                                           'kind': 'market', 'submitted_at': now, 'notional': round(notional, 2)}
    try:
        api.submit_notional_order(symbol, 'buy', round(notional, 2), tif='gtc', order_type='market',
                                  client_order_id=cid)
    except Exception as exc:  # noqa: BLE001
        state['orders'][cid]['submit_error'] = type(exc).__name__
    return cid


def tick(root, now=None, *, paper=False, trading_base='', api=None, fetch=None, sleep=time.sleep):
    """Monitor every call (stop, kill switch); decide once per UTC day after 00:10 UTC."""
    def report(status, **kw):
        return {'schema': SCHEMA, 'strategy': 'crypto_experiment_short_trend', 'state': status,
                'paper_only': True, 'enabled': enabled(), **kw}
    if paper is not True or str(trading_base).rstrip('/') != PAPER_BASE:
        return report('PAPER_REQUIRED')
    if api is None:
        return report('NO_API')
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, UTC)
    today = stamp.strftime('%Y-%m-%d')
    state = read_state(root) or {'schema': SCHEMA, 'owned': [], 'orders': {}, 'net_cash_out': 0.0,
                                 'killed': False, 'history': []}
    _reconcile(api, state, now)
    positions = _positions(api)
    owned = list(state.get('owned') or [])
    mine = {key(s): positions[key(s)] for s in owned if key(s) in positions}
    value = sum(_f(p.get('market_value')) for p in mine.values())
    state['held_value'] = round(value, 2)
    pnl = value - _f(state.get('net_cash_out'))
    orders_sent = []
    in_flight = {key(r['symbol']) for r in (state.get('orders') or {}).values() if not r.get('accounted')}
    pending = len(in_flight)

    equity = _f((api.account() or {}).get('equity'))
    if equity > 0 and not _f(state.get('budget_usd')):
        state['budget_usd'] = round(BUDGET_PCT * equity, 2)
        state['kill_loss_usd'] = round(KILL_LOSS_PCT * equity, 2)
    budget = _f(state.get('budget_usd'))
    kill_loss = _f(state.get('kill_loss_usd'))

    # Hard stop for the whole sleeve.
    if kill_loss > 0 and not pending and not state.get('killed') and pnl < -kill_loss:
        state['killed'] = True
        _event(state, event='EXP_KILL_SWITCH', pnl=round(pnl, 2), kill_loss=kill_loss)
    # Per-position stop from entry price (checked every tick), or full close when killed.
    stopped = []
    for s in owned:
        p = mine.get(key(s))
        if not p or key(s) in in_flight:
            continue
        entry, last = _entry_price(p), _last_price(p)
        if state.get('killed') or (entry > 0 and last > 0 and last <= entry * (1 - POS_STOP_PCT)):
            cid = _sell(api, state, s, today, p.get('qty'), now, suffix='k' if state.get('killed') else 'p')
            if cid:
                orders_sent.append(cid)
                stopped.append(s)
                _event(state, event='EXP_STOP' if not state.get('killed') else 'EXP_KILL_SELL', symbol=s,
                       entry=round(entry, 6), last=round(last, 6))

    # Release coins we no longer hold and have no order in flight for.
    in_flight = {key(r['symbol']) for r in (state.get('orders') or {}).values() if not r.get('accounted')}
    state['owned'] = [s for s in owned if key(s) in mine or key(s) in in_flight]

    due = (stamp.hour > 0 or stamp.minute >= DUE_MINUTE_UTC) and state.get('decided_utc_day') != today
    if not due or state.get('killed') or pending or fetch is None or equity <= 0:
        write_state(root, state)
        return report('KILLED' if state.get('killed') else 'MONITORED', pending_orders=pending,
                      owned=state['owned'], pnl_usd=round(pnl, 2), budget_usd=round(budget, 2),
                      orders_sent=orders_sent)

    start = datetime.fromtimestamp(now - trend_shadow.LOOKBACK_DAYS * 86400, UTC).strftime('%Y-%m-%dT00:00:00Z')
    yesterday = datetime.fromtimestamp(now - 86400, UTC).strftime('%Y-%m-%d')
    bars = trend_shadow._completed_closes(fetch('crypto', list(SYMBOLS), start), yesterday)
    closes = {s: [c for _, c in v] for s, v in bars.items() if v[-1][0] == yesterday}
    if not closes:
        write_state(root, state)
        return report('DATA_UNAVAILABLE', owned=state['owned'])

    held_before = {s for s in state['owned'] if key(s) in mine}
    exits = sorted(s for s in held_before if s in closes and signals(closes[s])[1] and key(s) not in in_flight)
    for s in exits:
        cid = _sell(api, state, s, yesterday, mine[key(s)].get('qty'), now)
        if cid:
            orders_sent.append(cid)
    wanted = sorted(s for s in closes if s not in held_before and signals(closes[s])[0])

    blocked, entries = [], []
    allowed = enabled() and trend_risk.control_allows_entries(root)
    if wanted and not allowed:
        blocked = list(wanted)
    elif wanted:
        others = _open_order_symbols(api)
        candidates = [s for s in wanted if key(s) not in positions and key(s) not in others]
        blocked = [s for s in wanted if s not in candidates]
        if candidates:
            state['owned'] = sorted(set(state['owned']) | set(candidates))
            write_state(root, state)  # the other engines see the claim from here
            sleep(CLAIM_WAIT_SEC)
            positions_after = _positions(api)
            others = _open_order_symbols(api)
            lost = [s for s in candidates if key(s) in positions_after or key(s) in others]
            blocked += lost
            candidates = [s for s in candidates if s not in lost]
            state['owned'] = [s for s in state['owned'] if s not in lost]
            positions = positions_after
        crypto_value = sum(_f(p.get('market_value')) for k, p in positions.items()
                           if k in {key(x) for x in trend_shadow.CRYPTO})
        sleeve_room = budget - sum(_f(mine[key(s)].get('market_value')) for s in held_before - set(exits))
        total_room = CRYPTO_TOTAL_PCT * equity - crypto_value
        for s in candidates:
            notional = min(PER_SYMBOL_PCT * equity, CRYPTO_SYMBOL_PCT * equity, sleeve_room, total_room)
            if notional < MIN_NOTIONAL:
                blocked.append(s)
                state['owned'] = [x for x in state['owned'] if x != s]
                continue
            cid = _buy(api, state, s, yesterday, notional, now)
            if cid:
                orders_sent.append(cid)
                entries.append(s)
                sleeve_room -= notional
                total_room -= notional

    state['decided_utc_day'] = today
    _event(state, event='EXP_DECISION', bar_day=yesterday, held=sorted(held_before - set(exits)),
           exits=exits, entries=entries, blocked=sorted(set(blocked)), equity=round(equity, 2),
           pnl=round(pnl, 2), enabled=enabled())
    write_state(root, state)
    return report('DECIDED', bar_day=yesterday, owned=state['owned'], exits=exits, entries=entries,
                  blocked=sorted(set(blocked)), orders_sent=orders_sent, pnl_usd=round(pnl, 2),
                  budget_usd=round(budget, 2))
