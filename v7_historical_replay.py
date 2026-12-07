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

REPLAY_SCHEMA='v7_counterfactual_5m_v1'
BUCKET=300
PAST=65*60
HOLD=60
CHECKPOINT=15
GRID=7200
MAX_STOCK_WINDOWS=1536
MAX_CRYPTO_WINDOWS=1024
MAX_OLD_CRYPTO_WINDOWS=224
MAX_DAYS=90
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


def _evaluate(index,at,market,counts):
    """The 15m exit decision exists only if the simulated position survived."""
    out={}
    if market=='STOCK' and not stock_session_path(at-PAST,at-PAST,65+HOLD):
        counts['outside_session']+=1
        return out
    past=_slice(index,at-PAST,13)
    x=_features(past)
    if x is None:
        counts['missing_asof']+=1
        return out
    cost=COST[market]
    stop=min(150.,max(30.,x[3]*.65))
    target=min(300.,max(60.,stop*1.8,cost+20.))
    # One declared hypothetical protection policy, never inferred to have
    # been used historically. Reuse conservative shared barrier replay.
    plan=[stop,target,target*.5,stop,cost]
    g={'minutes':HOLD,'sl':stop/10000,'tp':target/10000,
       'trail_activate':plan[2]/10000,'trail_stop':plan[3]/10000}
    counts['ENTRY_selected']+=1
    future=_slice(index,at,HOLD//5)
    entry=path_label(future,at,g,cost,bar_seconds=BUCKET) if future is not None else None
    if entry is None:
        counts['ENTRY_missing']+=1
    else:
        counts['ENTRY_'+entry['outcome']]+=1
        out['ENTRY']=(at,x+plan,entry['net_bps'],entry['outcome'])
    prefix=_slice(index,at,CHECKPOINT//5)
    if prefix is None:
        counts['EXIT_missing_prefix']+=1
        return out
    first=path_label(prefix,at,{**g,'minutes':CHECKPOINT},cost,bar_seconds=BUCKET)
    if first is None:
        counts['EXIT_missing_prefix']+=1
        return out
    if first['outcome']!='TIMEOUT':
        counts['EXIT_already_closed']+=1
        return out
    when=at+CHECKPOINT*60
    features=_features(past[CHECKPOINT//5:]+prefix)
    avg=prefix[0]['o'];peak=max(avg,max(b['h'] for b in prefix));mark=prefix[-1]['c']
    held={'avg_entry':avg,'peak':peak,'minutes':HOLD-CHECKPOINT}
    counts['EXIT_selected']+=1
    tail=_slice(index,when,(HOLD-CHECKPOINT)//5)
    result=path_label(tail,when,g,cost,held=held,bar_seconds=BUCKET) if tail is not None else None
    if result is None or features is None:
        counts['EXIT_missing']+=1
    else:
        xx=features+plan+[(mark/avg-1)*10000,(mark/peak-1)*10000]
        if not all(math.isfinite(v) and abs(v)<=1e5 for v in xx):
            counts['EXIT_missing']+=1
        else:
            counts['EXIT_'+result['outcome']]+=1
            out['EXIT']=(when,xx,result['net_bps'],result['outcome'])
    return out


def replay_window(bars,at,market,counts):
    return _evaluate(_index(bars,at+HOLD*60),at,market,counts)


def replay_series(bars,market,now,*,cap=256,memory_ok=lambda:True):
    """Existing rolling series; deterministic slot cap and bounded working set."""
    counts=Counter();groups={'ENTRY':[],'EXIT':[]}
    if not bars:
        return groups,{'slots_planned':0,'slots_read':0,'partial':False}
    index=_index(bars,now)
    if not index:
        return groups,{'slots_planned':0,'slots_read':0,'partial':False}
    slots=slot_times(min(index),min(max(index)+BUCKET,now),market,cap)
    read=0
    for at in slots:
        if not memory_ok():
            break
        for kind,row in _evaluate(index,at,market,counts).items():
            groups[kind].append(row)
        read+=1
    return groups,{**dict(counts),'slots_planned':len(slots),'slots_read':read,
                   'partial':read!=len(slots)}


def _archive_window(db,aliases,feed,at,now):
    from trading_intelligence_v6 import epoch,iso
    lo=at-PAST;hi=at+HOLD*60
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


def archive_replay(root,market,symbols,now,*,before=None,memory_ok=lambda:True,time_budget=12.):
    """Read indexed exact windows across the available historical date span.

    Older crypto slots stop before the rolling series starts. Never stitch
    source fragments into a window or choose another feed after seeing payoff.
    """
    from trading_intelligence_v6 import readonly,epoch,iso
    path=Path(root)/'runtime_audit.sqlite'
    groups={'ENTRY':[],'EXIT':[]};counts=Counter()
    meta={'source':'runtime_audit.sqlite/'+('iex' if market=='STOCK' else 'crypto'),
          'slots_planned':0,'slots_read':0,'symbols_read':0,'partial':False}
    if not path.is_file() or not symbols:
        return groups,meta
    deadline=time.monotonic()+max(0.,min(12.,float(time_budget)))
    guard=lambda:time.monotonic()<deadline and memory_ok()
    total=MAX_STOCK_WINDOWS if market=='STOCK' else MAX_OLD_CRYPTO_WINDOWS
    cap=min(64,max(1,total//len(symbols)))
    feed='iex' if market=='STOCK' else 'crypto'
    plans=[]
    try:
        with closing(readonly(path,deadline)) as db:
            for symbol in symbols:
                if not guard():
                    meta['partial']=True;break
                hi=min(now,(before or {}).get(symbol,now))
                aliases=tuple(dict.fromkeys((symbol,symbol.replace('/',''))))
                lower=now-MAX_DAYS*86400
                starts=[];ends=[]
                for alias in aliases:
                    for order,target in (('ASC',starts),('DESC',ends)):
                        row=db.execute("SELECT ts FROM bars WHERE symbol=? AND ts>=? AND ts<? AND feed=? ORDER BY ts "+order+" LIMIT 1",
                                       (alias,iso(lower)[:17],iso(hi)[:17],feed)).fetchone()
                        if row is not None and epoch(row[0]) is not None:
                            target.append(epoch(row[0]))
                if not starts or not ends:
                    continue
                slots=slot_times(min(starts),min(hi,max(ends)+60),market,cap)
                if slots:
                    plans.append((aliases,slots))
            meta['slots_planned']=sum(len(s) for _,s in plans)
            touched=set()
            for j in range(max((len(s) for _,s in plans),default=0)):
                for aliases,slots in plans:
                    if j>=len(slots):
                        continue
                    if not guard():
                        meta['partial']=True;break
                    at=slots[j]
                    rows=_archive_window(db,aliases,feed,at,now)
                    if not guard():
                        meta['partial']=True;break
                    for kind,row in replay_window(rows,at,market,counts).items():
                        groups[kind].append(row)
                    meta['slots_read']+=1;touched.add(aliases[0])
                if meta['partial']:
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
    stock,stock_meta=archive_replay(root,'STOCK',stocks,now,memory_ok=memory_ok)
    crypto={'ENTRY':[],'EXIT':[]};rolling=Counter();before={};partial=False
    for pair in UNIVERSE:
        if not memory_ok():
            partial=True;break
        bars=clean_bars(history.get(pair,[]),now=now,limit=RESEARCH_BARS)
        if bars:
            before[pair]=bars[0]['t']
        rows,meta=replay_series(bars,'CRYPTO',now,cap=MAX_CRYPTO_WINDOWS//len(UNIVERSE),
                                memory_ok=memory_ok)
        for kind in crypto:
            crypto[kind].extend(rows[kind])
        rolling.update({k:v for k,v in meta.items() if type(v) is int})
        partial |= meta['partial']
    old,old_meta=archive_replay(root,'CRYPTO',UNIVERSE,now,before=before,memory_ok=memory_ok,time_budget=8.)
    for kind in crypto:
        crypto[kind].extend(old[kind])
    models={}
    for market,groups in (('STOCK',stock),('CRYPTO',crypto)):
        for kind,target,fs in (('ENTRY','plan_net',FEATURES),('EXIT','exit_advantage',EXIT_FEATURES)):
            if not memory_ok():
                raise RuntimeError('ai_memory_deferred')
            fitted=fit(groups[kind],fs,target)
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
    return models,{'schema':REPLAY_SCHEMA,'state':'REHEARSAL_ONLY',
                   'stock':stock_meta,'crypto_rolling':dict(rolling),'crypto_older':old_meta,
                   'partial':bool(partial or stock_meta['partial'] or old_meta['partial']),
                   'cost_assumptions_bps':COST,'grid_seconds':GRID,'checkpoint_minutes':CHECKPOINT,
                   'lookback_minutes':65,'hold_minutes':HOLD,'bar_seconds':BUCKET,
                   'order_authority':False,'auto_promotion':False}
