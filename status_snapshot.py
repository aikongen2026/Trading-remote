"""Compact, read-only status summary written to the log for monitoring.

The scheduled checks read Render logs instead of logging in to the
dashboard. Every 15 minutes the bot prints one ``STATUS_SNAPSHOT`` line with
what the front page shows: engine and PAPER/SIM state, controls, P/L
summary, open positions, open orders, the crypto trend engine, the trend
shadow, storage and memory. It only reads local state files. Secret-like
keys are redacted and no account numbers, tokens or URLs with credentials
are included.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

INTERVAL_SEC = 15 * 60
OPEN_ORDER = {'new', 'accepted', 'pending_new', 'partially_filled', 'held', 'pending_replace', 'pending_cancel'}
_REDACT = re.compile(r'(token|secret|password|passwd|api_?key|key_id|account_number|account_id|authorization|cookie)', re.IGNORECASE)


def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _num(value, digits=2):
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return round(out, digits) if math.isfinite(out) else None


def _redact(value, depth=0):
    if depth > 8:
        return None
    if isinstance(value, dict):
        return {k: ('[redacted]' if _REDACT.search(str(k)) else _redact(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, depth + 1) for v in value[:40]]
    if isinstance(value, str) and len(value) > 300:
        return value[:300] + '…'
    return value


def _age(stamp, now):
    try:
        return round(now - datetime.fromisoformat(str(stamp)).timestamp(), 1)
    except (TypeError, ValueError):
        return None


FEE_TYPES = {'CFEE', 'FEE'}
FEE_WINDOW_DAYS = 7


def fill_fee_summary(state_dir, now=None, days=FEE_WINDOW_DAYS):
    """Fills, notional and broker fees per symbol from the archived activities.

    Read-only over broker_history.sqlite. Crypto fees (CFEE) are charged in
    the asset; they are valued at the activity price. Order types come from
    the archived orders, so limit (usually maker) and market (taker) fills
    can be told apart.
    """
    now = time.time() if now is None else now
    path = Path(state_dir) / 'broker_history.sqlite'
    if not path.is_file():
        return {'state': 'NO_ARCHIVE'}
    since = datetime.fromtimestamp(now - days * 86400).astimezone().isoformat()
    per = {}
    crypto_days = {}
    unscoped = []
    try:
        with closing(sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=5)) as db:
            types = {}
            for (raw,) in db.execute('SELECT payload FROM orders'):
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict) and o.get('id'):
                    types[str(o['id'])] = str(o.get('type') or o.get('order_type') or '')
            for (raw,) in db.execute('SELECT payload FROM activities'):
                try:
                    a = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(a, dict):
                    continue
                kind = str(a.get('activity_type') or '').upper()
                stamp = str(a.get('transaction_time') or a.get('date') or a.get('created_at') or '')
                try:
                    if datetime.fromisoformat(stamp).timestamp() < now - days * 86400:
                        continue
                except ValueError:
                    continue
                raw_sym = str(a.get('symbol') or '')
                sym = raw_sym.upper().replace('/', '') or '?'
                if kind == 'FILL' and '/' in raw_sym:
                    crypto_days.setdefault(stamp[:10], set()).add(sym)
                if kind in FEE_TYPES and sym == '?':
                    # Cash-only crypto fee rows carry no symbol or order id.
                    unscoped.append(a)
                    continue
                row = per.setdefault(sym, {'fills': 0, 'notional': 0.0, 'fee_usd': 0.0, 'limit_fills': 0,
                                           'market_fills': 0})
                if kind == 'FILL':
                    row['fills'] += 1
                    row['notional'] += abs(_num(a.get('qty'), 12) or 0) * (_num(a.get('price'), 12) or 0)
                    otype = types.get(str(a.get('order_id')), '')
                    if otype == 'limit':
                        row['limit_fills'] += 1
                    elif otype == 'market':
                        row['market_fills'] += 1
                elif kind in FEE_TYPES:
                    qty = abs(_num(a.get('qty'), 12) or 0)
                    price = _num(a.get('price'), 12)
                    amount = abs(_num(a.get('net_amount'), 6) or 0)
                    row['fee_usd'] += qty * price if qty and price else amount
    except sqlite3.Error as exc:
        return {'state': 'ARCHIVE_ERROR', 'error': type(exc).__name__}
    # A symbol-less fee goes to the only crypto symbol filled that day; if
    # there were several or none, it is shown as an unattributed crypto fee.
    for a in unscoped:
        stamp = str(a.get('transaction_time') or a.get('date') or a.get('created_at') or '')
        day_syms = crypto_days.get(stamp[:10]) or set()
        sym = next(iter(day_syms)) if len(day_syms) == 1 else 'CRYPTO_UNATTRIBUTED'
        row = per.setdefault(sym, {'fills': 0, 'notional': 0.0, 'fee_usd': 0.0, 'limit_fills': 0,
                                   'market_fills': 0})
        qty = abs(_num(a.get('qty'), 12) or 0)
        price = _num(a.get('price'), 12)
        row['fee_usd'] += qty * price if qty and price else abs(_num(a.get('net_amount'), 6) or 0)
    out = {}
    for sym, row in per.items():
        if not row['fills'] and not row['fee_usd']:
            continue
        out[sym] = {'fills': row['fills'], 'notional_usd': round(row['notional'], 2),
                    'fee_usd': round(row['fee_usd'], 4),
                    'fee_bps': round(1e4 * row['fee_usd'] / row['notional'], 2) if row['notional'] else None,
                    'limit_fills': row['limit_fills'], 'market_fills': row['market_fills']}
    total_n = sum(v['notional_usd'] for v in out.values())
    total_f = sum(v['fee_usd'] for v in out.values())
    return {'state': 'OK', 'days': days, 'since': since[:19], 'symbols': dict(sorted(out.items())[:60]),
            'total_notional_usd': round(total_n, 2), 'total_fee_usd': round(total_f, 4),
            'total_fee_bps': round(1e4 * total_f / total_n, 2) if total_n else None}


def build(state_dir, now=None, memory=None):
    now = time.time() if now is None else now
    root = Path(state_dir)
    st = _read(root / 'status.json')
    control = _read(root / 'control.json')
    saxo = _read(root / 'saxo_sim_status.json')
    trend = _read(root / 'trend_shadow.json')
    crypto = _read(root / 'crypto_trend_paper.json')
    stock_trend = _read(root / 'stock_trend_paper.json')
    spy_shelf = _read(root / 'spy_shelf.json')

    positions = {}
    for sym, row in (st.get('symbols') or {}).items():
        if isinstance(row, dict) and (_num(row.get('pos_qty'), 8) or 0) != 0:
            positions[sym] = {'market': row.get('market'), 'qty': _num(row.get('pos_qty'), 8),
                              'avg_entry': _num(row.get('avg_entry'), 6), 'price': _num(row.get('price'), 6),
                              'action': row.get('action')}
    # Small error codes the dashboard shows per symbol, kept in the log too.
    symbol_errors = {}
    actions = {}
    for sym, row in (st.get('symbols') or {}).items():
        if not isinstance(row, dict):
            continue
        if row.get('error'):
            symbol_errors[sym] = str(row.get('error'))[:120]
        act = str(row.get('action') or 'NONE')
        actions[act] = actions.get(act, 0) + 1
    orders = []
    for o in st.get('orders') or []:
        if isinstance(o, dict) and str(o.get('status') or '').lower() in OPEN_ORDER:
            cid = str(o.get('client_order_id') or '')
            orders.append({'symbol': o.get('symbol'), 'side': o.get('side'), 'type': o.get('type'),
                           'qty': o.get('qty') or o.get('notional'), 'status': o.get('status'),
                           'tag': cid[:11] if cid.startswith('tbp-') else None})
    budget = st.get('storage_budget') or {}
    crypto_hist = crypto.get('history') or []
    trend_hist = trend.get('history') or []
    snap = {
        'version': st.get('version'),
        'engine_state': st.get('engine_state'),
        'status_age_sec': _age(st.get('last_update'), now),
        'paper': st.get('paper'),
        'auth_ok': st.get('auth_ok'),
        'controls': {k: control.get(k) for k in ('armed', 'paused', 'kill', 'test_mode', 'market_mode',
                                                   'strategy_mode', 'crypto_strategy_mode', 'activity_profile')},
        'stock_session': st.get('stock_session'),
        'day_pnl_usd': _num(st.get('day_pnl_usd')),
        'profit_summary': st.get('profit_summary'),
        'positions': dict(list(positions.items())[:30]),
        'open_orders': orders[:20],
        'execution_guard': st.get('execution_guard'),
        'order_audit': st.get('order_audit'),
        'saxo_sim': {k: saxo.get(k) for k in ('environment', 'enabled', 'configured', 'account_connected',
                                               'oauth_refresh_ready', 'positions', 'oslo_session',
                                               'render_gate', 'last_successful_poll')} if saxo else None,
        'crypto_trend_paper': {'killed': crypto.get('killed'), 'owned': crypto.get('owned'),
                               'budget_usd': crypto.get('budget_usd'),
                               'net_cash_out': _num(crypto.get('net_cash_out')),
                               'target_held': crypto.get('target_held'),
                               'decided_utc_day': crypto.get('decided_utc_day'),
                               'last_event': crypto_hist[-1] if crypto_hist else None} if crypto else None,
        'stock_trend_paper': {'killed': stock_trend.get('killed'), 'owned': stock_trend.get('owned'),
                              'budget_usd': stock_trend.get('budget_usd'),
                              'net_cash_out': _num(stock_trend.get('net_cash_out')),
                              'regime': stock_trend.get('regime'),
                              'decided_week': stock_trend.get('decided_week'),
                              'last_event': (stock_trend.get('history') or [None])[-1]} if stock_trend else None,
        'spy_shelf': {'killed': spy_shelf.get('killed'), 'owned': spy_shelf.get('owned'),
                      'budget_usd': spy_shelf.get('budget_usd'),
                      'net_cash_out': _num(spy_shelf.get('net_cash_out')),
                      'realized_usd': _num(spy_shelf.get('realized_usd')),
                      'signal': spy_shelf.get('signal'),
                      'last_event': (spy_shelf.get('history') or [None])[-1]} if spy_shelf else None,
        'trend_shadow': {'last': trend_hist[-1], 'days': len(trend_hist)} if trend_hist else None,
        'storage_backup': st.get('storage_backup'),
        'storage': {k: budget.get(k) for k in ('used_mb', 'remaining_mb', 'new_entries_blocked')},
        'learning_health': st.get('learning_health'),
        'symbol_errors': dict(list(symbol_errors.items())[:40]),
        'symbol_actions': actions,
        'entry_diagnostics': {k: (st.get('entry_diagnostics') or {}).get(k) for k in (
            'universe_state', 'qualified_stock_symbols', 'global_risk')},
        'render_usage': {k: (st.get('render_usage') or {}).get(k) for k in ('policy', 'new_entries_blocked')},
        'risk_supervision': st.get('risk_supervision'),
        'audit_health': st.get('audit_health'),
        'notes': st.get('notes'),
    }
    if memory:
        snap['memory'] = {k: memory.get(k) for k in ('cgroup_working_set_bytes', 'cgroup_limit_bytes',
                                                      'oom_kills', 'memory_limit_events')}
    return _redact(snap)


def line(state_dir, now=None, memory=None):
    return 'STATUS_SNAPSHOT ' + json.dumps(build(state_dir, now, memory), sort_keys=True,
                                           separators=(',', ':'), default=str)


def fee_line(state_dir, now=None):
    return 'FILL_FEE_SUMMARY ' + json.dumps(fill_fee_summary(state_dir, now), sort_keys=True,
                                            separators=(',', ':'), default=str)


WEEKLY_STATE = 'trend_weekly_report.json'


def _engine_result(state):
    """Profit/loss of a trend engine's own positions, from its state file."""
    if not state:
        return None
    hist = state.get('history') or []
    pnl = None
    for row in reversed(hist):
        if isinstance(row, dict) and row.get('pnl') is not None:
            pnl = _num(row.get('pnl'))
            break
    budget = _num(state.get('budget_usd'))
    return {'owned': state.get('owned') or [], 'budget_usd': budget, 'last_pnl_usd': pnl,
            'pnl_pct_of_budget': round(100 * pnl / budget, 2) if pnl is not None and budget else None,
            'killed': bool(state.get('killed'))}


def trend_weekly(state_dir):
    """Read-only weekly summary: trend engines and trend shadow against SPY."""
    root = Path(state_dir)
    shadow = _read(root / 'trend_shadow.json')
    hist = shadow.get('history') or []
    out = {'stock_trend_paper': _engine_result(_read(root / 'stock_trend_paper.json')),
           'crypto_trend_paper': _engine_result(_read(root / 'crypto_trend_paper.json')),
           'spy_shelf': _engine_result(_read(root / 'spy_shelf.json'))}
    if hist:
        first, last = hist[0], hist[-1]
        pct = lambda v: round((v - 1) * 100, 2) if isinstance(v, (int, float)) else None
        out['shadow'] = {'since': first.get('stock_day') or first.get('crypto_day'),
                         'days': len(hist),
                         'stock_trend_pct': pct(last.get('stock_nav')),
                         'etf_trend_pct': pct(last.get('etf_nav')),
                         'crypto_trend_pct': pct(last.get('crypto_nav')),
                         'spy_hold_pct': pct(last.get('spy_hold_nav')),
                         'stock_regime': last.get('stock_regime')}
    return out


def weekly_line(state_dir, now=None):
    """Once per ISO week, on Monday after 22 UTC (after the trend shadow
    has recorded the session). Returns the log line or None."""
    now = time.time() if now is None else now
    stamp = datetime.fromtimestamp(now, timezone.utc)
    if stamp.weekday() != 0 or stamp.hour < 22:
        return None
    iso = stamp.isocalendar()
    week = f'{iso[0]}-W{iso[1]:02d}'
    path = Path(state_dir) / WEEKLY_STATE
    if _read(path).get('week') == week:
        return None
    report = {'week': week, **trend_weekly(state_dir)}
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps({'week': week}), encoding='utf-8')
    tmp.replace(path)
    return 'TREND_WEEKLY_REPORT ' + json.dumps(report, sort_keys=True, separators=(',', ':'), default=str)
