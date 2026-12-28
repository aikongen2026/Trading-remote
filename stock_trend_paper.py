"""Stock and ETF trend engine with Alpaca PAPER orders. Never LIVE.

Owner plan 13 Dec 2026: move the core strategy from intraday trading to
trend following with longer holds. One engine for stocks and ETFs:

* ETFs (global and multi-asset, ``ETFS``) are held while the last close is
  above their 200-day average.
* Other stocks from the bot's universe are held while the last close is
  above their 100-day average. Since 20 Dec 2026 the SPY-above-200-day
  block is off (``STOCK_REGIME_FILTER``); it can be turned back on with
  control.json ``"stock_regime_filter": true``.
* From 20 Dec 2026 at most ten names are held: the best by relative strength
  (``trend_rank``) among those passing the rules above. A held name stays
  while it ranks within the top 20.
* Decisions are made once per week, on the first regular session of the
  ISO week, at least 30 minutes after the open, from completed daily bars.
  Names that left the trend are sold in full, new trend names are bought,
  strongest first (``trend_rank``), with a fractional market order. Existing holdings are not resized.

Risk rules are shared with the crypto engine (``trend_risk``): 20 % of
PAPER equity in total, at most 2 % per name, and a hard stop after a 15 %
loss on the managed part. A name the engine owns is listed in this
module's state file, and the old engine skips it entirely. The engine only
claims a name when the account holds no position and no open order in it.
Orders carry the client order id prefix ``tbp-strend-``.
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import trend_rank
import trend_risk
import trend_shadow
from crypto_trend_paper import TERMINAL, _event, _f, _reconcile, key

SCHEMA = 'stock_trend_paper_v1'
STATE_FILE = 'stock_trend_paper.json'
PAPER_BASE = 'https://paper-api.alpaca.markets'
TAG = 'tbp-strend-'
KIND = 'stocks'
REGIME = 'SPY'
STOCK_SMA = trend_shadow.STOCK_SMA      # 100
ETF_SMA = 200
REGIME_SMA = trend_shadow.REGIME_SMA    # 200
MIN_AFTER_OPEN_MIN = 30                 # minimum minutes since the 09:30 New York open
FULL_SESSION_MIN = 390
NY = ZoneInfo('America/New_York')
CLAIM_WAIT_SEC = 30
STOCK_REGIME_FILTER = False             # owner decision 20 Dec 2026: off. True, or control.json "stock_regime_filter": true, turns the SPY filter back on
MAX_HELD = 10                           # = 20 % total / 2 % per name
KEEP_RANK = 20                          # a held name stays while ranked within the top 20
ETFS = ('SPY', 'EFA', 'EWJ', 'EWG', 'EWU', 'EWC', 'EWA', 'EEM', 'FXI', 'INDA', 'EWZ',
        'GLD', 'SLV', 'TLT', 'IEF', 'DBC', 'VNQ', 'USO', 'UUP',
        'EWT', 'EWY', 'QQQ', 'XLK')

# Manual holdings the engine may adopt, once, by name. Anything else that shows
# up unexplained is never adopted; the supervisor reports it as unknown.
ADOPT_SYMBOLS = ('AEP',)
STOP_PREFIX = 'tbp-aep-'                # client order id of the owner-approved protective stop
CANCEL_POLLS = 5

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
    """Names the trend engine owns, for the old engine to skip.

    Cached by file time. A read error after the file existed keeps the last
    known set, so a trend position is never handed to the old engine.
    """
    path = Path(root) / STATE_FILE
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return _owned_cache['owned'] | _shelf_owned(root)
    if mtime != _owned_cache['mtime']:
        state = read_state(root)
        if state:
            _owned_cache['owned'] = frozenset(key(s) for s in state.get('owned') or [])
            _owned_cache['mtime'] = mtime
    return _owned_cache['owned'] | _shelf_owned(root)


def _shelf_owned(root):
    """SPY shelf (own engine, 28 Dec 2026): the old engine must skip its name too."""
    try:
        import spy_shelf
        return spy_shelf.owned_symbols(root)
    except Exception:  # noqa: BLE001 - never break the skip list
        return frozenset()


def universe(root):
    return sorted(set(trend_shadow.universe(root)) | set(ETFS) | set(ADOPT_SYMBOLS))


def regime_filter_on(root):
    """SPY-below-200d block for single stocks. Off by default; control.json
    key ``stock_regime_filter`` (true/false) overrides the constant."""
    try:
        value = json.loads((Path(root) / 'control.json').read_text(encoding='utf-8')).get('stock_regime_filter')
    except (OSError, ValueError, AttributeError):
        value = None
    return value if isinstance(value, bool) else STOCK_REGIME_FILTER


def qualified(closes, regime_filter=STOCK_REGIME_FILTER):
    """Names that pass the trend rule, as {symbol: relative-strength score}.

    ETFs: last close above the 200-day average. Other stocks: above the
    100-day average and only while SPY is above its 200-day average. A name
    needs a positive 3/6/12 month score (``trend_rank``). Returns (scores, regime).
    """
    spy = closes.get(REGIME) or []
    spy_avg = trend_shadow._sma(spy, REGIME_SMA)
    risk_on = spy_avg is not None and spy[-1] > spy_avg
    scores = {}
    for s, c in closes.items():
        if s in ETFS:
            avg = trend_shadow._sma(c, ETF_SMA)
            ok = avg is not None and c[-1] > avg
        elif risk_on or not regime_filter:
            avg = trend_shadow._sma(c, STOCK_SMA)
            ok = avg is not None and c[-1] > avg
        else:
            ok = False
        if ok:
            sc = trend_rank.score(c)
            if sc is not None and sc > 0:
                scores[s] = sc
    regime = 'RISK_ON' if risk_on else ('RISK_OFF' if spy_avg is not None else 'REGIME_HISTORY_SHORT')
    return scores, regime


def targets(closes, held_before=(), regime_filter=STOCK_REGIME_FILTER):
    """closes: {symbol: [close, ...] oldest first}. Returns (held set, regime).

    Relative-strength selection (owner decision 20 Dec 2026, backtest 2016-26):
    among names that pass the trend rule, keep at most ``MAX_HELD`` names, best
    score first. A name already held stays while it is still ranked within
    ``KEEP_RANK``; the free slots go to the best-ranked others. Weekly decision.
    """
    scores, regime = qualified(closes, regime_filter)
    ranked = trend_rank.rank(sorted(scores), closes)
    held_before = set(held_before)
    keep = [s for s in ranked[:KEEP_RANK] if s in held_before][:MAX_HELD]
    held = list(keep)
    for s in ranked:
        if len(held) >= MAX_HELD:
            break
        if s not in held:
            held.append(s)
    return set(held), regime


def _positions(api):
    return {key(p.get('symbol')): p for p in (api.positions() or []) if _f(p.get('qty')) > 0}


def _open_order_symbols(api):
    orders = api.get_orders(limit=200, status='open', nested=False) or []
    return {key(o.get('symbol')) for o in orders if isinstance(o, dict)}


def _submit(api, state, symbol, side, week, *, notional=None, qty=None, now=None):
    cid = f'{TAG}{key(symbol).lower()}-{week.replace("-", "")}-{side[0]}'
    if cid in (state.get('orders') or {}):
        return None
    rec = {'symbol': symbol, 'side': side, 'day': week, 'accounted': False,
           'kind': 'market', 'submitted_at': now}
    if notional is not None:
        notional = math.floor(notional * 100) / 100  # never round above the limit
        rec['notional'] = notional
    state.setdefault('orders', {})[cid] = rec
    try:
        if side == 'buy':
            api.submit_notional_order(symbol, 'buy', notional, tif='day',
                                      order_type='market', client_order_id=cid)
        else:
            api.submit_order(symbol, 'sell', qty, tif='day', order_type='market', client_order_id=cid)
    except Exception as exc:  # noqa: BLE001 - reconciled by client order id next tick
        rec['submit_error'] = type(exc).__name__
    return cid


def _open_orders(api):
    return [o for o in (api.get_orders(limit=200, status='open', nested=False) or []) if isinstance(o, dict)]


def _adopt(api, state, positions, now):
    """Take over a manual holding named in ``ADOPT_SYMBOLS``, once.

    The position is only taken when the account holds it and its open orders
    are nothing but the owner-approved protective stop. Its cost basis goes
    into ``net_cash_out`` so the 15 % loss rule sees the real gain or loss and
    not the whole market value as profit. The stop stays until the engine sells.
    """
    done = state.setdefault('adopted', {})
    owned = list(state.get('owned') or [])
    changed = False
    for sym in ADOPT_SYMBOLS:
        pos = positions.get(key(sym))
        if sym in done or sym in owned or pos is None or state.get('killed'):
            continue
        qty = _f(pos.get('qty'))
        value = _f(pos.get('market_value'))
        cost = _f(pos.get('cost_basis'), value)
        others = [o for o in _open_orders(api) if key(o.get('symbol')) == key(sym)]
        foreign = [o for o in others if not (str(o.get('side')) == 'sell' and str(o.get('type', o.get('order_type'))) == 'stop'
                                             and str(o.get('client_order_id') or '').startswith(STOP_PREFIX))]
        if qty <= 0 or cost <= 0 or foreign:
            continue
        owned.append(sym)
        state['net_cash_out'] = _f(state.get('net_cash_out')) + cost
        done[sym] = {'qty': qty, 'cost_basis': round(cost, 2), 'stop_orders': [str(o.get('client_order_id')) for o in others],
                     'at': now}
        _event(state, event='ADOPTED', symbol=sym, qty=qty, cost_basis=round(cost, 2), stop_kept=bool(others))
        changed = True
    state['owned'] = owned
    return changed


def _recover(api, state, positions, week, now):
    """Take ownership back after the state file was lost.

    Without the state file the engine would not know that the positions it
    bought are its own: no stop, no weekly sale. The broker still holds the
    history, so rebuild from our own client order ids (prefix ``TAG``): the
    names we bought and still hold (or have an open buy for), the cash flow
    of every filled order (the 15 % loss rule needs it), and this week's
    decision if it was already made. Never places an order. Returns True when
    something was recovered.
    """
    limit = 500
    try:
        history = api.get_orders(limit=limit, status='all', nested=False) or []
    except Exception:  # noqa: BLE001 - recovery is retried on the next tick while the state stays empty
        return False
    mine = [o for o in history if isinstance(o, dict) and str(o.get('client_order_id') or '').startswith(TAG)]
    if not mine:
        return False
    truncated = len(history) >= limit
    net_qty, in_flight, flows, orders, decided = {}, set(), 0.0, {}, False
    for o in mine:
        cid = str(o['client_order_id'])
        sym, side = key(o.get('symbol')), str(o.get('side') or '')
        parts = cid[len(TAG):].rsplit('-', 2)
        day = parts[1][:4] + '-' + parts[1][4:] if len(parts) == 3 and len(parts[1]) >= 6 else ''
        status = str(o.get('status') or '')
        filled = _f(o.get('filled_qty'))
        notional = filled * _f(o.get('filled_avg_price'))
        sign = 1.0 if side == 'buy' else -1.0
        terminal = status in TERMINAL
        rec = {'symbol': o.get('symbol'), 'side': side, 'day': day, 'accounted': terminal, 'kind': 'market',
               'status': status, 'submitted_at': now, 'recovered': True}
        if terminal:
            rec['filled_notional'] = round(notional, 2)
            flows += sign * notional
        elif side == 'buy':
            in_flight.add(sym)
        orders[cid] = rec
        net_qty[sym] = net_qty.get(sym, 0.0) + sign * filled
        decided = decided or day == week
    owned = sorted(s for s in (in_flight | {k for k, q in net_qty.items() if q > 1e-9 and k in positions}))
    state['orders'] = dict(orders, **(state.get('orders') or {}))
    state['owned'] = sorted(set(state.get('owned') or []) | set(owned))
    if truncated:  # history cut off: use the cost of what we hold instead of a partial cash flow
        flows = sum(_f(positions[k].get('cost_basis'), _f(positions[k].get('market_value'))) for k in owned if k in positions)
    state['net_cash_out'] = _f(state.get('net_cash_out')) + flows
    if decided:
        state['decided_week'] = week
    _event(state, event='RECOVERED', owned=state['owned'], orders=len(orders), net_cash_out=round(flows, 2),
           history_truncated=truncated, decided_this_week=decided)
    return True


def _sell_owned(api, state, symbol, week, qty, now, sleep):
    """Sell a name. An owner-approved stop on it is cancelled first and the sale
    waits until the broker no longer holds the shares for it. Without that the
    broker refuses the sale, and a stop left open could sell a second time.
    Returns the client order id, or None when it has to wait for the next tick."""
    stops = [o for o in _open_orders(api) if key(o.get('symbol')) == key(symbol)]
    if stops:
        for o in stops:
            if str(o.get('side')) == 'sell' and str(o.get('client_order_id') or '').startswith(STOP_PREFIX):
                try:
                    api.cancel_order(o.get('id'))
                except Exception as exc:  # noqa: BLE001 - retried next tick
                    state.setdefault('deferred_exits', {})[symbol] = type(exc).__name__
        for _ in range(CANCEL_POLLS):
            if not [o for o in _open_orders(api) if key(o.get('symbol')) == key(symbol)]:
                break
            sleep(2)
        else:
            state.setdefault('deferred_exits', {})[symbol] = 'STOP_NOT_CANCELLED'
            return None
        if key(symbol) not in _positions(api):  # the stop filled first: nothing left to sell
            (state.get('deferred_exits') or {}).pop(symbol, None)
            return None
    (state.get('deferred_exits') or {}).pop(symbol, None)
    return _submit(api, state, symbol, 'sell', week, qty=qty, now=now)


def _session_ready(clock, now):
    """Regular session open and at least MIN_AFTER_OPEN_MIN minutes old."""
    if not isinstance(clock, dict) or clock.get('is_open') is not True:
        return False
    close = clock.get('next_close')
    try:
        close_ts = datetime.fromisoformat(str(close).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return False
    left_min = (close_ts - now) / 60
    if left_min < 10:
        return False
    # The regular session always opens 09:30 New York time, also on short
    # days, so the age is measured from the open and not from the close.
    ny = datetime.fromtimestamp(now, UTC).astimezone(NY)
    open_ts = ny.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
    return (now - open_ts) / 60 >= MIN_AFTER_OPEN_MIN


def tick(root, now=None, *, paper=False, trading_base='', api=None, fetch=None, sleep=time.sleep):
    """Monitor on every call; decide once per ISO week during the session."""
    def report(status, **kw):
        return {'schema': SCHEMA, 'state': status, 'paper_only': True, **kw}
    if paper is not True or str(trading_base).rstrip('/') != PAPER_BASE:
        return report('PAPER_REQUIRED')
    if api is None:
        return report('NO_API')
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, UTC)
    iso = stamp.isocalendar()
    week = f'{iso[0]}-W{iso[1]:02d}'
    state = read_state(root)
    state_lost = not state
    state = state or {'schema': SCHEMA, 'owned': [], 'orders': {}, 'net_cash_out': 0.0,
                      'killed': False, 'history': []}
    if state_lost and _recover(api, state, _positions(api), week, now):
        write_state(root, state)  # claim the names at once; the old engine must not see them as unowned
    _reconcile(api, state, now)
    pending = sum(1 for r in (state.get('orders') or {}).values() if not r.get('accounted'))
    positions = _positions(api)
    if pending == 0 and _adopt(api, state, positions, now):
        write_state(root, state)  # the old engine sees the claim from here
    owned = list(state.get('owned') or [])
    mine = {key(s): positions[key(s)] for s in owned if key(s) in positions}
    market_value = sum(_f(p.get('market_value')) for p in mine.values())
    pnl = market_value - _f(state.get('net_cash_out'))
    budget = _f(state.get('budget_usd'))
    orders_sent = []
    session_ok = None

    def session():
        nonlocal session_ok
        if session_ok is None:
            try:
                session_ok = _session_ready(api.clock(), now)
            except Exception:  # noqa: BLE001 - no session, no orders
                session_ok = False
        return session_ok

    # Hard stop: 15 % loss on the managed part, then close and stop for good.
    if not pending and not state.get('killed') and trend_risk.kill_hit(pnl, budget, KIND):
        state['killed'] = True
        _event(state, event='KILL_SWITCH', pnl=round(pnl, 2), budget=round(budget, 2))
    if state.get('killed') and mine and not pending and session():
        for s in owned:
            p = mine.get(key(s))
            if p:
                cid = _sell_owned(api, state, s, stamp.strftime('%Y-%m-%d'), p.get('qty'), now, sleep)
                if cid:
                    orders_sent.append(cid)

    in_flight = {key(r['symbol']) for r in (state.get('orders') or {}).values() if not r.get('accounted')}
    keep = set(state.get('target_held') or []) if not state.get('killed') else set()
    state['owned'] = [s for s in owned if key(s) in mine or key(s) in in_flight or s in keep]

    for s in sorted(state.get('deferred_exits') or {}):
        p = mine.get(key(s))
        if p and not pending and session():
            cid = _sell_owned(api, state, s, week, p.get('qty'), now, sleep)
            if cid:
                orders_sent.append(cid)

    due = state.get('decided_week') != week
    if not due or state.get('killed') or pending or fetch is None or not session():
        write_state(root, state)
        return report('KILLED' if state.get('killed') else 'MONITORED', pending_orders=pending,
                      owned=state['owned'], pnl_usd=round(pnl, 2), budget_usd=round(budget, 2),
                      orders_sent=orders_sent)

    start = datetime.fromtimestamp(now - trend_shadow.LOOKBACK_DAYS * 86400, UTC).strftime('%Y-%m-%dT00:00:00Z')
    yesterday = datetime.fromtimestamp(now - 86400, UTC).strftime('%Y-%m-%d')
    bars = trend_shadow._completed_closes(fetch('stocks', universe(root), start), yesterday)
    day = bars[REGIME][-1][0] if bars.get(REGIME) else None
    closes = {s: [c for _, c in v] for s, v in bars.items() if day and v[-1][0] == day}
    if not closes:
        write_state(root, state)
        return report('DATA_UNAVAILABLE', owned=state['owned'])

    equity = _f((api.account() or {}).get('equity'))
    if equity <= 0:
        write_state(root, state)
        return report('ACCOUNT_UNAVAILABLE', owned=state['owned'])
    if budget <= 0:
        budget = state['budget_usd'] = trend_risk.budget_for(equity, KIND)

    held_before = {s for s in state['owned'] if key(s) in mine}
    regime_filter = regime_filter_on(root)
    held, regime = targets(closes, held_before, regime_filter)
    # A name without a fresh close keeps its current status.
    held |= {s for s in held_before if s not in closes}
    exits = sorted(held_before - held)
    # Strongest first (3/6/12 month return), so limited room goes to the best
    # names instead of the first in the alphabet.
    entries = trend_rank.rank(sorted(held - held_before), closes)
    for s in exits:
        cid = _sell_owned(api, state, s, week, mine[key(s)].get('qty'), now, sleep)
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
        left = trend_risk.room(equity, held_value, KIND)
        per = trend_risk.slot_notional(equity, len(held), KIND) * trend_risk.vol_scale(closes.get(REGIME))
        for s in candidates:
            notional = min(per, left)
            if notional < trend_risk.MIN_NOTIONAL:
                blocked.append(s)
                why[s] = 'FOR_LITE_ROM'
                state['owned'] = [x for x in state['owned'] if x != s]
                continue
            cid = _submit(api, state, s, 'buy', week, notional=notional, now=now)
            if cid:
                orders_sent.append(cid)
                left -= notional

    state['target_held'] = sorted(held)
    state['decided_week'] = week
    state['regime'] = regime
    _event(state, event='DECISION', bar_day=day, week=week, regime=regime, held=sorted(held),
           exits=exits, entries=[s for s in entries if s not in blocked],
           ranking=[[s, round(trend_rank.score(closes.get(s) or []) or 0.0, 4)] for s in trend_rank.rank(sorted(qualified(closes, regime_filter)[0]), closes)[:20]], regime_filter=regime_filter,
           blocked=sorted(set(blocked)),
           blocked_detail=trend_risk.blocked_detail(blocked, why, closes),
           entries_allowed=allowed, equity=round(equity, 2), pnl=round(pnl, 2))
    write_state(root, state)
    return report('DECIDED', bar_day=day, week=week, regime=regime, owned=state['owned'],
                  target_held=sorted(held), exits=exits, blocked=sorted(set(blocked)),
                  orders_sent=orders_sent, pnl_usd=round(pnl, 2), budget_usd=round(budget, 2))
