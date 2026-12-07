"""Historical counterfactual rehearsal inside the existing V7 trainer.

Separate from recorded-plan labels and actual fills. Use complete UTC minute
observations aggregated to five-minute reference buckets; positive bucket
volume is not a fill or liquidity guarantee. The fixed hypothetical plan and
cost assumptions are independent of later prices and are NOT runtime settings.
No order client, settings writes, new scheduler or network requests.
"""
from collections import Counter
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import statistics
import time

from paper_research import aggregate, clean_bars, RESEARCH_BARS
from v7_plan_learning import path_label, stock_session_path
from v7_signal_intelligence import SIGNAL_SCHEMA,add_pair,paired_comparison,same_clock_times

REPLAY_SCHEMA='v7_counterfactual_5m_v1'
REPLAY_COVERAGE_PLAN='observed_asof_buckets_v1'
BUCKET=300
PAST=65*60
HOLD=60
CHECKPOINT=15
GRID=7200
MAX_STOCK_WINDOWS=1536
MAX_CRYPTO_WINDOWS=1024
MAX_OLD_CRYPTO_WINDOWS=224
MAX_DAYS=90
MAX_TIMESTAMP_ROWS=400000
MAX_SYMBOL_TIMESTAMPS=130000
MAX_CLOCK_WINDOWS=512
COST={'STOCK':12.,'CRYPTO':64.}
FEATURES=('return_5m_bps','return_15m_bps','return_60m_bps','volatility_bps',
          'range_position','relative_volume','stop_bps','target_bps',
          'trail_activate_bps','trail_stop_bps','assumed_cost_bps')
EXIT_FEATURES=FEATURES+('entry_distance_bps','peak_distance_bps')
NOTE='Hypothetical five-minute reference-price rehearsal, not recorded plan, fills, independent validation or order authority.'


def slot_times(lo,hi,market,cap):
    """Grid fixed before outcomes; sample across the available date span."""
    if lo is None or hi is None or cap<=0 or hi<=lo:
        return []
    first=math.ceil((lo+PAST)/GRID)*GRID
    last=math.floor((hi-HOLD*60)/GRID)*GRID
    slots=[at for at in range(first,last+1,GRID)
           if market!='STOCK' or stock_session_path(at-PAST,at-PAST,65+HOLD)]
    if len(slots)<=cap:
        return slots
    if cap==1:
        return slots[:1]
    return [slots[round(i*(len(slots)-1)/(cap-1))] for i in range(cap)]


def availability_slots(buckets,hi,market,cap):
    """Research sample based on already observed input coverage, not future labels.

    The 65-minute prefix must be present. Future path presence, prices and
    payoffs are never checked here. A matured but missing path is still selected
    and reported missing. Preserve a two-hour minimum separation per symbol.
    """
    if cap<=0:
        return []
    run=0;prev=None;last=None;slots=[]
    for t in sorted(set(buckets)):
        if t%BUCKET:
            continue
        at=t+BUCKET
        if at+HOLD*60>hi:
            break
        run=run+1 if prev is not None and t==prev+BUCKET else 1
        prev=t
        if (run<PAST//BUCKET or (last is not None and at-last<GRID)
                or (market=='STOCK' and not stock_session_path(at-PAST,at-PAST,65+HOLD))):
            continue
        slots.append(at);last=at
    if len(slots)<=cap:
        return slots
    if cap==1:
        return slots[:1]
    return [slots[round(i*(len(slots)-1)/(cap-1))] for i in range(cap)]


def _index(rows,now):
    """Do not let a revised duplicate silently replace the first observation."""
    minutes={};conflicts=set()
    for raw in rows:
        clean=clean_bars([raw],now=now,limit=1)
        if not clean:
            continue
        b=clean[0];t=b['t']
        if t in minutes and minutes[t]!=b:
            conflicts.add(t)
        minutes[t]=b
    for t in conflicts:
        minutes.pop(t,None)
    return {b['t']:b for b in aggregate([minutes[t] for t in sorted(minutes)],5)
            if b['v']>0}


def _slice(index,at,n):
    rows=[index.get(at+i*BUCKET) for i in range(n)]
    return rows if all(b is not None for b in rows) else None


def _features(rows):
    if rows is None or len(rows)!=13:
        return None
    closes=[b['c'] for b in rows];price=closes[-1]
    ret=[math.log(b/a) for a,b in zip(closes,closes[1:])]
    vol=statistics.pstdev(ret)*math.sqrt(12)*10000
    high=max(b['h'] for b in rows);low=min(b['l'] for b in rows)
    volume=statistics.mean(b['v'] for b in rows[:-1])
    x=[(price/closes[-2]-1)*10000,(price/closes[-4]-1)*10000,
       (price/closes[0]-1)*10000,vol,(price-low)/max(high-low,1e-12),
       min(20.,rows[-1]['v']/volume)]
    return x if all(math.isfinite(v) and abs(v)<=1e5 for v in x) else None


def entry_inputs(past,market):
    x=_features(past)
    if x is None:
        return None
    cost=COST[market]
    stop=min(150.,max(30.,x[3]*.65))
    target=min(300.,max(60.,stop*1.8,cost+20.))
    plan=[stop,target,target*.5,stop,cost]
    g={'minutes':HOLD,'sl':stop/10000,'tp':target/10000,
       'trail_activate':plan[2]/10000,'trail_stop':plan[3]/10000}
    return x+plan,g,cost


def exit_inputs(past,prefix,at,entry):
    if prefix is None:
        return None,'missing_prefix'
    x,g,cost=entry
    first=path_label(prefix,at,{**g,'minutes':CHECKPOINT},cost,bar_seconds=BUCKET)
    if first is None:
        return None,'missing_prefix'
    if first['outcome']!='TIMEOUT':
        return None,'already_closed'
    features=_features(past[CHECKPOINT//5:]+prefix)
    avg=prefix[0]['o'];peak=max(avg,max(b['h'] for b in prefix));mark=prefix[-1]['c']
    held={'avg_entry':avg,'peak':peak,'minutes':HOLD-CHECKPOINT}
    if features is None:
        return None,'missing'
    xx=features+x[6:]+[(mark/avg-1)*10000,(mark/peak-1)*10000]
    if not all(math.isfinite(v) and abs(v)<=1e5 for v in xx):
        return None,'missing'
    return (xx,held),None


def _evaluate(index,at,market,counts,*,signal_rows=None,history=None,benchmark_index=None):
    """The 15m exit decision exists only if the simulated position survived."""
    out={}
    if market=='STOCK' and not stock_session_path(at-PAST,at-PAST,65+HOLD):
        counts['outside_session']+=1
        return out
    past=_slice(index,at-PAST,13)
    entry=entry_inputs(past,market)
    if entry is None:
        counts['missing_asof']+=1
        return out
    x,g,cost=entry
    benchmark_index=benchmark_index or {}
    history=index if history is None else history
    counts['ENTRY_selected']+=1
    future=_slice(index,at,HOLD//5)
    entry=path_label(future,at,g,cost,bar_seconds=BUCKET) if future is not None else None
    if entry is None:
        counts['ENTRY_missing']+=1
    else:
        counts['ENTRY_'+entry['outcome']]+=1
        out['ENTRY']=(at,x,entry['net_bps'],entry['outcome'])
        add_pair(signal_rows,'ENTRY',out['ENTRY'],past,market,history,
                 _slice(benchmark_index,at-PAST,13))
    prefix=_slice(index,at,CHECKPOINT//5)
    held_data,reason=exit_inputs(past,prefix,at,(x,g,cost))
    if held_data is None:
        if reason=='missing':
            counts['EXIT_selected']+=1
        counts['EXIT_'+reason]+=1
        return out
    xx,held=held_data
    when=at+CHECKPOINT*60
    counts['EXIT_selected']+=1
    tail=_slice(index,when,(HOLD-CHECKPOINT)//5)
    result=path_label(tail,when,g,cost,held=held,bar_seconds=BUCKET) if tail is not None else None
    if result is None:
        counts['EXIT_missing']+=1
    else:
        counts['EXIT_'+result['outcome']]+=1
        out['EXIT']=(when,xx,result['net_bps'],result['outcome'])
        add_pair(signal_rows,'EXIT',out['EXIT'],past[CHECKPOINT//5:]+prefix,market,
                 history,_slice(benchmark_index,when-PAST,13))
    return out


def replay_window(bars,at,market,counts,*,signal_rows=None,history=None,benchmark_index=None):
    index=_index(bars,at+HOLD*60)
    return _evaluate(index,at,market,counts,signal_rows=signal_rows,
                     history=history,benchmark_index=benchmark_index)


def replay_series(bars,market,now,*,cap=256,memory_ok=lambda:True,signal_rows=None,benchmark_index=None):
    """Existing rolling series; deterministic slot cap and bounded working set."""
    counts=Counter();groups={'ENTRY':[],'EXIT':[]}
    if not bars:
        return groups,{'slots_planned':0,'slots_read':0,'partial':False}
    index=_index(bars,now)
    if not index:
        return groups,{'slots_planned':0,'slots_read':0,'partial':False}
    slots=availability_slots(index,now,market,cap)
    read=0
    for at in slots:
        if not memory_ok():
            break
        for kind,row in _evaluate(index,at,market,counts,signal_rows=signal_rows,
                                  benchmark_index=benchmark_index).items():
            groups[kind].append(row)
        read+=1
    return groups,{**dict(counts),'slots_planned':len(slots),'slots_read':read,
                   'partial':read!=len(slots)}


def archive_range(db,aliases,feed,lo,hi):
    from trading_intelligence_v6 import epoch,iso
    if not 0<hi-lo<=3*3600:
        return []
    rows=[]
    for alias in aliases:
        part=db.execute("""SELECT ts,substr(payload,1,2048) FROM bars
            WHERE symbol=? AND ts>=? AND ts<? AND feed=?
            ORDER BY ts LIMIT 501""",(alias,iso(lo)[:17],iso(hi)[:17],feed)).fetchall()
        if len(part)>500:
            return []
        for stamp,raw in part:
            try:
                b=json.loads(raw);t=epoch(stamp)
                if (not isinstance(b,dict) or t is None or not lo<=t<hi or t%60
                        or epoch(b.get('t',b.get('timestamp')))!=t):
                    return []
                rows.append(b)
            except (ValueError,TypeError,OverflowError,AttributeError):
                return []
    return rows


def _archive_window(db,aliases,feed,at,now):
    return archive_range(db,aliases,feed,at-PAST,at+HOLD*60)


def _observed_buckets(db,aliases,feed,lo,hi,guard,budget):
    """Bounded indexed timestamp scan; full payload checks still run later."""
    from trading_intelligence_v6 import epoch,iso
    limit=min(MAX_SYMBOL_TIMESTAMPS,max(0,budget))
    if not limit or not guard():
        return [],0,False
    end=int((hi-HOLD*60)//60)*60
    if end<=lo:
        return [],0,True
    minutes=set();read=0
    for alias in aliases:
        cursor=db.execute("""SELECT ts FROM bars
            WHERE symbol=? AND ts>=? AND ts<? AND feed=?
            ORDER BY ts LIMIT ?""",(alias,iso(lo)[:17],iso(end)[:17],feed,limit-read+1))
        while True:
            if not guard():
                return [],read,False
            batch=cursor.fetchmany(min(1024,limit-read+1))
            if not batch:
                break
            read+=len(batch)
            if read>limit:
                return [],read,False
            for stamp, in batch:
                t=epoch(stamp)
                if t is not None and lo<=t<end and t%60==0:
                    minutes.add(int(t))
    buckets=[t for t in minutes if t%BUCKET==0 and all(t+j*60 in minutes for j in range(5))]
    return buckets,read,True


def _clock_context(db,aliases,feed,at,market,history,checked,counts,guard,lo):
    """Read earlier same-clock buckets directly, rather than require that
    another selected scenario happened to cover that clock on an earlier day.
    """
    entry_times=same_clock_times(at-BUCKET,market)
    exit_times=same_clock_times(at+CHECKPOINT*60-BUCKET,market)
    for a,b in zip(entry_times,exit_times):
        if counts['clock_windows_read']>=MAX_CLOCK_WINDOWS or not guard():
            break
        if a<lo or b>=at or (a in history and b in history):
            continue
        key=(aliases[0],a,b)
        if key in checked:
            continue
        checked.add(key)
        start=min(a,b);end=max(a,b)+BUCKET
        counts['clock_windows_read']+=1
        prior=_index(archive_range(db,aliases,feed,start,end),end)
        for t in (a,b):
            if t in prior:
                history[t]=prior[t]
    return history


def archive_replay(root,market,symbols,now,*,before=None,memory_ok=lambda:True,time_budget=12.,signal_rows=None):
    """Read indexed exact windows across the available historical date span.

    Older crypto slots stop before the rolling series starts. Never stitch
    source fragments into a window or choose another feed after seeing payoff.
    """
    from trading_intelligence_v6 import readonly,epoch,iso
    path=Path(root)/'runtime_audit.sqlite'
    groups={'ENTRY':[],'EXIT':[]};counts=Counter()
    meta={'source':'runtime_audit.sqlite/'+('iex' if market=='STOCK' else 'crypto'),
          'coverage_plan':REPLAY_COVERAGE_PLAN,'slots_planned':0,'slots_read':0,
          'symbols_indexed':0,'symbols_read':0,'timestamp_rows_read':0,'partial':False}
    if not path.is_file() or not symbols:
        return groups,meta
    budget=max(0.,min(12.,float(time_budget)))
    started=time.monotonic()
    deadline=started+budget
    scan_deadline=started+budget*.55
    guard=lambda:time.monotonic()<deadline and memory_ok()
    scan_guard=lambda:time.monotonic()<scan_deadline and guard()
    total=MAX_STOCK_WINDOWS if market=='STOCK' else MAX_OLD_CRYPTO_WINDOWS
    cap=min(64,max(1,total//len(symbols)))
    feed='iex' if market=='STOCK' else 'crypto'
    plans=[]
    try:
        with closing(readonly(path,deadline)) as db:
            lower=now-MAX_DAYS*86400
            for symbol in symbols:
                if not scan_guard() or meta['timestamp_rows_read']>=MAX_TIMESTAMP_ROWS:
                    meta['partial']=True;break
                hi=min(now,(before or {}).get(symbol,now))
                aliases=tuple(dict.fromkeys((symbol,symbol.replace('/',''))))
                buckets,read,complete=_observed_buckets(
                    db,aliases,feed,lower,hi,scan_guard,MAX_TIMESTAMP_ROWS-meta['timestamp_rows_read'])
                meta['timestamp_rows_read']+=read
                if not complete:
                    meta['partial']=True
                    continue
                meta['symbols_indexed']+=1
                counts['observed_complete_timestamp_buckets']+=len(buckets)
                slots=availability_slots(buckets,hi,market,cap)
                if slots:
                    plans.append((aliases,slots))
            meta['slots_planned']=sum(len(s) for _,s in plans)
            touched=set()
            clock_history={}
            clock_checked=set()
            benchmarks={}
            stopped=False
            for j in range(max((len(s) for _,s in plans),default=0)):
                for aliases,slots in plans:
                    if j>=len(slots):
                        continue
                    if not guard():
                        stopped=True;break
                    at=slots[j]
                    rows=_archive_window(db,aliases,feed,at,now)
                    if not guard():
                        stopped=True;break
                    index=_index(rows,at+HOLD*60)
                    history=clock_history.setdefault(aliases[0],{}) if signal_rows is not None else None
                    bench={}
                    if signal_rows is not None and entry_inputs(_slice(index,at-PAST,13),market) is not None:
                        # Read exact earlier clock buckets, within the existing
                        # bounded training deadline and a shared query budget.
                        _clock_context(db,aliases,feed,at,market,history,clock_checked,counts,guard,lower)
                        if at not in benchmarks and len(benchmarks)<64 and guard():
                            ref=('SPY',) if market=='STOCK' else ('BTC/USD','BTCUSD')
                            benchmarks[at]=_index(archive_range(db,ref,feed,at-PAST,at+CHECKPOINT*60),
                                                  at+CHECKPOINT*60)
                        bench=benchmarks.get(at,{})
                    for kind,row in _evaluate(index,at,market,counts,signal_rows=signal_rows,
                                              history=history,benchmark_index=bench).items():
                        groups[kind].append(row)
                    if history is not None:
                        for t in (at-BUCKET,at+CHECKPOINT*60-BUCKET):
                            if t in index:
                                history[t]=index[t]
                        while len(history)>128:
                            del history[min(history)]
                    meta['slots_read']+=1;touched.add(aliases[0])
                if stopped:
                    meta['partial']=True
                    break
            meta['symbols_read']=len(touched)
    except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError) as exc:
        meta.update(partial=True,error_type=type(exc).__name__)
    meta['partial'] |= meta['slots_read']!=meta['slots_planned']
    return groups,{**meta,**dict(counts)}


def train_replay(root,history,now,stock_selection=None,*,memory_ok=lambda:True):
    from trading_intelligence_v6 import fit,STOCKS
    from stock_learning_universe import universe
    from market_learning import UNIVERSE
    stocks,_=stock_selection if stock_selection is not None else universe(root,now,STOCKS)
    stock_pairs={'ENTRY':[],'EXIT':[]};crypto_pairs={'ENTRY':[],'EXIT':[]}
    stock,stock_meta=archive_replay(root,'STOCK',stocks,now,memory_ok=memory_ok,signal_rows=stock_pairs)
    crypto={'ENTRY':[],'EXIT':[]};rolling=Counter();before={};partial=False
    btc_index=_index(clean_bars(history.get('BTC/USD',[]),now=now,limit=RESEARCH_BARS),now)
    comparisons={}
    for pair in UNIVERSE:
        if not memory_ok():
            partial=True;break
        bars=clean_bars(history.get(pair,[]),now=now,limit=RESEARCH_BARS)
        if bars:
            before[pair]=bars[0]['t']
        rows,meta=replay_series(bars,'CRYPTO',now,cap=MAX_CRYPTO_WINDOWS//len(UNIVERSE),
                                memory_ok=memory_ok,signal_rows=crypto_pairs,benchmark_index=btc_index)
        for kind in crypto:
            crypto[kind].extend(rows[kind])
        rolling.update({k:v for k,v in meta.items() if type(v) is int})
        partial |= meta['partial']
    del btc_index
    old,old_meta=archive_replay(root,'CRYPTO',UNIVERSE,now,before=before,memory_ok=memory_ok,time_budget=8.,signal_rows=crypto_pairs)
    for kind in crypto:
        crypto[kind].extend(old[kind])
    models={}
    for market,groups in (('STOCK',stock),('CRYPTO',crypto)):
        for kind,target,fs in (('ENTRY','plan_net',FEATURES),('EXIT','exit_advantage',EXIT_FEATURES)):
            if not memory_ok():
                raise RuntimeError('ai_memory_deferred')
            fitted=fit(groups[kind],fs,target)
            pairs=stock_pairs if market=='STOCK' else crypto_pairs
            if not memory_ok():
                raise RuntimeError('ai_memory_deferred')
            comparisons[market+'_'+kind]=paired_comparison(groups[kind],pairs[kind],fs,target,baseline=fitted)
            # Keep the fixed existing fit and validation requirements. Compact
            # only replay diagnostics to stay within the existing model limit.
            fitted.pop('feature_support',None)
            v=fitted.get('payoff_validation')
            if v:
                fitted['payoff_validation']={k:v[k] for k in
                    ('state','development_policy','common_labeled','outside_support_count','policies')
                    if k in v}
                fitted['payoff_validation'].update(note=NOTE,order_authority=False,auto_promotion=False)
            fitted.update(cohort=REPLAY_SCHEMA,note=NOTE,activation_ready=False,
                          order_authority=False,auto_promotion=False)
            models['v7_replay_'+kind.lower()+'_'+market.lower()]=fitted
    return models,{'schema':REPLAY_SCHEMA,'coverage_plan':REPLAY_COVERAGE_PLAN,'state':'REHEARSAL_ONLY',
                   'signal_research':{'schema':SIGNAL_SCHEMA,'cohorts':comparisons,
                                      'order_authority':False,'auto_promotion':False},
                   'stock':stock_meta,'crypto_rolling':dict(rolling),'crypto_older':old_meta,
                   'partial':bool(partial or stock_meta['partial'] or old_meta['partial']),
                   'cost_assumptions_bps':COST,'grid_seconds':GRID,'checkpoint_minutes':CHECKPOINT,
                   'lookback_minutes':65,'hold_minutes':HOLD,'bar_seconds':BUCKET,
                   'order_authority':False,'auto_promotion':False}
