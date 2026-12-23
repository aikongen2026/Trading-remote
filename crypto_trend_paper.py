"""Crypto trend strategy with Alpaca PAPER orders, separate from the old engine.

Owner decision 13 Dec 2026: the 20-day breakout / 10-day low exit crypto
strategy may trade with paper money, at most 20 % of PAPER equity in total
and at most 7 % per coin, and it stops by itself after a 15 % loss on the
part it manages. Never LIVE.

Separation from the old crypto engine: a coin the trend engine owns is
listed in this module's state file, and the old engine skips that coin
entirely (no entries and no exits). The trend engine only claims a coin
when the account holds no position and no open order in it, and checks
again after a short wait so a decision already in flight in the old engine
can land first. Orders carry the client order id prefix ``tbp-ctrend-``.
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import trend_risk
import trend_shadow

SCHEMA = 'crypto_trend_paper_v1'
STATE_FILE = 'crypto_trend_paper.json'
PAPER_BASE = 'https://paper-api.alpaca.markets'
TAG = 'tbp-ctrend-'
# Shared trend risk rules (trend_risk.LIMITS['crypto']): 20 % / 7 % / 15 %.
TOTAL_PCT = trend_risk.LIMITS['crypto']['total']
PER_SYMBOL_PCT = trend_risk.LIMITS['crypto']['per_symbol']
KILL_LOSS_PCT = trend_risk.LIMITS['crypto']['kill_loss']
MIN_NOTIONAL = trend_risk.MIN_NOTIONAL
LIMIT_WAIT_SEC = 60 * 60  # resting maker limit, then fall back to a market order
DUE_MINUTE_UTC = 10       # minutes after 00:00 UTC, when the daily bar is complete
CLAIM_WAIT_SEC = 30
HISTORY_LIMIT = 500
TERMINAL = {'filled', 'canceled', 'expired', 'rejected', 'done_for_day', 'replaced'}
SYMBOLS = trend_shadow.CRYPTO

_owned_cache = {'mtime': None, 'owned': frozenset()}


def key(symbol):
    return str(symbol or '').strip().upper().replace('/', '')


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
    """Coins the trend engine owns, for the old engine to skip.

    Read per decision and cached by file time. If the file cannot be read
    after it existed, the last known set is kept, so a read error never
    hands a trend position to the old engine.
    """
    path = Path(root) / STATE_FILE
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return _owned_cache['owned'] | _experiment_owned(root)
    if mtime != _owned_cache['mtime']:
        state = read_state(root)
        if state:
            _owned_cache['owned'] = frozenset(key(s) for s in state.get('owned') or [])
            _owned_cache['mtime'] = mtime
    return _owned_cache['owned'] | _experiment_owned(root)


def _experiment_owned(root):
    """Coins held by the separate crypto experiment sleeve are also off limits for the old engine."""
    try:
        import crypto_experiment_paper
        return crypto_experiment_paper.owned_symbols(root)
    except Exception:  # noqa: BLE001 - never block the trend engine
        return frozenset()


def _experiment_value(root):
    try:
        import crypto_experiment_paper
        return crypto_experiment_paper.held_value(root)
    except Exception:  # noqa: BLE001
        return 0.0


def _f(value, default=0.0):
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def _positions(api):
    return {key(p.get('symbol')): p for p in (api.positions() or []) if _f(p.get('qty')) > 0}


def _open_order_symbols(api):
    orders = api.get_orders(limit=200, status='open', nested=False) or []
    return {key(o.get('symbol')) for o in orders if isinstance(o, dict)}


def _reconcile(api, state, now):
    """Account filled cash flows of our own orders exactly once.

    A resting limit order older than LIMIT_WAIT_SEC is cancelled; once the
    cancel is final, the remainder is marked for a market-order fallback.
    """
    pending = 0
    for cid, rec in (state.get('orders') or {}).items():
        if rec.get('accounted'):
            continue
        order = api.get_order_by_client_order_id(cid)
        if order is None:
            rec['accounted'] = True
            rec['status'] = 'not_found'
            continue
        status = str(order.get('status') or '')
        rec['status'] = status
        if order.get('id'):
            rec['order_id'] = order['id']
        if status not in TERMINAL:
            if (rec.get('kind') == 'limit' and not rec.get('cancel_sent')
                    and now - _f(rec.get('submitted_at'), now) > LIMIT_WAIT_SEC and order.get('id')):
                try:
                    api.cancel_order(order['id'])
                    rec['cancel_sent'] = True
                except Exception as exc:  # noqa: BLE001 - retried next tick
                    rec['cancel_error'] = type(exc).__name__
            pending += 1
            continue
        if rec.get('kind') == 'limit' and status != 'filled':
            rec['fallback_due'] = True
        filled = _f(order.get('filled_qty')) * _f(order.get('filled_avg_price'))
        sign = 1.0 if rec.get('side') == 'buy' else -1.0
        state['net_cash_out'] = _f(state.get('net_cash_out')) + sign * filled
        rec['filled_notional'] = round(filled, 2)
        rec['accounted'] = True
    return pending


def _submit(api, state, symbol, side, day, *, notional=None, qty=None, limit=None, now=None, suffix=''):
    cid = f'{TAG}{key(symbol).lower()}-{day.replace("-", "")}-{side[0]}{suffix}'
    if cid in (state.get('orders') or {}):
        return None
    rec = {'symbol': symbol, 'side': side, 'day': day, 'accounted': False,
           'kind': 'limit' if limit else 'market', 'submitted_at': now}
    if notional is not None:
        rec['notional'] = round(notional, 2)
    state.setdefault('orders', {})[cid] = rec
    try:
        if limit and side == 'buy':
            api.submit_order(symbol, 'buy', f'{notional / limit:.9f}', tif='gtc', order_type='limit',
                             limit_price=limit, client_order_id=cid)
        elif limit:
            api.submit_order(symbol, 'sell', qty, tif='gtc', order_type='limit',
                             limit_price=limit, client_order_id=cid)
        elif side == 'buy':
            api.submit_notional_order(symbol, 'buy', round(notional, 2), tif='gtc',
                                      order_type='market', client_order_id=cid)
        else:
            api.submit_order(symbol, 'sell', qty, tif='gtc', order_type='market', client_order_id=cid)
    except Exception as exc:  # noqa: BLE001 - reconciled by client order id next tick
        state['orders'][cid]['submit_error'] = type(exc).__name__
    return cid


def _passive_prices(api, symbols):
    """Bid for buys and ask for sells, so the limit order rests as a maker."""
    try:
        quotes = api.crypto_quotes_latest(list(symbols)) or {}
    except Exception:  # noqa: BLE001 - without a quote the order goes to market
        return {}
    out = {}
    for s in symbols:
        q = quotes.get(s) or {}
        bid, ask = _f(q.get('bp')), _f(q.get('ap'))
        if 0 < bid <= ask and (ask - bid) / ask < 0.02:
            out[s] = (bid, ask)
    return out


def _event(state, **row):
    hist = (state.get('history') or [])[-(HISTORY_LIMIT - 1):]
    state['history'] = hist + [dict(row, at=datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ'))]


def _fallback_buy_amount(api, state, rec, positions, mine, root, over_limit, committed=0.0):
    """Dollar amount a late market-buy fallback may still spend, re-checking every limit.

    Never more than the unfilled rest of the original order. Zero (fail closed)
    when the loss limit is reached, a kill is pending, the account value is
    unknown, or the 7 % per coin / 20 % total cap would be exceeded now.
    """
    if over_limit or state.get('kill_requested') or state.get('killed'):
        return 0.0
    rest = _f(rec.get('notional')) - _f(rec.get('filled_notional'))
    try:
        equity = _f((api.account() or {}).get('equity'))
    except Exception:  # noqa: BLE001 - unknown account value: no buy
        return 0.0
    if equity <= 0:
        return 0.0
    same = _f((positions.get(key(rec['symbol'])) or {}).get('market_value'))
    held = sum(_f(p.get('market_value')) for p in mine.values()) + committed
    # Other buys still resting could fill at any time: they use the same budget.
    held += sum(_f(r.get('notional')) for c, r in (state.get('orders') or {}).items()
                if r.get('side') == 'buy' and not r.get('accounted') and r is not rec)
    coin_room = PER_SYMBOL_PCT * equity - same
    total_room = TOTAL_PCT * equity - held - _experiment_value(root)
    return max(0.0, min(rest, coin_room, total_room))


def tick(root, now=None, *, paper=False, trading_base='', api=None, fetch=None, sleep=time.sleep):
    """Monitor every call; decide once per UTC day after 00:10 UTC."""
    def report(status, **kw):
        return {'schema': SCHEMA, 'state': status, 'paper_only': True, **kw}
    if paper is not True or str(trading_base).rstrip('/') != PAPER_BASE:
        return report('PAPER_REQUIRED')
    if api is None:
        return report('NO_API')
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, UTC)
    today = stamp.strftime('%Y-%m-%d')
    state = read_state(root) or {'schema': SCHEMA, 'owned': [], 'orders': {}, 'net_cash_out': 0.0,
                                 'killed': False, 'history': []}
    pending = _reconcile(api, state, now)
    positions = _positions(api)
    owned = [s for s in state.get('owned') or []]
    mine = {key(s): positions[key(s)] for s in owned if key(s) in positions}
    market_value = sum(_f(p.get('market_value')) for p in mine.values())
    pnl = market_value - _f(state.get('net_cash_out'))
    budget = _f(state.get('budget_usd'))
    orders_sent = []

    # Loss limit reached while an order is still unsettled: never wait for it.
    # Cancel unsettled BUY orders and stop fallback buys. Sells are untouched and
    # no new sell is sent here, so a double sale or a short is impossible; the
    # normal hard stop below runs as soon as the orders have settled.
    over_limit = budget > 0 and pnl < -KILL_LOSS_PCT * budget
    unsettled = [r for r in (state.get('orders') or {}).values() if not r.get('accounted')]
    if over_limit and unsettled and not state.get('killed'):
        state['kill_requested'] = True
        for rec in unsettled:
            if rec.get('side') == 'buy' and rec.get('order_id') and not rec.get('cancel_sent'):
                try:
                    api.cancel_order(rec['order_id'])
                    rec['cancel_sent'] = True
                    rec['kill_cancel'] = True
                except Exception as exc:  # noqa: BLE001 - retried next tick
                    rec['cancel_error'] = type(exc).__name__
    elif state.get('kill_requested') and not unsettled and not over_limit:
        state.pop('kill_requested', None)

    # Market fallback for limit orders that did not fill within the wait.
    committed = 0.0  # fallback buys sent in this pass share one risk budget
    for cid, rec in list((state.get('orders') or {}).items()):
        if not rec.get('fallback_due') or rec.get('fallback_sent'):
            continue
        rec['fallback_sent'] = True
        s = rec['symbol']
        if rec['side'] == 'buy' and not state.get('killed') and trend_risk.control_allows_entries(root):
            rest = _fallback_buy_amount(api, state, rec, positions, mine, root, over_limit, committed)
            if rest >= MIN_NOTIONAL:
                committed += rest
                sent = _submit(api, state, s, 'buy', rec['day'], notional=rest, now=now, suffix='m')
                orders_sent += [sent] if sent else []
            else:
                rec['fallback_blocked'] = True
        elif rec['side'] == 'sell' and positions.get(key(s)):
            sent = _submit(api, state, s, 'sell', rec['day'], qty=positions[key(s)].get('qty'),
                           now=now, suffix='m')
            orders_sent += [sent] if sent else []
    pending = sum(1 for r in (state.get('orders') or {}).values() if not r.get('accounted'))

    # Hard stop: 15 % loss on the managed part, then close and stop for good.
    if budget > 0 and not pending and not state.get('killed') and pnl < -KILL_LOSS_PCT * budget:
        state['killed'] = True
        _event(state, event='KILL_SWITCH', pnl=round(pnl, 2), budget=round(budget, 2))
    if state.get('killed'):
        for s in owned:
            p = mine.get(key(s))
            if p and not pending:
                cid = _submit(api, state, s, 'sell', today, qty=p.get('qty'))
                if cid:
                    orders_sent.append(cid)

    # Release coins we no longer hold and have no order in flight for.
    in_flight = {key(r['symbol']) for r in (state.get('orders') or {}).values() if not r.get('accounted')}
    keep = set(state.get('target_held') or []) if not state.get('killed') else set()
    state['owned'] = [s for s in owned if key(s) in mine or key(s) in in_flight or s in keep]

    due = (stamp.hour > 0 or stamp.minute >= DUE_MINUTE_UTC) and state.get('decided_utc_day') != today
    if not due or state.get('killed') or pending or fetch is None:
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

    equity = _f((api.account() or {}).get('equity'))
    if equity <= 0:
        write_state(root, state)
        return report('ACCOUNT_UNAVAILABLE', owned=state['owned'])
    if budget <= 0:
        budget = state['budget_usd'] = round(TOTAL_PCT * equity, 2)

    held_before = {s for s in state['owned'] if key(s) in mine}
    stops = dict(state.get('crypto_stops') or {})
    _, held = trend_shadow.crypto_targets(closes, held_before, stops)
    state['crypto_stops'] = {s: v for s, v in stops.items() if s in held}
    # Stress filter (can only reduce exposure): on market distress every coin is
    # sold; with unknown stress (missing/short BTC data) no new buy is made.
    distress, distress_info = trend_shadow.market_distress(bars.get(trend_shadow.CRYPTO_REGIME))
    if distress is True:
        held = set()
        state['crypto_stops'] = {}
    else:
        # A coin without a fresh close keeps its current status.
        held = set(held) | {s for s in held_before if s not in closes}
        if distress is None:
            held = held & held_before
            state['crypto_stops'] = {s: v for s, v in state['crypto_stops'].items() if s in held}
    exits = sorted(held_before - held)
    entries = sorted(s for s in held - held_before)
    passive = _passive_prices(api, sorted(set(exits) | set(entries)))
    for s in exits:
        limit = passive.get(s, (None, None))[1]
        cid = _submit(api, state, s, 'sell', yesterday, qty=mine[key(s)].get('qty'), limit=limit, now=now)
        if cid:
            orders_sent.append(cid)

    blocked = []
    why = {}  # logging only: reason per refused entry (never read by the order logic)
    allowed = trend_risk.control_allows_entries(root)
    if entries and not allowed:
        blocked = list(entries)
        why = {s: 'KONTROLL_AV' for s in blocked}
    elif entries:
        others = _open_order_symbols(api)
        candidates = [s for s in entries if key(s) not in positions and key(s) not in others]
        blocked = [s for s in entries if s not in candidates]
        why.update({s: 'ALLEREDE_EID_ELLER_ORDRE' for s in blocked})
        if candidates:
            state['owned'] = sorted(set(state['owned']) | set(candidates))
            write_state(root, state)  # the old engine sees the claim from here
            sleep(CLAIM_WAIT_SEC)
            positions_after = _positions(api)
            others = _open_order_symbols(api)
            lost = [s for s in candidates if key(s) in positions_after or key(s) in others]
            blocked += lost
            why.update({s: 'TAPT_CLAIM' for s in lost})
            candidates = [s for s in candidates if s not in lost]
            state['owned'] = [s for s in state['owned'] if s not in lost]
        # Never spend a planned exit. Keep exposure until a reconciled snapshot.
        held_value = trend_risk.reserved_value(mine, positions_after if candidates else positions)
        room = TOTAL_PCT * equity - held_value - _experiment_value(root)  # experiment sleeve counts in the 20 %
        per = min(PER_SYMBOL_PCT * equity, TOTAL_PCT * equity / max(1, len(held)))
        for s in candidates:
            notional = min(per * trend_shadow.crypto_size_mult(closes, s), room)
            if notional < MIN_NOTIONAL:
                blocked.append(s)
                why[s] = 'FOR_LITE_ROM'
                state['owned'] = [x for x in state['owned'] if x != s]
                continue
            limit = passive.get(s, (None, None))[0]
            cid = _submit(api, state, s, 'buy', yesterday, notional=notional, limit=limit, now=now)
            if cid:
                orders_sent.append(cid)
                room -= notional

    state['target_held'] = sorted(held)
    state['decided_utc_day'] = today
    _event(state, event='DECISION', bar_day=yesterday, held=sorted(held), exits=exits,
           entries=[s for s in entries if s not in blocked], blocked=sorted(set(blocked)),
           blocked_detail=trend_risk.blocked_detail(blocked, why, closes),
           equity=round(equity, 2), pnl=round(pnl, 2), market_distress=distress,
           distress_info=distress_info)
    write_state(root, state)
    return report('DECIDED', bar_day=yesterday, owned=state['owned'], target_held=sorted(held),
                  exits=exits, blocked=sorted(set(blocked)), orders_sent=orders_sent,
                  market_distress=distress, pnl_usd=round(pnl, 2), budget_usd=round(budget, 2))
