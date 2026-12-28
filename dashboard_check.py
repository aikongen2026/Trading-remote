"""Read-only check that the numbers the dashboard shows are sane. Local files only
(no Alpaca or Render calls); used by /api/kontroll as `dashboard_avvik`."""
from __future__ import annotations

import json
import time
from pathlib import Path


def _read(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _only_missing_basis(pnl):
    """True when the only unknown result is a sale of a holding bought before the
    fill history starts (e.g. AEP). Alpaca still agrees; only that symbol's gain is unknown."""
    if pnl.get('reconciliation_state') != 'INCOMPLETE' or pnl.get('positions_status') != 'OK':
        return False
    if pnl.get('reason') or pnl.get('history_rows_omitted'):
        return False
    reasons = pnl.get('incomplete_reasons')
    if not isinstance(reasons, dict) or not reasons:
        return False
    if len(reasons) != pnl.get('incomplete_rows') or pnl.get('report_incomplete_rows') != pnl.get('incomplete_rows'):
        return False
    return all(str(v) == 'MISSING_OPENING_COST_BASIS' for v in reasons.values())


def dashboard_merknader(state_dir):
    """Informational notes (not deviations)."""
    status = _read(Path(state_dir) / 'status.json')
    pnl = status.get('symbol_pnl') if isinstance(status.get('symbol_pnl'), dict) else {}
    if _only_missing_basis(pnl):
        names = ', '.join(sorted(pnl['incomplete_reasons']))
        return [f'Kjøpskost mangler for {names} (kjøpt før historikken starter). Resultat for dem vises ikke; resten stemmer med kontoen.']
    return []


def dashboard_avvik(state_dir, now=None, account_positions=None):
    now = time.time() if now is None else now
    root = Path(state_dir)
    out = []
    control = _read(root / 'control.json')
    if control.get('kill'):
        out.append('Boten er stoppet (kill=true).')
    if control.get('paused'):
        out.append('Handel er PAUSET (paused=true).')
    if control.get('armed') is False:
        out.append('Boten er ikke armert (armed=false): ingen nye ordre.')
    status = _read(root / 'status.json')
    pnl = status.get('symbol_pnl') if isinstance(status.get('symbol_pnl'), dict) else {}
    if not pnl:
        out.append('Dashbordet mangler regnskapsdata for symboler (symbol_pnl).')
    else:
        if pnl.get('positions_status') != 'OK':
            out.append(f"Åpne posisjoner uavklart: positions_status={pnl.get('positions_status')}.")
        if pnl.get('reconciliation_state') not in (None, 'OK') and not _only_missing_basis(pnl):
            out.append(f"Resultat uavklart: reconciliation_state={pnl.get('reconciliation_state')}.")
        if pnl.get('open_unverified_rows'):
            out.append(f"{pnl.get('open_unverified_rows')} åpne posisjoner uten verdi.")
        count = pnl.get('open_positions_count')
        # Compare with the account (Alpaca), not with status.json rows, which may be trimmed.
        if isinstance(count, int) and isinstance(account_positions, int) and count != account_positions:
            out.append(f'Antall åpne posisjoner avviker: dashbord {count}, konto {account_positions}.')
    shadow = _read(root / 'trend_shadow.json')
    hist = shadow.get('history') or []
    stock_trend = _read(root / 'stock_trend_paper.json')
    # Flat is expected while the old SPY filter keeps the shadow in cash (RISK_OFF).
    if len(hist) >= 10 and stock_trend.get('owned') and shadow.get('stock_regime') not in ('RISK_OFF', 'REGIME_HISTORY_SHORT'):
        navs = {h.get('stock_nav') for h in hist[-10:] if isinstance(h, dict)}
        if len(navs) == 1:
            out.append('Skyggetabellen «Trend aksjer» er helt flat (0.00 %) i 10 dager mens PAPER-motoren eier aksjer.')
    return out


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0
