"""Read-only match of original exit requests to confirmed sell executions."""
from collections import defaultdict, deque
from contextlib import closing
from datetime import timedelta
from pathlib import Path
import math
import sqlite3
import time
from symbol_pnl import canonical_symbol,_date

REASONS={'MAX_HOLD','STOP_LOSS','TAKE_PROFIT','TRAILING_STOP','CLOSE_FLATTEN',
         'INTELLIGENCE_EXIT','SIGNAL_FLIP','AI_EXIT','PENDING_EXIT'}


BROKER_TYPES={'market','limit','stop','stop_limit','trailing_stop'}
MAX_BROKER_ORDER_ROWS=50000


def _broker_order_evidence(orders,recent,sales):
    """Bounded exact-ID metadata from the existing broker history refresh.

    Order type is execution evidence, not the strategy reason or ownership.
    Unknown/conflicting metadata must not be used as a training label.
    """
    wanted={oid for _,(_,_,oid) in recent}
    matches={}
    limited=False
    if isinstance(orders,list) and wanted:
        if len(orders)>=MAX_BROKER_ORDER_ROWS:
            limited=True
        else:
            pending=deque(orders)
            scanned=0
            while pending:
                row=pending.popleft()
                scanned+=1
                if scanned>=MAX_BROKER_ORDER_ROWS:
                    limited=True
                    break
                if not isinstance(row,dict):
                    continue
                oid=str(row.get('id') or '')
                if oid in wanted:
                    kind=str(row.get('type') or '').strip().lower()
                    alt=str(row.get('order_type') or '').strip().lower()
                    symbol=canonical_symbol(row.get('symbol'))
                    side=str(row.get('side') or '').strip().lower()
                    kind=(kind or alt) if not (kind and alt and kind!=alt) else ''
                    evidence=(symbol,kind) if symbol and side=='sell' and kind in BROKER_TYPES else None
                    if oid in matches and matches[oid]!=evidence:
                        matches[oid]=None
                    else:
                        matches[oid]=evidence
                legs=row.get('legs')
                if isinstance(legs,list):
                    if scanned+len(pending)+len(legs)>=MAX_BROKER_ORDER_ROWS:
                        limited=True
                        break
                    pending.extend(legs)
    if limited:
        matches.clear()
    by_symbol={}
    matched=0
    for identity,(_,symbol,oid) in recent:
        evidence=matches.get(oid)
        kind=evidence[1].upper() if evidence and evidence[0]==symbol else 'UNKNOWN'
        matched+=int(kind!='UNKNOWN')
        counts=by_symbol.setdefault(symbol,{})
        group=counts.setdefault(kind,{'fills':0,'gross_known':0,'gross_usd':None,
                                      'wins':0,'losses':0,'flat':0})
        group['fills']+=1
        sale=sales.get(identity)
        gross=sale.get('gross_usd') if isinstance(sale,dict) else None
        if isinstance(gross,(int,float)) and not isinstance(gross,bool) and math.isfinite(gross):
            group['gross_known']+=1
            group['gross_usd']=round((group['gross_usd'] or 0)+gross,6)
            group['wins' if gross>0 else 'losses' if gross<0 else 'flat']+=1
    state=('LIMIT_EXCEEDED' if limited else 'MATCHED_SAMPLE' if recent and matched==len(recent)
           else 'PARTIAL' if matched else 'UNAVAILABLE')
    return {'broker_order_type_state':state,'broker_order_type_matched_fills':matched,
            'by_broker_order_type':by_symbol}


def audit_recent_exits(root,activities,sales,cutoff,*,orders=None):
    path=Path(root)/'learning_v3.sqlite'
    lo=cutoff-timedelta(days=7)
    eligible={}
    for row in activities:
        if not isinstance(row,dict) or str(row.get('activity_type')).upper()!='FILL' or str(row.get('side')).lower()!='sell':
            continue
        at=_date(row.get('transaction_time'))
        identity=str(row.get('id') or '')
        symbol=canonical_symbol(row.get('symbol'))
        oid=str(row.get('order_id') or '')
        if at and lo<=at<=cutoff and identity and symbol and oid:
            if identity in eligible and eligible[identity]!=(at,symbol,oid):
                return {'state':'CONFLICTING_FILL_ID'}
            eligible[identity]=(at,symbol,oid)
    recent=sorted(eligible.items(),key=lambda item:(item[1][0],item[0]),reverse=True)[:500]
    out={'state':'UNAVAILABLE','sampled_sell_fills':len(recent),'total_sell_fills':len(eligible),
         'matched_exit_requests':0,'by_symbol':{},'order_authority':False}
    out.update(_broker_order_evidence(orders,recent,sales))
    if not recent or not path.is_file():
        return out
    grouped=defaultdict(list)
    for identity,(at,symbol,oid) in recent:
        grouped[symbol].append((identity,at,oid))
    deadline=time.monotonic()+2
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.2)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA cache_size=-512')
            db.set_progress_handler(lambda:int(time.monotonic()>deadline),5000)
            for symbol,items in grouped.items():
                aliases=[symbol]
                if symbol.endswith('USD') and len(symbol)>3:
                    aliases.append(symbol[:-3]+'/USD')
                matches=defaultdict(set)
                for alias in aliases:
                    ids=sorted({oid for _,_,oid in items})
                    for ts,oid,reason,held in db.execute("""SELECT ts,order_id,exit_reason,held_sec
                          FROM decisions INDEXED BY idx_decisions_sym_ts
                          WHERE symbol=? AND ts>=? AND ts<=? AND event_type='EXIT_REQUEST'
                            AND order_id IN ("""+','.join('?' for _ in ids)+") ORDER BY ts LIMIT 2001",
                          (alias,(lo-timedelta(days=1)).isoformat(),cutoff.isoformat(),*ids)):
                        t=_date(ts)
                        if t and reason in REASONS:
                            duration=float(held) if isinstance(held,(int,float)) and math.isfinite(held) and held>=0 else None
                            matches[str(oid)].add((t,reason,duration))
                counts={}
                for identity,at,oid in items:
                    # The journal records the exit request after the submit
                    # response, so a fast fill may precede it by a few seconds.
                    known=[(t,r,h) for t,r,h in matches.get(oid,()) if t<=at+timedelta(seconds=5)]
                    reason_set={r for _,r,_ in known}
                    reason=next(iter(reason_set)) if len(reason_set)==1 else 'UNLINKED'
                    summary=counts.setdefault(reason,{'fills':0,'gross_known':0,'gross_usd':None,'hold_seconds_min':None,'hold_seconds_max':None})
                    summary['fills']+=1
                    if reason!='UNLINKED':
                        out['matched_exit_requests']+=1
                        holds=[h for _,_,h in known if h is not None]
                        if holds:
                            summary['hold_seconds_min']=min(holds+[summary['hold_seconds_min']] if summary['hold_seconds_min'] is not None else holds)
                            summary['hold_seconds_max']=max(holds+[summary['hold_seconds_max']] if summary['hold_seconds_max'] is not None else holds)
                    sale=sales.get(identity)
                    if sale and sale.get('gross_usd') is not None:
                        summary['gross_known']+=1
                        summary['gross_usd']=round((summary['gross_usd'] or 0)+sale['gross_usd'],6)
                out['by_symbol'][symbol]=counts
        out['state']='MATCHED_SAMPLE'
    except (sqlite3.Error,OSError,ValueError,TypeError):
        out['state']='PARTIAL' if out['by_symbol'] else 'UNAVAILABLE'
    return out
