"""Recorded decision geometry in the existing PAPER research report.

Retrospective minute-price scenarios, not as-observed quotes, actual
execution, or a new trading model. Fixed variants and chronological
evaluation, with no broker client or order authority.
"""
from collections import Counter,defaultdict
import math
import statistics
import time
from market_learning import features,number,HISTORY_UNIVERSE

VARIANTS=('immediate_45m','immediate_15m','confirm_5m_45m')
KINDS=('TARGET','STOP','TIMEOUT')
MAX_HORIZON=51*60
STRESS=25.
SCHEMA='recorded_plan_paths_v1'


def path_outcome(bars,start,tp,sl,cost):
    """Complete later minute path, entry at next open, adverse barrier first."""
    if (not 1<=len(bars)<=45 or not all(math.isfinite(x) for x in (tp,sl,cost))
            or not 0<tp<=1 or not 0<sl<1 or not 0<=cost<=2000):
        return None
    for i,b in enumerate(bars):
        if not isinstance(b,dict) or b.get('t')!=start+i*60:
            return None
        v=[number(b.get(k)) for k in ('o','h','l','c','v')]
        if any(x is None for x in v):
            return None
        o,h,l,c,volume=v
        if not 0<l<=min(o,c)<=max(o,c)<=h or volume<0:
            return None
    entry=bars[0]['o']
    if bars[0]['v']<=0:
        return None
    stop=entry*(1-sl);target=entry*(1+tp)
    for i,b in enumerate(bars):
        hit_stop=b['l']<=stop
        hit_target=b['h']>=target
        if hit_stop or hit_target:
            if b['v']<=0:
                return None
            price=min(b['o'],stop) if hit_stop else target
            kind='STOP' if hit_stop else 'TARGET'
            break
    else:
        i=len(bars)-1
        if bars[i]['v']<=0:
            return None
        price=bars[i]['c'];kind='TIMEOUT'
    gross=(price/entry-1)*10000
    if not math.isfinite(gross):
        return None
    return {'outcome':kind,'net_bps':round(gross-cost,6),'hold_minutes':i+1}


def _metric(values):
    measured=[x for x in values if x is not None and x['outcome'] in KINDS]
    skipped=sum(x is not None and x['outcome']=='SKIP' for x in values)
    counts=Counter(x['outcome'] for x in measured)
    net=[x['net_bps'] for x in measured]
    missing=len(values)-len(net)-skipped
    mean=statistics.mean(net) if net else None
    return {'opportunities':len(values),'measured':len(net),'missing':missing,'skipped':skipped,
        'outcomes':{k:counts[k] for k in KINDS},
        'mean_net_bps':round(mean,3) if mean is not None else None,
        'median_net_bps':round(statistics.median(net),3) if net else None,
        'stress_mean_net_bps':round(mean-STRESS,3) if mean is not None else None,
        'positive_net':sum(v>0 for v in net),
        'net_per_opportunity_bps':round(sum(net)/len(values),3) if values and not missing else None,
        'stress_per_opportunity_bps':round((sum(net)-STRESS*len(net))/len(values),3) if values and not missing else None}


def _slot_values(rows):
    groups=defaultdict(list)
    for r in rows:
        a=r['outcomes'].get('immediate_45m')
        if a is not None and a['outcome'] in KINDS:
            groups[int(r['t'])//3600].append(a)
    return groups


def _learn(rows):
    slots=_slot_values(rows)
    measured=sum(map(len,slots.values()))
    coverage=100*measured/len(rows) if rows else 0.
    if not slots:
        return {'slots':0,'days':0,'coverage_pct':0.,'probabilities':None,'supported':False}
    days=len({s//24 for s in slots})
    p={k:round(statistics.mean(sum(a['outcome']==k for a in v)/len(v) for v in slots.values()),6)
       for k in KINDS}
    mean=statistics.mean(statistics.mean(a['net_bps'] for a in v) for v in slots.values())
    # A calibrated directional probability does not describe which barrier
    # is reached, nor the payoff of a timeout. Use actual scenario outcomes.
    # Equal weight per time slot; the contribution includes zero from slots
    # where this outcome did not occur. Do not add the transaction cost again.
    contributions={k:statistics.mean(sum(a['net_bps'] for a in v if a['outcome']==k)/len(v)
                                     for v in slots.values()) for k in KINDS}
    fractions={k:statistics.mean(sum(a['outcome']==k for a in v)/len(v)
                                for v in slots.values()) for k in KINDS}
    payoff={'conditional_net_bps':{k:round(contributions[k]/fractions[k],3) if fractions[k] else None for k in KINDS},
            'expected_contribution_bps':{k:round(contributions[k],3) for k in KINDS},
            'expected_net_bps':round(sum(contributions.values()),3),
            'stress_expected_net_bps':round(sum(contributions.values())-STRESS,3),
            'cost_basis':'already_net_recorded_round_trip',
            'order_authority':False}
    return {'slots':len(slots),'days':days,'probabilities':p,'coverage_pct':round(coverage,2),
            'empirical_payoff':payoff,
            'mean_net_bps':round(mean,3),'stress_mean_net_bps':round(mean-STRESS,3),
            'supported':len(slots)>=30 and days>=5 and coverage>=80.}


def empirical_review(data):
    """Train-only empirical frequencies; later outcomes never change training."""
    out={'selection_basis':'chronological_train_only','order_authority':False,
         'auto_promotion':False,'state':'INSUFFICIENT_EVIDENCE','trained_regimes':{},
         'partitions':{},'validation_passed':False}
    if not data:
        return out
    lo=min(r['t'] for r in data);hi=max(r['t'] for r in data)+1
    cut1=lo+(hi-lo)*.6;cut2=lo+(hi-lo)*.8
    partitions={'train':[r for r in data if r['t']+MAX_HORIZON<cut1],
        'validation':[r for r in data if r['t']>=cut1 and r['t']+MAX_HORIZON<cut2],
        'test':[r for r in data if r['t']>=cut2]}
    groups=defaultdict(list)
    for r in partitions['train']:
        groups[r['regime']].append(r)
    model={k:_learn(v) for k,v in sorted(groups.items())}
    if 'UNKNOWN' in model:
        model['UNKNOWN']['supported']=False
    prior=_learn(partitions['train'])
    out.update(split_utc_epoch=[cut1,cut2],trained_regimes=model,
               baseline=prior,embargoed=len(data)-sum(map(len,partitions.values())))
    for name,rows in partitions.items():
        errors=defaultdict(list);baseline_errors=defaultdict(list)
        scored=0
        for r in rows:
            a=r['outcomes'].get('immediate_45m')
            group=model.get(r['regime'],{})
            if (a is None or a['outcome'] not in KINDS or not group.get('supported')
                    or not prior.get('supported')):
                continue
            scored+=1
            slot=int(r['t'])//3600
            errors[slot].append(sum((group['probabilities'][k]-int(a['outcome']==k))**2 for k in KINDS))
            baseline_errors[slot].append(sum((prior['probabilities'][k]-int(a['outcome']==k))**2 for k in KINDS))
        mean=lambda items:round(statistics.mean(statistics.mean(v) for v in items.values()),6) if items else None
        out['partitions'][name]={'opportunities':len(rows),
            'immediate_45m':_metric([r['outcomes'].get('immediate_45m') for r in rows]),
            'calibration_slots':len(errors),'calibration_days':len({s//24 for s in errors}),
            'calibration_coverage_pct':round(100*scored/len(rows),2) if rows else 0.,
            'multiclass_brier':mean(errors),'baseline_brier':mean(baseline_errors)}
    val=out['partitions']['validation']
    out['validation_passed']=bool(val['calibration_slots']>=15 and val['calibration_days']>=3
        and val['calibration_coverage_pct']>=80.
        and val['multiclass_brier'] is not None and val['baseline_brier'] is not None
        and val['multiclass_brier']<val['baseline_brier'])
    out['state']='DESCRIPTIVE_CHRONOLOGICAL' if any(g['supported'] for g in model.values()) else 'INSUFFICIENT_EVIDENCE'
    out['note']='Per-report chronological comparison; moving journal coverage is not a frozen prospective holdout. Calibration is not profitability validation.'
    return out


def review_paths(ordered,history,now,*,memory_ok=lambda:True,time_budget=5.):
    out={'schema':SCHEMA,'state':'WAIT_VALID_OBSERVATIONS','order_authority':False,
         'auto_promotion':False,'mode':'RETROSPECTIVE_PRICE_SCENARIOS',
         'opportunities':0,'variants':{},'by_cohort':{},'by_regime':{},
         'universe':list(HISTORY_UNIVERSE),'cost_basis':'recorded_round_trip_bps',
         'stress_extra_bps':STRESS,'fixed_hold_minutes':[15,45],
         'note':'45m fixed reference, not recorded runtime hold configuration. Next full minute open and frozen TP/SL distances relative to entry. Five-minute delayed entry requires positive completed price confirmation. No trailing/soft exit, fill or depth proof. Rolling bars may include revisions. No automatic promotion.'}
    deadline=time.monotonic()+time_budget
    def guard():
        return time.monotonic()<deadline and memory_ok()
    if not guard():
        return {**out,'state':'RESOURCE_DEFERRED'}
    # The caller already owns bounded clean rolling bars. Do not copy OHLCV.
    indexes={s:{int(b['t']):b for b in history.get(s,[])[-20160:]} for s in HISTORY_UNIVERSE}
    aliases={s.replace('/',''):s for s in HISTORY_UNIVERSE}
    data=[];last={};counts=Counter()
    for t,identity,market,symbol,event,cohort,cost,row in ordered:
        if market!='CRYPTO' or event!='SNAPSHOT':
            continue
        if symbol not in aliases:
            counts['outside_history_universe']+=1;continue
        tp=number(row['take_profit_pct']);sl=number(row['stop_loss_pct'])
        if tp is None or sl is None or not 0<tp<=1 or not 0<sl<1:
            counts['invalid_geometry']+=1;continue
        # Reserve all variants' full possible horizon before reading any
        # outcome. A missing path may not be replaced by a later winner.
        start=int(t//60)*60+60
        if start+50*60>now:
            counts['not_mature']+=1;continue
        if t-last.get(symbol,-math.inf)<MAX_HORIZON:
            counts['overlap']+=1;continue
        last[symbol]=t
        if len(data)%32==0 and not guard():
            return {**out,'state':'RESOURCE_DEFERRED'}
        index=indexes[aliases[symbol]]
        data.append(_recorded_outcome(index,t,cohort,tp,sl,cost,start))
    if not guard():
        return {**out,'state':'RESOURCE_DEFERRED'}
    return _summarize_paths(out,data,counts)


def _recorded_outcome(index,t,cohort,tp,sl,cost,start):
    at=int(t//60)*60
    previous=[index.get(at+i*60) for i in range(-61,0)]
    f=features(previous,at) if all(b is not None for b in previous) else None
    path=[index.get(start+i*60) for i in range(50)]
    immediate=path_outcome(path[:45],start,tp,sl,cost)
    early=path_outcome(path[:15],start,tp,sl,cost)
    confirmation=path[:5]
    delayed=None
    # Confirmation uses only bars completed before the delayed entry.
    # No trade is distinct from unavailable/missing evidence.
    if all(b is not None for b in confirmation):
        if all(b['v']>0 for b in confirmation):
            delayed=(path_outcome(path[5:],start+300,tp,sl,cost)
                     if confirmation[-1]['c']>confirmation[0]['o'] else {'outcome':'SKIP'})
    return {'t':t,'regime':f['regime'] if f else 'UNKNOWN','cohort':cohort,
                 'outcomes':dict(zip(VARIANTS,(immediate,early,delayed)))}


def _summarize_paths(out,data,counts):
    out['opportunities']=len(data);out['coverage']=dict(counts)
    out['variants']={v:_metric([r['outcomes'][v] for r in data]) for v in VARIANTS}
    out['by_cohort']={k:_metric([r['outcomes'][VARIANTS[0]] for r in data if r['cohort']==k])
                      for k in sorted({r['cohort'] for r in data})}
    out['by_regime']={k:_metric([r['outcomes'][VARIANTS[0]] for r in data if r['regime']==k])
                      for k in sorted({r['regime'] for r in data})}
    # Paired, opportunity-level comparison. Do not drop losses just because
    # the other variant skips, and never fill missing observations with zero.
    paired=[r for r in data if all(r['outcomes'][v] is not None for v in VARIANTS)]
    def net(a):return 0. if a['outcome']=='SKIP' else a['net_bps']
    out['paired_opportunities']=len(paired)
    out['paired_delta_bps']={v:round(statistics.mean(net(r['outcomes'][v])-net(r['outcomes'][VARIANTS[0]]) for r in paired),3)
                            if paired else None for v in VARIANTS[1:]}
    out['empirical']=empirical_review(data)
    out['state']='EVALUATED_RESEARCH_ONLY' if data else 'WAIT_VALID_OBSERVATIONS'
    return out


# The stock bridge deliberately shares only the scenario evaluator, not fitted
# coefficients or the frozen crypto protocol. Read the existing audit in a
# bounded working set. Never fetch a paid feed or change the order universe.
STOCK_SCHEMA='recorded_stock_plan_paths_v1'
STOCK_BAR_LIMIT=4800


def review_stock_paths(ordered,root,now,*,memory_ok=lambda:True,time_budget=12.,stock_selection=None):
    """Descriptive IEX stock/ETF paths on recorded flat positive snapshots."""
    import json
    import sqlite3
    from contextlib import closing
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo
    from paper_research import clean_bars, timestamp
    from trading_intelligence_v6 import STOCKS
    from stock_learning_universe import universe
    stock_symbols,universe_meta=stock_selection if stock_selection is not None else universe(root,now,STOCKS)

    out={'schema':STOCK_SCHEMA,'market':'STOCK','feed':'iex',
         'state':'WAIT_VALID_OBSERVATIONS','order_authority':False,
         'auto_promotion':False,'mode':'RETROSPECTIVE_PRICE_SCENARIOS',
         'opportunities':0,'variants':{},'by_cohort':{},'by_regime':{},
         'universe':list(stock_symbols),**universe_meta,'cost_basis':'recorded_round_trip_bps',
         'stress_extra_bps':STRESS,'fixed_hold_minutes':[15,45],
         'bar_limit_per_symbol':STOCK_BAR_LIMIT,
         'note':'Existing audit IEX bars only, standard New York weekday session bounds; early closes and corporate actions are not independently verified. Gaps remain missing. Revisions may exist. Same scenario variants, not fills, operational calibration or a frozen holdout.'}
    path=Path(root)/'runtime_audit.sqlite'
    if not path.is_file():
        return {**out,'state':'AUDIT_UNAVAILABLE'}
    deadline=time.monotonic()+max(0.,min(12.,float(time_budget)))
    def guard():
        return time.monotonic()<deadline and memory_ok()
    if not guard():
        return {**out,'state':'RESOURCE_DEFERRED'}
    zone=ZoneInfo('America/New_York')
    by_symbol=defaultdict(list)
    last={};counts=Counter();data=[]
    for i,(t,_identity,market,symbol,event,cohort,cost,row) in enumerate(ordered):
        if i%128==0 and not guard():
            return {**out,'state':'RESOURCE_DEFERRED'}
        if market!='STOCK' or event!='SNAPSHOT':
            continue
        if symbol not in stock_symbols:
            counts['outside_history_universe']+=1;continue
        tp=number(row['take_profit_pct']);sl=number(row['stop_loss_pct'])
        if tp is None or sl is None or not 0<tp<=1 or not 0<sl<1:
            counts['invalid_geometry']+=1;continue
        start=int(t//60)*60+60
        if start+50*60>now:
            counts['not_mature']+=1;continue
        decision=datetime.fromtimestamp(t,zone)
        end=datetime.fromtimestamp(start+50*60,zone)
        if (decision.weekday()>=5 or end.date()!=decision.date()
                or decision.hour*60+decision.minute<570
                or end.hour*60+end.minute>960 or (end.hour==16 and end.second!=0)):
            counts['outside_standard_session']+=1;continue
        if t-last.get(symbol,-math.inf)<MAX_HORIZON:
            counts['overlap']+=1;continue
        # Reserve the first eligible opportunity without inspecting the bars.
        last[symbol]=t
        by_symbol[symbol].append((t,cohort,tp,sl,cost,start))
    planned=sum(map(len,by_symbol.values()))
    out['planned_opportunities']=planned
    out['symbols_with_candidates']=len(by_symbol)
    done=set()
    def partial(reason):
        if not data:
            return {**out,'state':'RESOURCE_DEFERRED' if reason=='RESOURCE' else 'AUDIT_UNAVAILABLE',
                    'partial':True,'symbols_evaluated':len(done)}
        report=_summarize_paths(out,data,counts)
        report.update(state='PARTIAL_RESEARCH_ONLY',partial=True,
                      symbols_evaluated=len(done),error_type=reason)
        report['empirical']['validation_passed']=False
        return report
    if not by_symbol:
        return {**_summarize_paths(out,data,counts),'partial':False,'symbols_evaluated':0}
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=.5)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA cache_size=-2048')
            db.execute('PRAGMA mmap_size=0')
            db.set_progress_handler(lambda:int(time.monotonic()>=deadline),1000)
            for symbol in stock_symbols:
                if symbol not in by_symbol:
                    continue
                if not guard():
                    return partial('RESOURCE')
                raw=[]
                for i,(key,payload) in enumerate(db.execute(
                    "SELECT ts,substr(payload,1,2048) FROM bars WHERE symbol=? AND feed='iex' ORDER BY ts DESC LIMIT ?",
                    (symbol,STOCK_BAR_LIMIT))):
                    if i%128==0 and not guard():
                        return partial('RESOURCE')
                    try:
                        bar=json.loads(payload)
                        if not isinstance(bar,dict) or timestamp(bar.get('t',bar.get('timestamp')))!=timestamp(key):
                            counts['invalid_audit_bar']+=1;continue
                        raw.append(bar)
                    except (ValueError,TypeError,OverflowError,OSError):
                        counts['invalid_audit_bar']+=1
                clean=clean_bars(raw,now=now,limit=STOCK_BAR_LIMIT)
                del raw
                index={}
                for bar in clean:
                    dt=datetime.fromtimestamp(bar['t'],zone)
                    if dt.weekday()<5 and 570<=dt.hour*60+dt.minute<960:
                        index[int(bar['t'])]=bar
                del clean
                for i,(t,cohort,tp,sl,cost,start) in enumerate(by_symbol[symbol]):
                    if i%32==0 and not guard():
                        return partial('RESOURCE')
                    data.append(_recorded_outcome(index,t,cohort,tp,sl,cost,start))
                del index
                done.add(symbol)
    except (sqlite3.Error,OSError,ValueError,OverflowError) as exc:
        return partial('RESOURCE' if not guard() else type(exc).__name__)
    if not guard():
        return partial('RESOURCE')
    return {**_summarize_paths(out,data,counts),'partial':False,'symbols_evaluated':len(done)}
