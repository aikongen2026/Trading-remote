"""Bounded, read-only stock/ETF learning universe and historical sampling.

The engine's own current PAPER symbol list is authoritative, not a second
trading universe. No network, order authority, database changes or label
selection. Historical cohorts are research, not independently frozen tests.
"""
from datetime import datetime, time as daytime, timedelta, timezone
from pathlib import Path
import re
import sqlite3
import time
from contextlib import closing
from zoneinfo import ZoneInfo

PLAN = 'full_stock_universe_v5'
JOURNAL_READER = 'eligibility_then_hydrate_v1'
MAX_SYMBOLS = 192
SAMPLE_DAYS = 12
PROBE_LIMIT = 64
MAX_JOURNAL_SECONDS = 45.
RECENT_DAYS = 6
SESSION_WINDOWS = ((9, 30, 11, 30), (12, 30, 14, 30))
SYMBOL = re.compile(r'[A-Z0-9._-]{1,30}')


def universe(root, now, fallback=(), *, status=None):
    """Prefer fresh broker-engine universe; explicit fallback if unavailable."""
    from trading_intelligence_v6 import read_json, epoch
    status = read_json(Path(root)/'status.json', 2*1024*1024) if status is None else status
    updated = epoch(status.get('last_update'))
    raw = (status.get('market_chart_universe') or {}).get('stock_symbols') if isinstance(status.get('market_chart_universe'), dict) else None
    source = 'engine_stock_universe'
    if (status.get('paper') is not True or status.get('auth_ok') is not True
            or updated is None or not -2 <= now-updated <= 90
            or not isinstance(raw, list)):
        control = read_json(Path(root)/'control.json', 256*1024)
        raw = control.get('symbols')
        source = 'configured_stock_universe'
        if not isinstance(raw, list) or not raw:
            raw = list(fallback)
            source = 'legacy_reference_universe'
    symbols = sorted({s.strip().upper() for s in raw
                      if isinstance(s, str) and SYMBOL.fullmatch(s.strip().upper())})
    return tuple(symbols[:MAX_SYMBOLS]), {
        'sampling_plan': PLAN, 'universe_source': source,
        'universe_count': len(symbols), 'universe_truncated': len(symbols)>MAX_SYMBOLS}


def _dates(first, mature):
    zone = ZoneInfo('America/New_York')
    start = datetime.fromtimestamp(first, zone).date()
    end = datetime.fromtimestamp(mature, zone).date()
    days = []
    for i in range(min(91, max(0, (end-start).days+1))):
        day = end-timedelta(days=i)
        if day.weekday()<5:
            days.append(day)
    recent = days[:RECENT_DAYS]
    older = days[RECENT_DAYS:]
    count = min(len(older), SAMPLE_DAYS-len(recent))
    return recent+[older[round(i*(len(older)-1)/max(1,count-1))]
                   for i in range(count)]


def sample_journal(path, now, symbols, fields, *, memory_ok=lambda:True,
                   time_budget=8., held=True):
    """One first candidate per cohort in a fixed-size indexed probe per window.

    The fields string is an internal SQL projection from the calling module,
    never supplied by a user or market data. The existing symbol/time index
    avoids scanning the entire journal. No condition on label availability.
    """
    from trading_intelligence_v6 import readonly, epoch, iso, EMBARGO, num
    meta = {'state':'UNAVAILABLE','sampling_plan':PLAN,
            'symbols_planned':len(symbols),'symbols_read':0,
            'windows_read':0,'windows_planned':0,
            'rows':0,'entry_rows':0,'held_rows':0,'partial':False,
            'probe_limit':PROBE_LIMIT,'probe_capped_windows':0,'probed_rows':0,
            'journal_reader':JOURNAL_READER,'hydrated_rows':0}
    rows=[]; touched=set(); plans={}
    started=time.monotonic()
    budget=max(0.,min(MAX_JOURNAL_SECONDS,float(time_budget)))
    deadline=started+budget
    meta['time_budget_sec']=budget
    checks=0
    def guard():
        nonlocal checks
        checks+=1
        return time.monotonic()<deadline and (checks%16!=1 or memory_ok())
    if not symbols:
        return rows,{**meta,'state':'EMPTY_UNIVERSE'}
    if not guard():
        return rows,{**meta,'state':'DEFERRED','partial':True}
    try:
        with closing(readonly(path,deadline)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_decisions_sym_ts'").fetchone():
                return rows,{**meta,'state':'INDEX_UNAVAILABLE','partial':True}
            mature=now-EMBARGO
            earliest=now-90*86400
            zone=ZoneInfo('America/New_York')
            for symbol in symbols:
                if not guard():
                    meta['partial']=True
                    break
                first=db.execute("""SELECT ts FROM decisions INDEXED BY idx_decisions_sym_ts
                    WHERE symbol=? AND ts>=? AND ts<=? ORDER BY ts LIMIT 1""",
                    (symbol,iso(earliest),iso(mature))).fetchone()
                lo=epoch(first[0]) if first else None
                windows=[]
                if lo is not None:
                    for day in _dates(lo,mature):
                        for h,m,eh,em in SESSION_WINDOWS:
                            a=max(lo,datetime.combine(day,daytime(h,m),zone).timestamp())
                            b=min(mature,datetime.combine(day,daytime(eh,em),zone).timestamp())
                            if a<b:
                                windows.append((a,b))
                plans[symbol]=windows
                if not windows:
                    touched.add(symbol)
            meta['windows_planned']=sum(map(len,plans.values()))
            for j in range(max(map(len,plans.values()),default=0)):
                for symbol,windows in plans.items():
                    if j>=len(windows):
                        continue
                    if not guard():
                        meta['partial']=True
                        break
                    a,b=windows[j]
                    # Bound every indexed probe BEFORE filtering rare held
                    # positions. This avoids scanning the entire dense window
                    # once for every symbol without a position. First eligible
                    # row within a fixed probe, never selected on an outcome.
                    # Only decode the eligibility columns for the fixed probe.
                    # Load full feature/outcome projections for the same picked
                    # identities, not all 64 rejected/duplicate candidates.
                    probe=db.execute("""SELECT id,substr(market,1,10) AS market,
                        substr(event_type,1,20) AS event_type,quote_age_sec,
                        estimated_cost_bps,position_qty,price,signal
                        FROM decisions INDEXED BY idx_decisions_sym_ts
                        WHERE symbol=? AND ts>=? AND ts<?
                        ORDER BY ts,id LIMIT ?""",(symbol,iso(a),iso(b),PROBE_LIMIT+1)).fetchall()
                    meta['probe_capped_windows']+=int(len(probe)>PROBE_LIMIT)
                    meta['probed_rows']+=min(PROBE_LIMIT,len(probe))
                    picked=set()
                    for row in probe[:PROBE_LIMIT]:
                        age=num(row['quote_age_sec']);cost=num(row['estimated_cost_bps'])
                        qty=num(row['position_qty']);price=num(row['price']);signal=num(row['signal'])
                        if (row['market']!='STOCK' or row['event_type']!='SNAPSHOT'
                                or age is None or not 0<=age<=20 or cost is None or not 0<=cost<=2000
                                or qty is None or price is None or price<=0):
                            continue
                        cohort='held' if held and qty>1e-9 else 'entry' if abs(qty)<1e-9 and signal is not None and signal>0 else None
                        if cohort is None or cohort in picked:
                            continue
                        full=db.execute("SELECT "+fields+" FROM decisions WHERE id=?",
                                        (row['id'],)).fetchone()
                        if full is None:
                            meta['partial']=True
                            break
                        picked.add(cohort);rows.append(full);meta[cohort+'_rows']+=1
                        meta['hydrated_rows']+=1
                        if len(picked)==(2 if held else 1):
                            break
                    del probe
                    touched.add(symbol)
                    meta['windows_read']+=1
                if meta['partial']:
                    break
            meta['partial'] |= len(plans)!=len(symbols) or meta['windows_read']!=meta['windows_planned']
            meta['state']='PARTIAL' if meta['partial'] else 'SAMPLED'
    except (sqlite3.Error,OSError,ValueError,OverflowError) as exc:
        meta.update(state='PARTIAL' if rows else 'UNAVAILABLE',
                    partial=True,error_type=type(exc).__name__)
    meta['symbols_read']=len(touched)
    meta['rows']=len(rows)
    meta['elapsed_sec']=round(max(0.,time.monotonic()-started),3)
    return rows,meta
