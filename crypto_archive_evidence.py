"""Extended history for the EXISTING independent crypto regime evaluation.

No broker client, network, new model artifact or execution authority. Read one
consistent archive source, earliest available revision per minute. Historic
backfilled observations are retrospective price scenarios, not as-observed
quotes. Work is bounded by time, rows, horizon and the existing memory gate.
"""
from collections import defaultdict, deque
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics
import time

from market_learning import (VERSION,HISTORY_UNIVERSE,PERIOD,HISTORY_COST,STRESS,
                             features,barrier_outcome,learn,stats,select,evaluate_history)
from research_archive import NAME,connection

SOURCE='crypto_rolling_history'
SCHEMA='archive_regime_evidence_v1'
DAYS=90
MAX_RAW_ROWS=DAYS*1440*4
OUTCOMES=('TARGET','STOP','TIMEOUT')


def unique_minutes(db,symbol,lo,hi,now,guard,coverage,digest):
    """One canonical earliest archived observation; ambiguous ties are gaps."""
    previous=None
    chosen=None
    conflict=False
    for row in db.execute("""SELECT t,o,h,l,c,v,first_seen FROM crypto_bars
            WHERE source=? AND symbol=? AND t>=? AND t<? AND first_seen<=?
              AND first_seen>=t+60
            ORDER BY t,first_seen,o,h,l,c,v""",(SOURCE,symbol,lo,hi,now)):
        coverage['raw_rows']+=1
        if coverage['raw_rows']>MAX_RAW_ROWS:
            raise RuntimeError('archive_row_budget')
        if coverage['raw_rows']%2048==1:
            guard()
        if row[0]!=previous:
            if chosen is not None and not conflict:
                yield chosen
            if conflict:
                coverage['ambiguous_minutes']+=1
            previous=row[0];chosen=row;conflict=False
        elif row[-1]==chosen[-1] and row[1:6]!=chosen[1:6]:
            conflict=True
    if chosen is not None and not conflict:
        yield chosen
    if conflict:
        coverage['ambiguous_minutes']+=1


def archived_windows(root,now,*,memory_ok=lambda:True,time_budget=25.):
    result={'version':VERSION,'evidence_schema':SCHEMA,'mode':'HISTORICAL_PRICE_SCENARIOS',
            'order_authority':False,'auto_promotion':False,'cost_bps':HISTORY_COST,
            'stress_bps':STRESS,'universe':list(HISTORY_UNIVERSE),'coverage':{},
            'source':NAME+'/'+SOURCE,'state':'INSUFFICIENT_HISTORY',
            'requested_days':DAYS,'revision_policy':'earliest_archived_unambiguous',
            'point_in_time_quotes':False,'asof_epoch':now}
    by=defaultdict(list)
    if not (Path(root)/NAME).is_file():
        return {},{**result,'state':'ARCHIVE_UNAVAILABLE'}
    deadline=time.monotonic()+time_budget
    def guard():
        if time.monotonic()>=deadline or not memory_ok():
            raise RuntimeError('archive_resource_deferred')
    hi=int(now//PERIOD)*PERIOD
    lo=hi-DAYS*86400-61*60
    digest=hashlib.sha256()
    try:
        guard()
        with connection(root,timeout=.5,read_only=True) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA mmap_size=0')
            db.set_progress_handler(lambda:int(time.monotonic()>=deadline),10000)
            # One read transaction: no mid-evaluation revision changes.
            db.execute('BEGIN')
            for symbol in HISTORY_UNIVERSE:
                guard()
                digest.update(symbol.encode())
                coverage={'raw_rows':0,'bars':0,'first':None,'last':None,
                          'ambiguous_minutes':0,'invalid_minutes':0,
                          'missing_paths':0,'zero_volume_paths':0}
                result['coverage'][symbol]=coverage
                previous=deque(maxlen=61)
                pending=None
                future=[]
                def settle():
                    nonlocal pending,future
                    if pending is None:
                        return
                    at,observation=pending
                    label=barrier_outcome(future,at,observation['f'])
                    if label is None:
                        coverage['missing_paths']+=1
                    else:
                        # Quote-derived zero-volume bars are price observations,
                        # not proof of executable target/stop or entry. Retain
                        # terminal price mark, censor the execution scenario.
                        if future[0]['v']<=0 or any(
                            b['v']<=0 and (b['l']<=future[0]['o']*(1-observation['f']['stop_bps']/10000)
                            or b['h']>=future[0]['o']*(1+observation['f']['target_bps']/10000))
                            for b in future):
                            label.update(barrier=None,barrier_net=None)
                            coverage['zero_volume_paths']+=1
                        observation.update(label)
                    pending=None;future=[]
                for raw in unique_minutes(db,symbol,lo,hi,now,guard,coverage,digest):
                    t,o,h,l,c,v,seen=raw
                    if (not all(math.isfinite(x) for x in raw) or t%60 or
                        not 0<l<=min(o,c)<=max(o,c)<=h or v<0):
                        coverage['invalid_minutes']+=1
                        continue
                    b=dict(zip(('t','o','h','l','c','v'),raw[:6]))
                    digest.update(json.dumps(raw,separators=(',',':'),allow_nan=False).encode()+b'\n')
                    coverage['bars']+=1
                    if coverage['first'] is None:coverage['first']=t
                    coverage['last']=t
                    if pending is not None:
                        at,_=pending
                        if t>=at+PERIOD:
                            settle()
                        elif t>=at:
                            future.append(b)
                            if t+60==at+PERIOD:
                                settle()
                    previous.append(b)
                    at=t+60
                    if at%PERIOD or not hi-DAYS*86400<=at<=hi-PERIOD:
                        continue
                    f=features(list(previous),at)
                    if f is None:
                        continue
                    if pending is not None:
                        settle()
                    observation={'symbol':symbol,'f':f,'net':None}
                    by[at].append(observation)
                    pending=(at,observation)
                settle()
            guard()
        result['dataset_sha256']=digest.hexdigest()
        return by,result
    except (sqlite3.Error,OSError,RuntimeError,ValueError,TypeError) as exc:
        # Never train from an interrupted symbol prefix or partial read.
        return {},{**result,'state':'ARCHIVE_DEFERRED','error_type':type(exc).__name__}


def evaluate_barriers(partitions,model):
    """Same existing regimes; three empirical outcomes and one fixed payoff rule.

    Probabilities and strategy preferences are learned from train only.
    Validation and test cannot change them. No separate persisted model.
    """
    def probabilities(group):
        return [group.get(k) for k in ('target_first_fraction','stop_first_fraction','timeout_fraction')]
    # Equal time-slot weighting, shared by regime calibration and benchmark.
    base=learn([{'slot':w['slot'],'rows':[{**r,'f':{'regime':'ALL'}} for r in w['rows']]}
                for w in partitions['train']]).get('ALL',{})
    prior=probabilities(base)
    out={'selection_basis':'training_only','order_authority':False,
         'outcomes':list(OUTCOMES),'baseline_probabilities':prior,
         'cost_scenarios_bps':{'base':HISTORY_COST,'stress':HISTORY_COST+STRESS},
         'partitions':{}}
    for name,ws in partitions.items():
        values={p:[] for p in ('cash','always_long','multihorizon','learned','empirical_barrier')}
        kinds={p:{k:0 for k in OUTCOMES} for p in values}
        errors=[];base_errors=[]
        for w in ws:
            selected={p:w['picks'].get(p) for p in values if p!='empirical_barrier'}
            eligible=[r for r in w['rows'] if r['f']['active15']>=8 and
                      model.get(r['f']['regime'],{}).get('barrier_supported')]
            best=min(eligible,key=lambda r:(-model[r['f']['regime']]['barrier_mean_net_bps'],
                      -r['f']['r15'],r['symbol'])) if eligible else None
            selected['empirical_barrier']=best['symbol'] if best else None
            rows={r['symbol']:r for r in w['rows']}
            for p,s in selected.items():
                if s is None:continue
                r=rows[s];v=r.get('barrier_net');values[p].append(v)
                if v is not None:kinds[p][r['barrier']]+=1
            slot_error=[];slot_base=[]
            if all(x is not None for x in prior):
                for r in w['rows']:
                    group=model.get(r['f']['regime'],{})
                    p=probabilities(group)
                    if (r.get('barrier') not in OUTCOMES or group.get('barrier_slots',0)<30
                         or group.get('barrier_days',0)<5 or any(x is None for x in p)):
                        continue
                    y=[int(r['barrier']==k) for k in OUTCOMES]
                    slot_error.append(sum((a-b)**2 for a,b in zip(p,y)))
                    slot_base.append(sum((a-b)**2 for a,b in zip(prior,y)))
            if slot_error:
                errors.append(statistics.mean(slot_error));base_errors.append(statistics.mean(slot_base))
        out['partitions'][name]={'policies':{p:{**stats(v,len(ws)),'outcomes':kinds[p]}
                                             for p,v in values.items()},
            'calibration_slots':len(errors),
            'multiclass_brier':round(statistics.mean(errors),6) if errors else None,
            'baseline_brier':round(statistics.mean(base_errors),6) if base_errors else None}
    out['note']='Retrospective price scenarios with fixed geometry; not calibrated for actual production trade plans or broker fills. No automatic promotion.'
    return out


def history_report_from_archive(root,now,*,memory_ok=lambda:True,time_budget=25.):
    by,result=archived_windows(root,now,memory_ok=memory_ok,time_budget=time_budget)
    if not by:
        return result
    if not memory_ok():
        return {**result,'state':'ARCHIVE_DEFERRED'}
    return evaluate_history(by,result,now,days=DAYS,actual_span=True)
