"""Learning from rejected and accepted trend candidates. Read and log only.

For every weekly stock/ETF decision day and every crypto breakout day, each
candidate is labelled with the rule outcome and the price is remembered. Later
daily closes give the forward return after 1, 3, 7, 14, 30 and 60 calendar
days. The summary then shows which filters block names that went on to win
(a filter that costs winners) and which block names that went on to lose (a
filter that protects).

Labels are rule outcomes on daily closes, not proof that an order was or was
not sent. A rejected name has no real fill price, so the result is a
hypothetical price outcome from the decision-day close. Daily bars cannot
measure the 1-hour horizon.

No orders, no risk changes, no effect on trading. Failures here never reach
the engines (the caller wraps ``observe`` in a broad guard).
"""
from __future__ import annotations

import json
import math
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

SCHEMA = 'rejected_tracker_v1'
STATE_FILE = 'rejected_tracker.json'
HORIZONS = (1, 3, 7, 14, 30, 60)   # calendar days
MAX_PENDING = 4000
MAX_STATE_BYTES = 2 * 1024 * 1024
STOCK_SMA = 100
ETF_SMA = 200
REGIME_SMA = 200
BREAKOUT_IN = 20
CRYPTO_FILTER_SMA = 200
ETFS = ('SPY', 'EFA', 'EWJ', 'EWG', 'EWU', 'EWC', 'EWA', 'EEM', 'FXI', 'INDA', 'EWZ',
        'GLD', 'SLV', 'TLT', 'IEF', 'DBC', 'VNQ', 'USO', 'UUP',
        'EWT', 'EWY', 'QQQ', 'XLK')


def _sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def _date(text):
    return datetime.strptime(text, '%Y-%m-%d').replace(tzinfo=UTC)


def _week(day):
    iso = _date(day).isocalendar()
    return f'{iso[0]}-W{iso[1]:02d}'


def classify_stocks(series):
    """series: {symbol: [(day, close), ...] oldest first}, all ending on the same day.
    Returns {symbol: category} using the same rules as the stock trend engine."""
    closes = {s: [c for _, c in v] for s, v in series.items() if v}
    spy = closes.get('SPY') or []
    spy_avg = _sma(spy, REGIME_SMA)
    if spy_avg is None:
        return {}
    risk_on = spy[-1] > spy_avg
    out = {}
    for s, c in closes.items():
        if s == 'SHY':  # cash parking only, not a candidate
            continue
        if s in ETFS:
            avg = _sma(c, ETF_SMA)
            if avg is not None:
                out[s] = 'ETF_pass' if c[-1] > avg else 'ETF_below200'
            continue
        avg = _sma(c, STOCK_SMA)
        if avg is None:
            continue
        above = c[-1] > avg
        if above and risk_on:
            out[s] = 'STOCK_pass'
        elif above:
            out[s] = 'STOCK_blocked_by_SPY_regime'
        else:
            out[s] = 'STOCK_below100' if risk_on else 'STOCK_below100_regimeoff'
    return out


def classify_crypto(series):
    """Only 20-day breakouts are candidates. 'BRK_below_SMA200' marks breakouts a
    200-day filter would have rejected (the filter is not active in the engine)."""
    out = {}
    for s, v in series.items():
        c = [x for _, x in v]
        if len(c) < max(BREAKOUT_IN + 1, CRYPTO_FILTER_SMA):
            continue
        if c[-1] > max(c[-BREAKOUT_IN - 1:-1]):
            out[s] = 'BRK_pass' if c[-1] > _sma(c, CRYPTO_FILTER_SMA) else 'BRK_below_SMA200'
    return out


def _price_on_or_after(v, target):
    for day, close in v:
        if day >= target:
            return day, close
    return None


def step(state, stocks, crypto):
    """Pure. stocks/crypto: {symbol: [(day, close)...]} of completed daily bars."""
    state = json.loads(json.dumps(state)) if state else {}
    state.setdefault('pending', [])
    state.setdefault('stats', {})
    state.setdefault('seen', {})
    # 1) measure what is due
    latest = {}
    for kind, data in (('stocks', stocks), ('crypto', crypto)):
        for s, v in (data or {}).items():
            latest[(kind, s)] = v
    keep = []
    for ob in state['pending']:
        v = latest.get((ob['kind'], ob['sym']))
        done = ob.setdefault('done', [])
        if v:
            for h in HORIZONS:
                if h in done:
                    continue
                target = (_date(ob['day']) + timedelta(days=h)).strftime('%Y-%m-%d')
                if v[-1][0] < target:
                    continue
                hit = _price_on_or_after(v, target)
                if hit and ob['price'] > 0:
                    ret = hit[1] / ob['price'] - 1.0
                    if math.isfinite(ret):
                        st = state['stats'].setdefault(f"{ob['kind']}|{ob['cat']}|{h}", {'n': 0, 'sum': 0.0, 'wins': 0})
                        st['n'] += 1
                        st['sum'] += ret
                        st['wins'] += 1 if ret > 0 else 0
                done.append(h)
        if len(done) < len(HORIZONS):
            keep.append(ob)
    state['pending'] = keep
    # 2) record new observations (stocks once per ISO week, crypto once per day)
    s_day = max((v[-1][0] for v in (stocks or {}).values() if v), default=None)
    if s_day and 'SPY' in (stocks or {}) and stocks['SPY'][-1][0] == s_day and state['seen'].get('stocks_week') != _week(s_day):
        same = {s: v for s, v in stocks.items() if v and v[-1][0] == s_day}
        cats = classify_stocks(same)
        if cats:
            state['seen']['stocks_week'] = _week(s_day)
            for s, cat in sorted(cats.items()):
                state['pending'].append({'kind': 'stocks', 'sym': s, 'cat': cat, 'day': s_day, 'price': same[s][-1][1]})
    c_day = max((v[-1][0] for v in (crypto or {}).values() if v), default=None)
    if c_day and state['seen'].get('crypto_day') != c_day:
        same = {s: v for s, v in crypto.items() if v and v[-1][0] == c_day}
        state['seen']['crypto_day'] = c_day
        for s, cat in sorted(classify_crypto(same).items()):
            state['pending'].append({'kind': 'crypto', 'sym': s, 'cat': cat, 'day': c_day, 'price': same[s][-1][1]})
    if len(state['pending']) > MAX_PENDING:
        state['pending'] = state['pending'][-MAX_PENDING:]
    state.update(schema=SCHEMA, order_authority=False)
    return state


def summary(state):
    rows = {}
    for k, st in (state.get('stats') or {}).items():
        kind, cat, h = k.split('|')
        if st['n']:
            rows.setdefault(f'{kind}:{cat}', {})[f'{h}d'] = {
                'n': st['n'], 'mean_pct': round(100 * st['sum'] / st['n'], 3),
                'hit_pct': round(100 * st['wins'] / st['n'], 1)}
    return {'pending': len(state.get('pending') or []), 'categories': rows}


def read_state(root):
    path = Path(root) / STATE_FILE
    try:
        if path.stat().st_size > MAX_STATE_BYTES:
            return {}
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) and data.get('schema') == SCHEMA else {}
    except (OSError, ValueError):
        return {}


def write_state(root, state):
    path = Path(root) / STATE_FILE
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, separators=(',', ':')), encoding='utf-8')
    os.replace(tmp, path)


def observe(root, stocks, crypto):
    """Update the state file from completed daily bars. Returns the summary."""
    state = step(read_state(root), stocks, crypto)
    write_state(root, state)
    return summary(state)
