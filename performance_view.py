"""Read-only performance view: week/month results and trend vs SPY buy-and-hold.

Pure presentation data. No orders, no risk or strategy changes. Sources are the
bot's own state files and one cached Alpaca portfolio-history read (free).
"""
from __future__ import annotations

import json
import math

FRESH_SEC = 60  # open-position snapshot must be this fresh, else shown as unknown
import time
from datetime import UTC, datetime
from pathlib import Path

CACHE_SECONDS = 600
_cache = {'ts': 0.0, 'value': None}

# Offline study of 13 Dec 2026 (daily data 2016-2026, weekly rebalance, 5 bp per side).
# Static reference numbers, not live results. See claude/historisk-studie-2026-12-13.md.
STUDY_STOCKS = {
    'title': 'Historisk studie 13.12.2026 (aksjer, %/år, test 2024–26)',
    'rows': [
        {'name': 'SPY kjøp og hold', 'annual_pct': 15.7, 'max_drawdown_pct': -18.8},
        {'name': 'Trend alle aksjer (100d snitt, SPY over 200d)', 'annual_pct': 15.8, 'max_drawdown_pct': -16.2},
    ],
    'note': 'Trendfilteret ga lavere fall, men ikke høyere avkastning enn å eie SPY. '
            'Aksjeuniverset er dagens vinnere brukt bakover, så tallene er optimistiske.',
}

EXPLAIN = {
    'realized': 'Realisert resultat er penger du faktisk har låst inn: posisjonen er solgt, gevinst eller tap er endelig.',
    'unrealized': 'Urealisert resultat er papirgevinst eller papirtap på posisjoner som fortsatt er åpne. '
                  'Det endrer seg med prisen og kan bli borte før posisjonen selges.',
    'where': 'Kontoens totale resultat (grafene under) er realisert + urealisert, regnet fra Alpaca portfolio equity.',
}


def _period_key(day: str, mode: str) -> str:
    d = datetime.strptime(day[:10], '%Y-%m-%d')
    if mode == 'week':
        iso = d.isocalendar()
        return f'{iso[0]}-U{iso[1]:02d}'
    return day[:7]


def aggregate_nav(rows, mode):
    """rows: [(day, nav)] oldest first. Returns [{period, ret_pct}] vs previous period close (base 1.0)."""
    last = {}
    order = []
    for day, nav in rows:
        k = _period_key(day, mode)
        if k not in last:
            order.append(k)
        last[k] = nav
    out, prev = [], 1.0
    for k in order:
        out.append({'period': k, 'ret_pct': round((last[k] / prev - 1) * 100, 2)})
        prev = last[k]
    return out


def aggregate_equity(rows, mode):
    """rows: [(day, equity)]. Returns [{period, pnl_usd, ret_pct}] from period-end equity."""
    last, order = {}, []
    for day, eq in rows:
        k = _period_key(day, mode)
        if k not in last:
            order.append(k)
        last[k] = eq
    out = []
    prev = rows[0][1] if rows else None
    for k in order:
        if prev:
            out.append({'period': k, 'pnl_usd': round(last[k] - prev, 2),
                        'ret_pct': round((last[k] / prev - 1) * 100, 2)})
        prev = last[k]
    return out


def trend_vs_spy(state):
    hist = (state or {}).get('history') or []
    series = {'aksjer': [], 'etf': [], 'krypto': [], 'spy': []}
    for h in hist:
        sd, cd = h.get('stock_day'), h.get('crypto_day')
        if sd:
            if h.get('stock_nav') is not None:
                series['aksjer'].append((sd, h['stock_nav']))
            if h.get('etf_nav') is not None:
                series['etf'].append((sd, h['etf_nav']))
            if h.get('spy_hold_nav') is not None:
                series['spy'].append((sd, h['spy_hold_nav']))
        if cd and h.get('crypto_nav') is not None:
            series['krypto'].append((cd, h['crypto_nav']))
    # Keep one point per day (the last).
    for k, rows in series.items():
        series[k] = sorted({d: v for d, v in rows}.items())
    last = {k: (v[-1][1] if v else None) for k, v in series.items()}
    ret = {k: (round((v - 1) * 100, 2) if v else None) for k, v in last.items()}
    diff = None
    if ret.get('aksjer') is not None and ret.get('spy') is not None:
        diff = round(ret['aksjer'] - ret['spy'], 2)
    return {
        'days': len(hist), 'since': hist[0].get('stock_day') or hist[0].get('crypto_day') if hist else None,
        'return_pct': ret, 'stocks_minus_spy_pct': diff,
        'chart': {k: [[d, round(v * 100, 3)] for d, v in rows] for k, rows in series.items()},
        'weekly': {k: aggregate_nav(rows, 'week') for k, rows in series.items()},
        'monthly': {k: aggregate_nav(rows, 'month') for k, rows in series.items()},
        'note': 'Skyggeberegning med virtuelle penger (indeks 100 ved start). Ingen ordre. '
                'Kort historikk betyr lite statistisk vekt.',
    }


def account_periods(history):
    ts = (history or {}).get('timestamp') or []
    eq = (history or {}).get('equity') or []
    rows = []
    for t, e in zip(ts, eq):
        try:
            e = float(e)
            if e > 0:
                rows.append((datetime.fromtimestamp(float(t), UTC).strftime('%Y-%m-%d'), e))
        except (TypeError, ValueError, OSError):
            continue
    if len(rows) < 2:
        return {'available': False, 'weekly': [], 'monthly': []}
    return {'available': True, 'weekly': aggregate_equity(rows, 'week')[-26:],
            'monthly': aggregate_equity(rows, 'month')[-12:], 'start_equity': round(rows[0][1], 2),
            'last_equity': round(rows[-1][1], 2)}


def unrealized(status, now=None):
    """Sum one complete, fresh broker snapshot, never table-price estimates.

    Missing valuations invalidate the total rather than silently reporting the
    known subtotal as account P/L. Realized-history health is independent of
    open-position coverage and must not invalidate a complete open snapshot.
    """
    now = time.time() if now is None else now
    unknown = {'usd': None, 'positions': None}
    if not isinstance(status, dict):
        return unknown
    meta, symbols = status.get('symbol_pnl'), status.get('symbols')
    if not isinstance(meta, dict) or not isinstance(symbols, dict):
        return unknown
    count = meta.get('open_positions_count')
    if (meta.get('positions_status') != 'OK' or type(count) is not int or count < 0
            or type(meta.get('open_unverified_rows')) is not int
            or meta['open_unverified_rows'] != 0):
        return unknown
    unknown = {'usd': None, 'positions': count}
    amounts, stamps, seen = [], set(), set()
    for name, row in symbols.items():
        pnl = row.get('pnl') if isinstance(row, dict) else None
        if not isinstance(pnl, dict) or pnl.get('open_state') not in ('OK', 'FLAT'):
            return unknown
        try:
            stamp = datetime.fromisoformat(str(pnl.get('open_asof')).replace('Z', '+00:00'))
            if stamp.tzinfo is None or not 0 <= now - stamp.timestamp() <= max(FRESH_SEC, min(300, pnl.get('open_max_age_sec') if type(pnl.get('open_max_age_sec')) in (int, float) else 0)):
                return unknown
        except (ValueError, TypeError, OverflowError, OSError):
            return unknown
        stamps.add(stamp)
        if pnl['open_state'] == 'FLAT':
            continue
        canonical = str(name).strip().upper().replace('/', '')
        if not canonical or canonical in seen:
            return unknown
        seen.add(canonical)
        amount = pnl.get('unrealized_usd')
        if amount is None or isinstance(amount, bool) or amount == '':
            return unknown
        try:
            amount = float(amount)
        except (TypeError, ValueError, OverflowError):
            return unknown
        if not math.isfinite(amount):
            return unknown
        amounts.append(amount)
    if len(amounts) != count or len(stamps) != 1:
        return unknown
    try:
        total = math.fsum(amounts)
    except OverflowError:
        return unknown
    return {'usd': round(total, 2), 'positions': count}


def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def build(state_dir, history_fetch=None, now=None):
    now = time.time() if now is None else now
    root = Path(state_dir)
    try:
        import trend_shadow
        shadow = trend_shadow.read_state(root)
    except Exception:
        shadow = {}
    hist = None
    cached = _cache['value']
    if cached is not None and now - _cache['ts'] < CACHE_SECONDS:
        hist = cached
    elif history_fetch:
        try:
            hist = history_fetch() or {}
            _cache.update(ts=now, value=hist)
        except Exception:
            hist = cached or {}
    return {'ok': True, 'generated_at': datetime.fromtimestamp(now, UTC).isoformat(timespec='seconds'),
            'trend': trend_vs_spy(shadow), 'study': STUDY_STOCKS,
            'account': account_periods(hist), 'unrealized': unrealized(_read(root / 'status.json'), now=now),
            'explain': EXPLAIN, 'paper_only': True}
