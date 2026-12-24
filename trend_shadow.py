"""Longer-horizon trend strategy, shadow only: never orders, never risk changes.

Stock sleeve: equal weight among universe names whose close is above their
100-day average, only while SPY is above its 200-day average; rebalanced on
the first evaluation of each ISO week. Crypto sleeve: 20-day breakout entry,
10-day low exit, equal weight. Both sleeves are tracked as virtual net asset
values with fixed per-side costs, beside a SPY buy-and-hold reference.

Selected after the 13 Dec 2026 offline study (dagsdata 2016-2026). The
shadow measures prospective results only. It has no order authority and no
automatic promotion; any trading use needs a separate owner decision.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = 'trend_shadow_v1'
STATE_FILE = 'trend_shadow.json'
STOCK_SMA = 100
REGIME_SMA = 200
BREAKOUT_IN = 20
BREAKOUT_OUT = 10
# Entry filter (owner approved 18 Dec 2026): a coin may only be bought while
# its close is above its own 200-day average and BTC is above its 200-day
# average. Exits are unchanged. Backtest 2021-2026 on the 12 coins: 2.9 %
# -> 10.3 % a year, worst fall -44 % -> -26 %. It only removes buys.
CRYPTO_TREND_SMA = 200
CRYPTO_REGIME = 'BTC/USD'
STOCK_SIDE_BP = 5.0
CRYPTO_SIDE_BP = 25.0
HISTORY_LIMIT = 1000
LOOKBACK_DAYS = 420  # calendar days, enough for 200+ trading sessions
DUE_HOUR_UTC = 22    # after the US close, also during daylight saving time
MAX_STOCKS = 80
# Global and multi-asset ETFs (US-listed): each held while above its 200-day
# average, 1/N weight, the rest parked in SHY. Added after the 13 Dec study.
ETFS = ('SPY', 'EFA', 'EWJ', 'EWG', 'EWU', 'EWC', 'EWA', 'EEM', 'FXI', 'INDA', 'EWZ',
        'GLD', 'SLV', 'TLT', 'IEF', 'DBC', 'VNQ', 'USO', 'UUP',
        'EWT', 'EWY', 'QQQ', 'XLK')
CASH_ETF = 'SHY'
ETF_SMA = 200
PAPER_TOTAL = 0.20      # same caps as trend_risk 'stocks'
PAPER_PER_NAME = 0.02
PAPER_MIN_WEIGHT = 0.0005
CRYPTO = ('BTC/USD', 'ETH/USD', 'SOL/USD', 'XRP/USD', 'DOGE/USD', 'LINK/USD', 'AVAX/USD',
          'LTC/USD', 'BCH/USD', 'DOT/USD', 'UNI/USD', 'AAVE/USD',
          'XTZ/USD')  # XTZ added 22 Dec 2026 (owner approved); SHIB/BAT rejected: thin books
CRYPTO_CORE = CRYPTO[:12]  # the experiment sleeve (market orders) stays on these
_SYMBOL = re.compile(r'[A-Z0-9./_-]{1,30}')


def _sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def stock_targets(closes, regime_symbol='SPY', regime_filter=True):
    """closes: {symbol: [close, ...] oldest first}. Returns equal weights."""
    spy = closes.get(regime_symbol) or []
    spy_avg = _sma(spy, REGIME_SMA)
    if regime_filter and (spy_avg is None or spy[-1] <= spy_avg):
        return {}, 'RISK_OFF' if spy_avg is not None else 'REGIME_HISTORY_SHORT'
    chosen = sorted(s for s, c in closes.items()
                    if s != regime_symbol and len(c) >= STOCK_SMA and c[-1] > _sma(c, STOCK_SMA))
    if not chosen:
        return {}, 'NO_TREND'
    return {s: 1.0 / len(chosen) for s in chosen}, ('RISK_ON' if not regime_filter or (spy_avg is not None and spy[-1] > spy_avg) else 'FILTER_OFF')


def etf_targets(closes):
    """Time-series trend per ETF; unheld share goes to the cash ETF."""
    weights = {s: 1.0 / len(ETFS) for s in ETFS
               if len(closes.get(s) or []) >= ETF_SMA and closes[s][-1] > _sma(closes[s], ETF_SMA)}
    rest = 1.0 - sum(weights.values())
    if rest > 1e-9 and closes.get(CASH_ETF):
        weights[CASH_ETF] = rest
    return weights


def crypto_entry_allowed(closes, symbol):
    """New crypto buys need the coin and BTC above their 200-day averages.
    Too little history blocks the buy."""
    for s in (symbol, CRYPTO_REGIME):
        c = closes.get(s) or []
        avg = _sma(c, CRYPTO_TREND_SMA)
        if avg is None or not c[-1] > avg:
            return False
    return True


CRYPTO_VOL_TARGET = 0.40   # annual volatility a new coin position is sized to
CRYPTO_VOL_DAYS = 30


def crypto_size_mult(closes, symbol):
    """Entry size factor 0..1: 40 % target volatility / the coin's 30-day volatility.
    It can only shrink a position, never enlarge it. Unknown volatility gives 1."""
    c = (closes.get(symbol) or [])[-CRYPTO_VOL_DAYS - 1:]
    if len(c) < CRYPTO_VOL_DAYS + 1 or min(c) <= 0:
        return 1.0
    r = [math.log(c[i + 1] / c[i]) for i in range(len(c) - 1)]
    mean = sum(r) / len(r)
    vol = math.sqrt(sum((x - mean) ** 2 for x in r) / len(r)) * math.sqrt(365)
    return 1.0 if vol <= 0 else min(1.0, CRYPTO_VOL_TARGET / vol)


STRESS_RET_DAYS = 28      # BTC return window
STRESS_VOL_DAYS = 20      # BTC realised-volatility window
STRESS_HIST_DAYS = 365    # earlier volatility observations the percentile is taken over
STRESS_PERCENTILE = 0.80


def _daily_vol(closes):
    r = [math.log(closes[i + 1] / closes[i]) for i in range(len(closes) - 1)]
    mean = sum(r) / len(r)
    return math.sqrt(sum((x - mean) ** 2 for x in r) / (len(r) - 1)) * math.sqrt(365)


def _quantile(values, q):
    v = sorted(values)
    pos = q * (len(v) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def market_distress(series):
    """Crypto stress flag from completed daily BTC closes, a list of (day, close).

    True when the 28-day return is negative and the 20-day annualised volatility
    (365 days/year, sample std) is above the 80th percentile of the 365 previous
    daily volatility values (today excluded). None when the data is too short,
    has gaps or contains bad values: callers must then not add risk. The flag
    can only be used to reduce exposure.
    Returns (flag, info dict).
    """
    need = STRESS_HIST_DAYS + STRESS_VOL_DAYS + 1
    rows = list(series or [])[-need:]
    if len(rows) < need:
        return None, {'reason': 'insufficient_history', 'bars': len(rows)}
    try:
        days = [datetime.strptime(d, '%Y-%m-%d').toordinal() for d, _ in rows]
    except (TypeError, ValueError):
        return None, {'reason': 'bad_dates'}
    closes = [c for _, c in rows]
    if any(days[i + 1] - days[i] != 1 for i in range(len(days) - 1)) \
            or any(not isinstance(c, (int, float)) or not math.isfinite(c) or c <= 0 for c in closes):
        return None, {'reason': 'gaps_or_bad_values'}
    vols = [_daily_vol(closes[i - STRESS_VOL_DAYS:i + 1]) for i in range(STRESS_VOL_DAYS, len(closes))]
    vol_now, hist = vols[-1], vols[:-1]
    threshold = _quantile(hist, STRESS_PERCENTILE)
    ret = closes[-1] / closes[-1 - STRESS_RET_DAYS] - 1
    flag = ret < 0 and vol_now > threshold
    return flag, {'ret28': round(ret, 4), 'vol20': round(vol_now, 4), 'vol_p80': round(threshold, 4)}


def crypto_targets(closes, previous, stops=None):
    """Breakout entry, ratcheting trailing stop on completed daily closes.

    A coin is bought on a 20-day breakout (filter above). Once held, its stop is
    the midpoint of the 20-day high/low channel and only ever moves up; a close
    below it exits. stops (symbol -> level) is updated in place; without it the
    stop is the current midpoint only.
    """
    held = set()
    stops = {} if stops is None else stops
    for s, c in closes.items():
        if len(c) < BREAKOUT_IN + 1:
            continue
        win = c[-BREAKOUT_IN - 1:]
        mid = (max(win) + min(win)) / 2
        if s in previous:
            stop = max(stops.get(s, 0.0), mid)
            if c[-1] >= stop:
                stops[s] = stop
                held.add(s)
        elif c[-1] > max(c[-BREAKOUT_IN - 1:-1]) and crypto_entry_allowed(closes, s):
            stops[s] = mid
            held.add(s)
        if s not in held:
            stops.pop(s, None)
    return ({s: 1.0 / len(held) for s in sorted(held)} if held else {}), sorted(held)


def _drift(sleeve, prices):
    """Weights after marking the sleeve's holdings to today's closes."""
    weights = sleeve.get('weights', {})
    last = sleeve.get('prices', {})
    ratio = {s: (prices[s] / last[s] if s in prices and s in last and last[s] > 0 else 1.0) for s in weights}
    total = 1.0 + sum(w * (ratio[s] - 1.0) for s, w in weights.items())
    return {s: (w * ratio[s] / total if total > 0 else 0.0) for s, w in weights.items()}


def paper_like_targets(closes, drifted, regime_filter=True):
    """Mirror of the PAPER stock/ETF engine (stock_trend_paper), for a fair
    comparison: ETFs held above their 200-day average, other names above
    their 100-day average while SPY is above its 200-day average. Names
    already held keep their drifted weight (PAPER never resizes); new names
    are added strongest first at min(2 %, 20 % / held count) while the 20 %
    total has room. The rest is cash (no return). Returns (weights, regime).
    """
    import trend_rank
    spy = closes.get('SPY') or []
    spy_avg = _sma(spy, REGIME_SMA)
    on = (spy_avg is not None and spy[-1] > spy_avg) or not regime_filter
    trending = set()
    for s, c in closes.items():
        if s == CASH_ETF:
            continue
        avg = _sma(c, ETF_SMA if s in ETFS else STOCK_SMA)
        if avg is not None and c[-1] > avg and (s in ETFS or on):
            trending.add(s)
    regime = 'RISK_ON' if on else ('RISK_OFF' if spy_avg is not None else 'REGIME_HISTORY_SHORT')
    keep = {s: w for s, w in drifted.items() if s in trending or s not in closes}
    new = trend_rank.rank(sorted(trending - set(keep)), closes)
    per = min(PAPER_PER_NAME, PAPER_TOTAL / max(1, len(trending)))
    room = PAPER_TOTAL - sum(keep.values())
    out = dict(keep)
    for s in new:
        w = min(per, room)
        if w < PAPER_MIN_WEIGHT:
            break
        out[s] = w
        room -= w
    return out, regime


def _apply(sleeve, prices, targets, side_bp):
    """Mark the previous weights to today's closes, then rebalance with costs."""
    nav = sleeve.get('nav', 1.0)
    weights = sleeve.get('weights', {})
    last = sleeve.get('prices', {})
    gross = 0.0
    for s, w in weights.items():
        if s in prices and s in last and last[s] > 0:
            gross += w * (prices[s] / last[s] - 1.0)
    nav *= 1.0 + gross
    # Weights drift with prices before the rebalance.
    drifted = {}
    if weights:
        total = 1.0 + gross
        for s, w in weights.items():
            r = prices[s] / last[s] if s in prices and s in last and last[s] > 0 else 1.0
            drifted[s] = w * r / total if total > 0 else 0.0
    if targets is None:
        targets = drifted
    turnover = sum(abs(targets.get(s, 0.0) - drifted.get(s, 0.0))
                   for s in set(targets) | set(drifted))
    nav *= 1.0 - turnover * side_bp / 1e4
    return {'nav': nav, 'weights': targets,
            'prices': {s: prices[s] for s in targets if s in prices}}, gross, turnover


def step(state, stock_day, stock_closes, crypto_day, crypto_closes, stock_universe=None, regime_filter=True):
    """Advance each sleeve by at most one new completed session. Pure.

    Stocks and SPY advance on US sessions; crypto advances on its own UTC
    days, so weekend crypto moves are evaluated on time. Returns the new
    state and a history row, or the unchanged state and None.
    """
    state = json.loads(json.dumps(state)) if state else {}
    new_stock = bool(stock_day) and bool(stock_closes) and state.get('stock_day') != stock_day
    new_crypto = bool(crypto_day) and bool(crypto_closes) and state.get('crypto_day') != crypto_day
    if not (new_stock or new_crypto):
        return state, None
    s_turn = c_turn = e_turn = p_turn = 0.0
    rebalance = False
    if new_stock:
        prices = {s: c[-1] for s, c in stock_closes.items() if c}
        iso = datetime.strptime(stock_day, '%Y-%m-%d').isocalendar()
        week = f'{iso[0]}-{iso[1]:02d}'
        rebalance = state.get('stock_week') != week
        own = {k: v for k, v in stock_closes.items() if stock_universe is None or k in stock_universe}
        targets, regime = stock_targets(own, regime_filter=regime_filter)
        stock, _, s_turn = _apply(state.get('stock', {}), prices,
                                  targets if rebalance else None, STOCK_SIDE_BP)
        if rebalance:
            state['stock_week'] = week
            state['stock_regime'] = regime
        etf, _, e_turn = _apply(state.get('etf', {}), prices,
                                etf_targets(stock_closes) if rebalance else None, STOCK_SIDE_BP)
        state['etf'] = etf
        spy = prices.get('SPY')
        ref = state.get('spy_reference') or ({'nav': 1.0, 'price': spy} if spy else None)
        if ref and spy and ref.get('price'):
            ref = {'nav': ref['nav'] * spy / ref['price'], 'price': spy}
        # Fair comparison: the same rules and sizing as the PAPER engine.
        paper_sleeve = state.get('paper_like', {})
        ptargets = None
        if rebalance:
            ptargets, pregime = paper_like_targets(stock_closes, _drift(paper_sleeve, prices), regime_filter)
            state['paper_like_regime'] = pregime
        paper_like, _, p_turn = _apply(paper_sleeve, prices, ptargets, STOCK_SIDE_BP)
        state.update(stock=stock, spy_reference=ref, stock_day=stock_day, paper_like=paper_like)
    if new_crypto:
        cprices = {s: c[-1] for s, c in crypto_closes.items() if c}
        held_before = set(state.get('crypto', {}).get('weights', {}))
        stops = dict(state.get('crypto_stops') or {})
        ctargets, held = crypto_targets(crypto_closes, held_before, stops)
        state['crypto_stops'] = stops
        crypto, _, c_turn = _apply(state.get('crypto', {}), cprices, ctargets, CRYPTO_SIDE_BP)
        state.update(crypto=crypto, crypto_day=crypto_day, crypto_held=held)
    stock = state.get('stock', {})
    crypto = state.get('crypto', {})
    ref = state.get('spy_reference')
    row = {'stock_day': state.get('stock_day'), 'crypto_day': state.get('crypto_day'),
           'stock_nav': round(stock.get('nav', 1.0), 6), 'crypto_nav': round(crypto.get('nav', 1.0), 6),
           'spy_hold_nav': round(ref['nav'], 6) if ref else None,
           'etf_nav': round(state.get('etf', {}).get('nav', 1.0), 6),
           'etf_positions': len([w for w in state.get('etf', {}).get('weights', {}) if w != CASH_ETF]),
           'etf_turnover': round(e_turn, 4),
           'paper_like_nav': round(state.get('paper_like', {}).get('nav', 1.0), 6),
           'paper_like_positions': len(state.get('paper_like', {}).get('weights', {})),
           'stock_positions': len(stock.get('weights', {})),
           'crypto_positions': len(crypto.get('weights', {})),
           'stock_regime': state.get('stock_regime'), 'stock_rebalanced': rebalance,
           'stock_turnover': round(s_turn, 4), 'crypto_turnover': round(c_turn, 4)}
    history = (state.get('history') or [])[-(HISTORY_LIMIT - 1):] + [row]
    state.update(schema=SCHEMA, history=history, order_authority=False, auto_promotion=False)
    return state, row


def read_state(root):
    path = Path(root) / STATE_FILE
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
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


def universe(root):
    """Read-only stock list from the persisted control state, else the seed."""
    for path in (Path(root) / 'control.json', Path(__file__).with_name('control.json')):
        try:
            symbols = json.loads(path.read_text(encoding='utf-8')).get('symbols')
        except (OSError, ValueError, AttributeError):
            continue
        if isinstance(symbols, list):
            clean = [s for s in symbols if isinstance(s, str) and _SYMBOL.fullmatch(s) and '/' not in s]
            if clean:
                return sorted(set(clean[:MAX_STOCKS]) | {'SPY'})
    return ['SPY']


def summary(state):
    hist = state.get('history') or []
    if not hist:
        return {'days': 0}
    last = hist[-1]
    return {'days': len(hist), 'since': hist[0].get('stock_day') or hist[0].get('crypto_day'),
            'stock_day': last.get('stock_day'), 'crypto_day': last.get('crypto_day'),
            'stock_return_pct': round((last['stock_nav'] - 1) * 100, 3),
            'crypto_return_pct': round((last['crypto_nav'] - 1) * 100, 3),
            'etf_return_pct': round((last.get('etf_nav', 1.0) - 1) * 100, 3),
            'etf_positions': last.get('etf_positions'),
            'paper_like_return_pct': round((last.get('paper_like_nav', 1.0) - 1) * 100, 3),
            'paper_like_positions': last.get('paper_like_positions'),
            'spy_hold_return_pct': round((last['spy_hold_nav'] - 1) * 100, 3) if last.get('spy_hold_nav') else None,
            'stock_positions': last['stock_positions'], 'crypto_positions': last['crypto_positions'],
            'stock_regime': last.get('stock_regime')}


def _completed_closes(bars, last_day):
    """Only daily bars dated on or before last_day (a completed session)."""
    out = {}
    for s, rows in (bars or {}).items():
        series = []
        for b in rows or []:
            t, c = b.get('t'), b.get('c')
            if isinstance(t, str) and t[:10] <= last_day and isinstance(c, (int, float)) and c > 0 and math.isfinite(c):
                series.append((t[:10], float(c)))
        series.sort()
        if series:
            out[s] = series
    return out


def tick(root, now=None, *, paper=False, fetch=None):
    """At most one evaluation per UTC day after the US close. Never orders."""
    def report(state, **kw):
        return {'schema': SCHEMA, 'state': state, 'order_authority': False,
                'auto_promotion': False, **kw}
    if paper is not True:
        return report('PAPER_REQUIRED')
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, UTC)
    today = stamp.strftime('%Y-%m-%d')
    state = read_state(root)
    if stamp.hour < DUE_HOUR_UTC or state.get('evaluated_utc_day') == today:
        return report('NOT_DUE', **summary(state))
    if fetch is None:
        return report('NO_DATA_SOURCE')
    start = datetime.fromtimestamp(now - LOOKBACK_DAYS * 86400, UTC).strftime('%Y-%m-%dT00:00:00Z')
    yesterday = datetime.fromtimestamp(now - 86400, UTC).strftime('%Y-%m-%d')
    # After 22 UTC today's US session has closed; today's UTC crypto day has not.
    stock_universe = set(universe(root))
    symbols = sorted(stock_universe | set(ETFS) | {CASH_ETF})
    stocks = _completed_closes(fetch('stocks', symbols, start), today)
    crypto = _completed_closes(fetch('crypto', list(CRYPTO), start), yesterday)
    if not stocks.get('SPY') and not crypto:
        return report('DATA_UNAVAILABLE', **summary(state))
    day = stocks['SPY'][-1][0] if stocks.get('SPY') else None
    # Use only symbols that have a close on the same latest session.
    sc = {s: [c for _, c in v] for s, v in stocks.items() if v[-1][0] == day} if day else {}
    cday = max((v[-1][0] for v in crypto.values()), default=None)
    cc = {s: [c for _, c in v] for s, v in crypto.items() if v[-1][0] == cday}
    try:  # same switch as the PAPER engine (owner decision 20 Dec 2026)
        import stock_trend_paper
        regime_filter = stock_trend_paper.regime_filter_on(root)
    except Exception:
        regime_filter = True
    state, row = step(state, day, sc, cday, cc, stock_universe, regime_filter)
    state['evaluated_utc_day'] = today
    write_state(root, state)
    try:  # read-only learning log; never allowed to disturb the shadow
        import rejected_tracker
        rejected_tracker.observe(root, stocks, crypto)
    except Exception:  # noqa: BLE001
        pass
    return report('EVALUATED' if row else 'SESSION_ALREADY_RECORDED', **summary(state))


def alpaca_daily_fetch(cfg):
    """Bounded daily-bar reader using the bot's existing Alpaca budget."""
    from trading_bot import AlpacaRest

    def fetch(kind, symbols, start):
        if (cfg.paper is not True or cfg.trading_base.rstrip('/') != 'https://paper-api.alpaca.markets'
                or cfg.data_base.rstrip('/') != 'https://data.alpaca.markets'):
            raise ValueError('paper_required')
        if kind not in ('stocks', 'crypto'):
            raise ValueError('kind')
        if kind == 'stocks':
            url = 'https://data.alpaca.markets/v2/stocks/bars'
            base = {'timeframe': '1Day', 'start': start, 'feed': 'iex', 'adjustment': 'all', 'limit': 10000}
        else:
            url = 'https://data.alpaca.markets/v1beta3/crypto/us/bars'
            base = {'timeframe': '1Day', 'start': start, 'limit': 10000}
        out = {}
        api = AlpacaRest(cfg)
        try:
            for i in range(0, len(symbols), 40):
                token = None
                for _ in range(4):  # bounded pagination
                    params = dict(base, symbols=','.join(symbols[i:i + 40]))
                    if token:
                        params['page_token'] = token
                    data = api._req('GET', url, params=params, timeout=(3, 10), budget_reserve=20) or {}
                    for s, rows in (data.get('bars') or {}).items():
                        out.setdefault(s, []).extend(rows if isinstance(rows, list) else [])
                    token = data.get('next_page_token')
                    if not token:
                        break
        finally:
            api.s.close()
        return out
    return fetch
