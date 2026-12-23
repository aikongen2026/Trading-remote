"""Shared risk rules for the two trend engines (stocks/ETFs and crypto).

Owner plan 13 Dec 2026: the bot's core strategy is trend following with
longer holds. Both trend engines use the same rule set:

* a fixed budget, set once from PAPER equity (``total``),
* a cap per symbol (``per_symbol``),
* a hard stop that closes everything and stops the engine for good after a
  loss of ``kill_loss`` of its budget,
* no new buys while the owner's controls say kill, paused or not armed.

The old intraday engines are data-collection only: they keep evaluating and
logging every signal, they still manage exits on positions they already
hold, but they no longer submit new entries. PAPER only, never LIVE.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

LIMITS = {
    # Owner-approved 13 Dec 2026 (crypto trend on PAPER).
    'crypto': {'total': 0.20, 'per_symbol': 0.07, 'kill_loss': 0.15},
    # Same total and stop as crypto; smaller cap per name because the
    # stock/ETF list is long and well diversified.
    'stocks': {'total': 0.20, 'per_symbol': 0.02, 'kill_loss': 0.15},
}
MIN_NOTIONAL = 10.0


def reserved_value(mine, refreshed):
    """Conservative across both snapshots; a partial fill cannot create room early."""
    total = 0.0
    for symbol, original in mine.items():
        try:
            values = [float(p['market_value']) for p in (original, refreshed.get(symbol, original))]
        except (TypeError, ValueError, KeyError, OverflowError):
            return math.inf
        if not all(math.isfinite(v) and v > 0 for v in values):
            return math.inf
        total += max(values)
    return total

# Backtest 2017-2026 (docs/TREND_VOLATILITET_AKSJER_2026-12-18.md): only makes new stock/ETF
# entries smaller, never larger than the approved caps above.
STOCK_VOL_REF = 0.20      # annualised SPY 20-day volatility above this shrinks new entries

# The old intraday stock and crypto engines only collect data.
LEGACY_ENTRIES_ENABLED = False
LEGACY_DATA_ONLY_ACTION = 'DATA_ONLY_TREND_CORE'


def _f(value, default=0.0):
    try:
        out = float(value)
        return out if math.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def legacy_entries_enabled():
    return LEGACY_ENTRIES_ENABLED is True


def control_allows_entries(root):
    """New trend buys only while the persisted controls are armed and not
    killed or paused. Exits and the hard stop are never blocked by this.
    An unreadable control file blocks new buys."""
    try:
        control = json.loads((Path(root) / 'control.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(control, dict):
        return False
    return control.get('armed') is True and not control.get('kill') and not control.get('paused')


def blocked_detail(blocked, why, closes):
    """Logging only: symbol, reason and last close for each refused entry (for later opportunity-cost
    analysis). Never feeds back into any order decision."""
    out = []
    try:
        for s in sorted(set(blocked)):
            series = (closes or {}).get(s) or []
            out.append({'symbol': s, 'why': (why or {}).get(s, 'UKJENT'),
                        'close': round(_f(series[-1]), 6) if series else None})
    except Exception:  # noqa: BLE001 - a log line must never break a trading tick
        return []
    return out


def kill_hit(pnl, budget, kind):
    budget = _f(budget)
    return budget > 0 and _f(pnl) < -LIMITS[kind]['kill_loss'] * budget


def budget_for(equity, kind):
    return round(LIMITS[kind]['total'] * _f(equity), 2)


def slot_notional(equity, held_count, kind):
    """Equal weight among the names in trend, never above the per-name cap."""
    lim = LIMITS[kind]
    equity = _f(equity)
    return min(lim['per_symbol'] * equity, lim['total'] * equity / max(1, int(held_count)))


def room(equity, held_value, kind):
    return LIMITS[kind]['total'] * _f(equity) - _f(held_value)


def vol_scale(closes, ref=STOCK_VOL_REF, window=20, periods=252):
    """Size factor in (0, 1]: ref / realised volatility when that is above ref, else 1.
    Never above 1 and never above the approved caps. Missing or odd data gives 1."""
    c = [_f(x) for x in (closes or [])[-(window + 1):]]
    if len(c) < window + 1 or min(c) <= 0:
        return 1.0
    rets = [c[i] / c[i - 1] - 1.0 for i in range(1, len(c))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    vol = math.sqrt(var) * math.sqrt(periods)
    if not math.isfinite(vol) or vol <= ref or ref <= 0:
        return 1.0
    return max(0.0, min(1.0, ref / vol))
