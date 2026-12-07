"""Bounded, read-only PAPER research on recorded decisions; no order access.

A forward mark minus the frozen estimated friction is a scenario, NOT an
executed trade or proof of target-before-stop. Sample selection is independent
of whether a label is present. Report gaps instead of manufacturing returns.
"""
from __future__ import annotations

import math
import re
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_ROWS = 24000
READ_BATCH = 512
HORIZONS = (15, 60)
MAX_MARK_DELAY_SEC = 120
MAX_QUOTE_AGE_SEC = 20
MARKETS = ('STOCK', 'CRYPTO')
MAX_COST_BPS = 2000
MODEL_VERSION = 'decision-evidence-v1'


def _number(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _stamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _cohort(event, action):
    action = str(action or '').upper()
    if event == 'ENTRY' and action.startswith('BUY'):
        return 'entry_submitted'
    if event != 'SNAPSHOT':
        return None
    if action.startswith(('WAIT_EDGE', 'WAIT_TIER2_EDGE')):
        return 'edge_blocked'
    if action.startswith(('WAIT_', 'QUOTE_', 'RISK_', 'STORAGE_', 'RENDER_', 'CORPORATE_', 'COOLDOWN', 'LOSS_', 'GROUP_LOSS_', 'OPEN_ORDER')):
        return 'other_blocked'
    if action.startswith(('SELL', 'EXIT')):
        return None
    return 'other_candidate'


# Fixed research groups; never export arbitrary historic reason strings.
_RESEARCH_REASONS = frozenset(('UNIVERSE','CONFIRMATION','SCORE','EDGE'))


def _rejection_reason(action):
    a=str(action or '').strip().upper().split(':',1)[0]
    if a in ('QUOTE_STALE','WAIT_FRESH_BARS','WAIT_BROKER_DATA') or a.startswith(('QUOTE_','WAIT_DATA_')):
        return 'DATA'
    if (a.startswith(('BLOCK','RISK_','STORAGE_','RENDER_','CORPORATE_','COOLDOWN',
                      'LOSS_','GROUP_LOSS_','OPEN_ORDER'))
            or a in ('SPREAD_TOO_WIDE','MAX_POSITIONS','GROUP_LIMIT','WAIT_EVENT_BLACKOUT','WAIT_CLOSE')
            or (a.startswith(('WAIT_EDGE','WAIT_TIER2_EDGE')) and 'SIZE' in a)):
        return 'PROTECTION'
    if a=='WAIT_UNIVERSE':
        return 'UNIVERSE'
    if a in ('WAIT_ENTRY_CONFIRMATION','WAIT_NEW_SIGNAL'):
        return 'CONFIRMATION'
    if a in ('WAIT_INTEL','WAIT_SCORE','WAIT_SECTOR'):
        return 'SCORE'
    if a.startswith(('WAIT_EDGE','WAIT_TIER2_EDGE')):
        return 'EDGE'
    if a.startswith('WAIT_'):
        return 'OTHER_WAIT'
    return None


def model_ev_ceiling(market, tp, sl, cost):
    """Current model's algebraic ceiling at directional P(up)=.78.

    This is a counterfactual using recorded geometry and CURRENT formula,
    not proof that an older version used this model or the market offers EV.
    """
    tp, sl, cost = _number(tp), _number(sl), _number(cost)
    if market not in MARKETS or tp is None or sl is None or cost is None:
        return None
    if not 0 < tp <= 1 or not 0 < sl < 1 or not 0 <= cost <= MAX_COST_BPS:
        return None
    p = min(.82, max(.18, sl/(tp+sl) + (.90 if market == 'STOCK' else .75)*(.78-.50)))
    return (p*tp-(1-p)*sl)*10000-cost


def _ordered_candidates(rows,start,end,coverage,reason_groups=None):
    # Ascending event time; id resolves ties without using outcomes.
    ordered = []
    for row in rows:
        market = row['market']
        if market not in MARKETS:
            continue
        cov = coverage[market]
        cov['raw'] += 1
        t = _stamp(row['ts'])
        if t is None or not start <= t <= end:
            cov['outside_or_invalid_time'] += 1
            continue
        if (_number(row['signal']) or 0) <= 0:
            continue
        event = str(row['event_type'] or '').upper()
        cohort = _cohort(event, row['action'])
        if cohort is None:
            continue
        cov['positive_candidates'] += 1
        reason=_rejection_reason(row['action']) if event=='SNAPSHOT' else None
        reason_bucket=(reason_groups[f'{market}:{reason}']
                       if reason_groups is not None and reason is not None else None)
        if reason_bucket is not None:
            reason_bucket['observed']+=1
        age, price, qty = (_number(row[k]) for k in ('quote_age_sec','price','position_qty'))
        symbol = str(row['symbol'] or '').strip().upper().replace('/','')
        if (age is None or not 0<=age<=MAX_QUOTE_AGE_SEC or price is None or price<=0 or
                not re.fullmatch(r'[A-Z0-9._-]{1,30}',symbol)):
            cov['stale_or_invalid'] += 1
            if reason_bucket is not None:
                reason_bucket['invalid_inputs']+=1
            continue
        # Existing inventory snapshots are not fresh long entry opportunities.
        if event == 'SNAPSHOT' and (qty is None or abs(qty)>1e-9):
            cov['position_not_flat_or_unknown'] += 1
            if reason_bucket is not None:
                reason_bucket['invalid_inputs']+=1
            continue
        cost = _number(row['estimated_cost_bps'])
        if cost is None or not 0<=cost<=MAX_COST_BPS:
            cov['missing_or_invalid_cost'] += 1
            if reason_bucket is not None:
                reason_bucket['invalid_inputs']+=1
            continue
        try:
            identity=int(row['id'])
        except (TypeError,ValueError,OverflowError):
            cov['invalid_identity']+=1
            if reason_bucket is not None:
                reason_bucket['invalid_inputs']+=1
            continue
        cov['fresh_candidates'] += 1
        ordered.append((t,identity,market,symbol,event,cohort,cost,row))
    ordered.sort(key=lambda item:(item[0],item[1]))
    return ordered


def review_rows(rows, *, asof, history=None, stock_root=None, stock_history_rows=(),
                stock_history_meta=None, stock_selection=None, memory_ok=lambda:True):
    """Chronological observed cohorts; fixed 35d window and 7d recent slice.

    Do not rank models on recent results. The recent slice is descriptive
    until a candidate is frozen prospectively. The 2-minute label tolerance
    is included in both the embargo and nonoverlap interval.
    """
    if asof.tzinfo is None:
        raise ValueError('aware_asof_required')
    end = asof.timestamp()
    start = (asof-timedelta(days=35)).timestamp()
    split = (asof-timedelta(days=7)).timestamp()
    out = {'version': MODEL_VERSION, 'mode': 'SHADOW_ONLY',
           'auto_promotion': False, 'production_model_changed': False,
           'asof': asof.isoformat(), 'window_days':35, 'recent_days':7,
           'quote_age_limit_sec':MAX_QUOTE_AGE_SEC, 'sample_limit':MAX_ROWS,
           'recorded_rows': len(rows), 'sample_capped':len(rows)>=MAX_ROWS,
           'source': 'learning_v3.sqlite recorded forward marks',
           'limitations': [
               'Reference-price marks less frozen estimated round-trip friction; not broker P/L or executable fills.',
               'Older observations may have missing feed, strategy or version provenance.',
               'Recent slice is descriptive, not an independently frozen prospective holdout.',
               'Separate by market and submitted/blocked cohorts; these are not causal filter comparisons.',
               'Repeated symbols and market-wide shocks remain correlated; no IID confidence claim.',
               'No missing outcomes are treated as zero. No policy is promoted.'],
           'markets':{}, 'groups':{}, 'barrier_ceiling':{}}
    coverage = {m:Counter() for m in MARKETS}
    ceilings = {m:Counter() for m in MARKETS}
    groups = defaultdict(lambda:{'selected':0, 'values':[], 'days':set(),
                                 'symbols':set(), 'versions':set(), 'unknown_version':0})
    reason_groups=defaultdict(lambda:{'observed':0,'invalid_inputs':0,'selected':0,'values':[]})
    ordered=_ordered_candidates(rows,start,end,coverage,reason_groups)
    if ordered:
        out['first_eligible_utc'] = datetime.fromtimestamp(ordered[0][0],timezone.utc).isoformat()
        out['last_eligible_utc'] = datetime.fromtimestamp(ordered[-1][0],timezone.utc).isoformat()
    last = {}
    for t,_id,market,symbol,event,cohort,cost,row in ordered:
        version = str(row['bot_version'] or '')
        # Do not echo arbitrary historic text from evidence.
        version = version if re.fullmatch(r'[vV]?\d+(?:\.\d+){1,4}(?:\+[0-9a-fA-F]{4,40})?',version) else ''
        for h in HORIZONS:
            duration = h*60+MAX_MARK_DELAY_SEC
            if t+duration>end:
                coverage[market][f'not_mature_{h}m']+=1
                continue
            if t<split<t+duration:
                coverage[market][f'embargo_{h}m']+=1
                continue
            period = 'recent' if t>=split else 'development'
            # Separate submitted events from snapshots; never count overlapping
            # snapshots for one symbol as independent, even if their gate changes.
            key=(market,symbol,event,h)
            if t-last.get(key,-math.inf)<duration:
                coverage[market][f'overlap_{h}m']+=1
                continue
            last[key]=t
            bucket=groups[f'{market}:{period}:{h}m:{cohort}']
            bucket['selected']+=1
            reason=_rejection_reason(row['action']) if h==60 and event=='SNAPSHOT' else None
            reason_bucket=reason_groups[f'{market}:{reason}'] if reason is not None else None
            if reason_bucket is not None:
                reason_bucket['selected']+=1
            bucket['days'].add(datetime.fromtimestamp(t,timezone.utc).date())
            bucket['symbols'].add(symbol)
            if version:
                bucket['versions'].add(version)
            else:
                bucket['unknown_version']+=1
            if h==15 and event=='SNAPSHOT':
                ceiling=model_ev_ceiling(market,row['take_profit_pct'],row['stop_loss_pct'],cost)
                if ceiling is not None:
                    ceilings[market]['geometry_samples']+=1
                    ceilings[market]['nonpositive_even_at_model_max']+=int(ceiling<=0)
            outcome = _number(row[f'outcome_{h}m'])
            # Return is fractional in the SignalJournal, not a percentage.
            if outcome is None or outcome<=-1:
                continue
            net=outcome*10000-cost
            if math.isfinite(net):
                bucket['values'].append(net)
                if reason_bucket is not None and reason in _RESEARCH_REASONS and outcome<=10:
                    reason_bucket['values'].append(net)
    out['rejected_reasons']={
        'schema':'v7_rejected_reason_v1','state':'DESCRIPTIVE_ONLY',
        'horizon_minutes':60,'nonoverlap_seconds':3720,
        'order_authority':False,'auto_promotion':False,
        'note':'Recorded cost-adjusted marks, not fills or causal filter effects. '
               'Data, protection and unknown reasons are never evaluated as alternative profits.',
        'groups':{}}
    for key,b in sorted(reason_groups.items()):
        research=key.split(':',1)[1] in _RESEARCH_REASONS
        values=b['values'];n=len(values);selected=b['selected']
        mean=statistics.mean(values) if n else None
        out['rejected_reasons']['groups'][key]={
            'observed':b['observed'],'invalid_inputs':b['invalid_inputs'],
            'selected':selected,'labeled':n,'missing':selected-n if research else 0,
            'not_evaluated':0 if research else selected,
            'mean_net_mark_bps':round(mean,3) if mean is not None else None,
            'median_net_mark_bps':round(statistics.median(values),3) if n else None,
            'positive':sum(v>0 for v in values),
            'mean_extra_25bp':round(mean-25,3) if mean is not None else None}
    for key,b in sorted(groups.items()):
        values=b['values']; n=len(values); selected=b['selected']
        out['groups'][key]={
            'selected':selected,'labeled':n,'missing_labels':selected-n,
            'coverage_pct':round(100*n/selected,1),
            'distinct_days':len(b['days']),'distinct_symbols':len(b['symbols']),
            'known_version_count':len(b['versions']),'unknown_version_rows':b['unknown_version'],
            'mean_net_mark_bps':round(statistics.mean(values),3) if n else None,
            'median_net_mark_bps':round(statistics.median(values),3) if n else None,
            'positive_net_mark_pct':round(100*sum(v>0 for v in values)/n,1) if n else None,
            'mean_with_extra_10bp':round(statistics.mean(values)-10,3) if n else None,
            'mean_with_extra_25bp':round(statistics.mean(values)-25,3) if n else None,
            'worst_net_mark_bps':round(min(values),3) if n else None,
            'state':'DESCRIPTIVE_ONLY' if n>=30 and len(b['days'])>=3 else 'INSUFFICIENT_EVIDENCE'}
        parts=key.split(':')
        coverage[parts[0]][f'selected_{parts[2]}']+=selected
        coverage[parts[0]][f'labeled_{parts[2]}']+=n
    for market in MARKETS:
        out['markets'][market]=dict(coverage[market])
        c=ceilings[market]
        out['barrier_ceiling'][market]={
            'geometry_samples':c['geometry_samples'],
            'nonpositive_even_at_model_max':c['nonpositive_even_at_model_max'],
            'max_directional_probability':.78,
            'note':'Current formula applied to recorded geometry, not a calibrated market probability.'}
    out['state']='EVALUATED' if groups else 'WAIT_VALID_OBSERVATIONS'
    if history is not None:
        from decision_plan_evidence import review_paths
        out['recorded_plan_paths']=review_paths(ordered,history,end,memory_ok=memory_ok)
    if stock_root is not None:
        from decision_plan_evidence import review_stock_paths
        stock_ordered=ordered
        if stock_history_meta is not None:
            extra=_ordered_candidates(stock_history_rows,start,end,{m:Counter() for m in MARKETS})
            by_id={r[1]:r for r in ordered if r[2]=='STOCK'}
            by_id.update({r[1]:r for r in extra if r[2]=='STOCK'})
            stock_ordered=sorted(by_id.values(),key=lambda r:(r[0],r[1]))
        out['recorded_stock_plan_paths']=review_stock_paths(stock_ordered,stock_root,end,memory_ok=memory_ok,stock_selection=stock_selection)
        if stock_history_meta is not None:
            out['recorded_stock_plan_paths']['historical_stock_sample']=stock_history_meta
    return out


def decision_evidence_review(root, *, asof=None, memory_ok=lambda:True, time_budget=6., history=None):
    """Retain completed batches of the bounded newest-ID sample on timeout.

    Partial samples are explicitly marked and remain descriptive only.
    Unknown schema, corruption and memory pressure do not become evidence.
    """
    path=Path(root)/'learning_v3.sqlite'
    asof=asof or datetime.now(timezone.utc)
    base={'version':MODEL_VERSION,'mode':'SHADOW_ONLY','auto_promotion':False,
          'production_model_changed':False}
    def unavailable(error,state='JOURNAL_UNAVAILABLE'):
        return {**base,'state':state,'error':error,'sample_read_complete':False}
    if not path.is_file():
        return unavailable('JOURNAL_MISSING')
    rows=[]
    stock_selection=None
    if history is not None:
        from stock_learning_universe import universe
        from trading_intelligence_v6 import STOCKS
        stock_selection=universe(root,asof.timestamp(),STOCKS)
    read_error=None
    deadline=time.monotonic()+max(0.,min(6.,float(time_budget)))
    try:
        if not memory_ok():
            return unavailable('MEMORY_GUARD','MEMORY_DEFERRED')
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA cache_size=-2048')
            db.execute('PRAGMA mmap_size=0')
            db.row_factory=sqlite3.Row
            db.set_progress_handler(lambda:int(time.monotonic()>=deadline),1000)
            cursor=db.execute("""SELECT id,substr(ts,1,80) AS ts,substr(symbol,1,40) AS symbol,
                substr(market,1,10) AS market,signal,price,position_qty,
                substr(event_type,1,20) AS event_type,substr(action,1,100) AS action,
                substr(bot_version,1,80) AS bot_version,quote_age_sec,estimated_cost_bps,
                take_profit_pct,stop_loss_pct,outcome_15m,outcome_60m
                FROM decisions ORDER BY id DESC LIMIT ?""",(MAX_ROWS,))
            while len(rows)<MAX_ROWS:
                if not memory_ok():
                    return unavailable('MEMORY_GUARD','MEMORY_DEFERRED')
                if time.monotonic()>=deadline:
                    read_error='TIME_BUDGET'
                    break
                batch=cursor.fetchmany(min(READ_BATCH,MAX_ROWS-len(rows)))
                if not batch:
                    break
                rows.extend(batch)
                if len(batch)<READ_BATCH:
                    break
    except sqlite3.Error as exc:
        code=getattr(exc,'sqlite_errorcode',None)
        primary=code & 255 if isinstance(code,int) else None
        if primary==sqlite3.SQLITE_INTERRUPT:
            read_error='TIME_BUDGET' if time.monotonic()>=deadline else 'SQLITE_INTERRUPT'
        elif primary in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
            read_error='SQLITE_BUSY'
        else:
            return unavailable('SQLITE_'+str(primary) if primary is not None else type(exc).__name__)
    except (ValueError,TypeError,OSError,OverflowError) as exc:
        return unavailable(type(exc).__name__)
    if read_error and not rows:
        return unavailable(read_error)
    try:
        if not memory_ok():
            return unavailable('MEMORY_GUARD','MEMORY_DEFERRED')
        stock_rows=[];stock_meta=None
        if history is not None:
            from stock_learning_universe import sample_journal
            symbols,universe_meta=stock_selection
            if symbols:
                fields="""id,substr(ts,1,80) AS ts,substr(symbol,1,40) AS symbol,
                    substr(market,1,10) AS market,signal,price,position_qty,
                    substr(event_type,1,20) AS event_type,substr(action,1,100) AS action,
                    substr(bot_version,1,80) AS bot_version,quote_age_sec,estimated_cost_bps,
                    take_profit_pct,stop_loss_pct,outcome_15m,outcome_60m"""
                stock_rows,stock_meta=sample_journal(path,asof.timestamp(),symbols,fields,
                    memory_ok=memory_ok,time_budget=6.,held=False)
                stock_meta.update(universe_meta)
        result=review_rows(rows,asof=asof,history=history,
                           stock_root=root if history is not None else None,
                           stock_history_rows=stock_rows,stock_history_meta=stock_meta,
                           stock_selection=stock_selection,memory_ok=memory_ok)
    except (ValueError,TypeError,OSError,OverflowError) as exc:
        return unavailable('REVIEW_'+type(exc).__name__)
    result.update(sample_read_complete=read_error is None,
                  sample_scope='NEWEST_ID_PREFIX_WITHIN_35_DAY_FILTER')
    for key in ('recorded_plan_paths','recorded_stock_plan_paths'):
        if key in result:
            result[key]['journal_sample_complete']=read_error is None and len(rows)<MAX_ROWS
            if key=='recorded_stock_plan_paths' and stock_meta is not None:
                result[key]['journal_sample_complete'] &= not stock_meta.get('partial') and not stock_meta.get('universe_truncated')
    if read_error:
        result.update(state='PARTIAL_EVIDENCE',error=read_error,sample_capped=False)
        result['limitations'].append('The bounded read stopped early; coverage is a partial newest-ID prefix, not the full requested sample.')
    return result
