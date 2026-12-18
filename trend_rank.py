"""Rank new trend entries by relative strength instead of by name.

Used by the stock/ETF and crypto trend engines to decide which candidates
get capital first when room is limited. Pure functions, no I/O, no orders.

Score: mean return over 63, 126 and 252 trading days (crypto: 30, 60 and
120 days). Windows the history cannot cover are skipped; at least two must
remain. Subtracting SPY from every name changes no ordering, so the score
is the plain blend. A volatility-adjusted score tested worse in the
18 Dec 2026 backtest and was left out. A name with too little history
scores None and is ranked last, then by name so the order is deterministic.
"""
from __future__ import annotations

STOCK_WINDOWS = (63, 126, 252)
CRYPTO_WINDOWS = (30, 60, 120)
def _ret(closes, n):
    if len(closes) <= n or closes[-n - 1] <= 0:
        return None
    return closes[-1] / closes[-n - 1] - 1.0


def score(closes, windows=STOCK_WINDOWS):
    """Mean trailing return over the windows, or None when history is short."""
    parts = [r for r in (_ret(closes, n) for n in windows) if r is not None]
    return sum(parts) / len(parts) if len(parts) >= 2 else None


def rank(symbols, closes, windows=STOCK_WINDOWS):
    """Best first. Ties and unscored names fall back to the symbol, so the
    result never depends on input order."""
    scored = {s: score(closes.get(s) or [], windows) for s in symbols}
    return sorted(symbols, key=lambda s: (scored[s] is None, -(scored[s] or 0.0), s))
