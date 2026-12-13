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
import time
from datetime import datetime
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


def build(state_dir, now=None, memory=None):
    now = time.time() if now is None else now
    root = Path(state_dir)
    st = _read(root / 'status.json')
    control = _read(root / 'control.json')
    saxo = _read(root / 'saxo_sim_status.json')
    trend = _read(root / 'trend_shadow.json')
    crypto = _read(root / 'crypto_trend_paper.json')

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
