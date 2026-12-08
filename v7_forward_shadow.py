"""Prospective rehearsal of existing V7 replay weights, never orders.

Use only the existing audit archive and trainer scheduler. A frozen feature
window ends before the actual observation time. The delayed reference
entry/exit starts at the NEXT five-minute boundary, strictly in the future.
These delayed hypothetical payoffs are distinct from the locked V7 protocol,
recorded-plan model validation, actual holdings and broker fills.
"""
from collections import Counter
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from v7_historical_replay import (REPLAY_SCHEMA,FEATURES,EXIT_FEATURES,PAST,HOLD,
    CHECKPOINT,BUCKET,GRID,_index,_slice,entry_inputs,exit_inputs,archive_range)
from v7_plan_learning import path_label,stock_session_path
from v7_signal_intelligence import signal_features,SIGNAL_SCHEMA,same_clock_times
from research_archive import NAME,append,connection

SCHEMA='v7_forward_delayed_rehearsal_v1'
FORECAST='v7_forward_forecast'
OUTCOME='v7_forward_outcome'
STOCK_LIMIT=4
CRYPTO_LIMIT=3
PENDING_LIMIT=32
MAX_RECORD=8192


def forecast(rows,at,market,kind,symbol,data,now,*,benchmark=None,history=None):
    from trading_intelligence_v6 import VERSION,epoch,predict
    if (market not in ('STOCK','CRYPTO') or kind not in ('ENTRY','EXIT') or
            type(at) is not int or at%BUCKET or not 0<=now-at<=360 or
            not re.fullmatch(r'[A-Z0-9./_-]{1,30}',symbol)):
        return None
    age=epoch(data.get('asof'))
    if (data.get('version')!=VERSION or data.get('mode')!='PAPER_SHADOW_ONLY'
            or data.get('order_authority') is not False or data.get('auto_promotion') is not False
            or age is None or not 0<=now-age<=86400
            or not re.fullmatch('[a-f0-9]{16}',str(data.get('model_id') or ''))):
        return None
    fit=(data.get('models') or {}).get('v7_replay_'+kind.lower()+'_'+market.lower()) or {}
    names=FEATURES if kind=='ENTRY' else EXIT_FEATURES
    if (fit.get('state')!='TRAINED_SHADOW' or fit.get('cohort')!=REPLAY_SCHEMA
            or fit.get('features')!=list(names) or fit.get('order_authority') is not False
            or fit.get('auto_promotion') is not False):
        return None
    # Exclude current/incomplete minutes even if the archive has later rows.
    index=_index(rows,at)
    start=at if kind=='ENTRY' else at-CHECKPOINT*60
    past=_slice(index,start-PAST,13)
    entry=entry_inputs(past,market)
    if entry is None:
        return None
    x,g,cost=entry
    held=None;current=past
    if kind=='EXIT':
        prefix=_slice(index,start,CHECKPOINT//5)
        info,reason=exit_inputs(past,prefix,start,entry)
        if info is None:
            return None
        x,held=info
        current=past[CHECKPOINT//5:]+prefix
    future=int(now//BUCKET+1)*BUCKET
    due=future+HOLD*60 if held is None else start+HOLD*60
    if due<=future:
        return None
    if market=='STOCK' and not stock_session_path(start-PAST,start-PAST,int((due-start+PAST)//60)):
        return None
    model=fit.get('model') or {}
    try:
        if (any(len(model[k])!=len(names) or any(not math.isfinite(v) for v in model[k])
                for k in ('means','scales','weights')) or any(v<=0 for v in model['scales'])
                or not math.isfinite(model['bias'])):
            return None
        p=predict(model,x)
        if not math.isfinite(p) or not 0<=p<=1:
            return None
    except (ValueError,TypeError,KeyError,OverflowError):
        return None
    extra=signal_features(current,at,market,history=history,benchmark=benchmark)
    return {'schema':SCHEMA,'market':market,'kind':kind,'symbol':symbol,
            'feed':'iex' if market=='STOCK' else 'crypto','at':at,'observed_at':now,
            'forward_start':future,'due':due,'model_id':data['model_id'],'features':x,
            'signal_schema':SIGNAL_SCHEMA,'signal_features':extra,
            'probability':p,'proposal':('BUY_REHEARSAL' if kind=='ENTRY' else 'SELL_REHEARSAL') if p>=.6 else 'WAIT_REHEARSAL',
            'plan':g,'cost_bps':cost,'held':held,'order_authority':False,'auto_promotion':False}


def settle(record,rows,now):
    if record.get('schema')!=SCHEMA or record.get('order_authority') is not False:
        return None
    at=record['at'];start=record['forward_start'];due=record['due']
    if not at<=record['observed_at']<start<due or now<due+120:
        return None
    result={'schema':SCHEMA,'state':'MISSING_PATH','model_id':record['model_id'],
            'kind':record['kind'],'market':record['market'],'at':at,
            'forward_start':start,'due':due,'probability':record['probability'],
            'proposal':record['proposal'],'order_authority':False,'auto_promotion':False}
    index=_index(rows,min(now,due))
    held=record['held'];g=record['plan'];cost=record['cost_bps']
    if held is not None:
        gap=(start-at)//60
        prefix=_slice(index,at,gap//5)
        if prefix is None:
            return result
        prior=path_label(prefix,at,g,cost,held={**held,'minutes':gap},bar_seconds=BUCKET)
        if prior is None:
            return result
        if prior['outcome']!='TIMEOUT':
            return {**result,'state':'CENSORED_DURING_DELAY'}
        held={**held,'peak':max(held['peak'],max(b['h'] for b in prefix)),
              'minutes':(due-start)//60}
    tail=_slice(index,start,(due-start)//BUCKET)
    label=path_label(tail,start,g,cost,held=held,bar_seconds=BUCKET) if tail is not None else None
    if label is not None:
        result.update(state='SETTLED',outcome=label['outcome'],net_bps=label['net_bps'],
                      correct=(record['probability']>=.6)==(label['net_bps']>0))
    return result


def key(at,market,kind,symbol):
    return f'{SCHEMA}:{at:016d}:{market}:{kind}:{symbol}'


def _pending(root,now):
    if not (root/NAME).is_file():
        return []
    low=f'{SCHEMA}:{int(now-86400):016d}:'
    high=f'{SCHEMA}:{int(now):016d}:~'
    with connection(root,timeout=.08,read_only=True) as db:
        return db.execute("""SELECT f.record_key,f.digest,substr(f.payload,1,?)
            FROM records f WHERE f.kind=? AND f.record_key BETWEEN ? AND ?
            AND NOT EXISTS(SELECT 1 FROM records o WHERE o.kind=? AND o.record_key=f.record_key)
            ORDER BY f.record_key LIMIT ?""",
            (MAX_RECORD+1,FORECAST,low,high,OUTCOME,PENDING_LIMIT)).fetchall()


def _exists(root,k):
    if not (root/NAME).is_file():
        return False
    with connection(root,timeout=.08,read_only=True) as db:
        return db.execute('SELECT 1 FROM records WHERE kind=? AND record_key=? LIMIT 1',
                          (FORECAST,k)).fetchone() is not None


def _aliases(symbol):
    return tuple(dict.fromkeys((symbol,symbol.replace('/',''))))


def tick(state_dir,now=None,*,paper=False):
    from ai_training_worker import admission,TrainingAdmission
    from memory_runtime import HEAVY_WORK_LOCK
    from resource_policy import disk_budget
    from render_usage_guard import read_usage
    from trading_intelligence_v6 import readonly,epoch,read_json,read_current_model,STOCKS
    from stock_learning_universe import universe
    from market_learning import UNIVERSE
    root=Path(state_dir)
    clock=time.time if now is None else lambda: now
    now=clock()
    def report(state,**kw):
        return {'schema':SCHEMA,'state':state,'order_authority':False,'auto_promotion':False,**kw}
    if paper is not True:
        return report('PAPER_REQUIRED')
    status=read_json(root/'status.json',2*1024*1024)
    updated=epoch(status.get('last_update'))
    if status.get('paper') is not True or status.get('auth_ok') is not True or updated is None or not -2<=now-updated<=90:
        return report('PAPER_STATUS_UNAVAILABLE')
    def storage_reason():
        if disk_budget(root,refresh=True).get('telemetry_allowed') is not True:
            return 'STORAGE_GUARD'
        if read_usage(root/'render_usage.json').get('policy') not in {'NORMAL','WARN','UNMETERED'}:
            return 'RENDER_USAGE_GUARD'
        return None
    reason=storage_reason()
    if reason:
        return report('RESOURCE_DEFERRED',reason=reason)
    if not HEAVY_WORK_LOCK.acquire(blocking=False):
        return report('RESOURCE_DEFERRED',reason='HEAVY_WORK_IN_PROGRESS')
    counts=Counter()
    try:
        # Use the existing cache-aware admission only at scheduled observation
        # and settlement windows. Retain both reserves and remeasure every
        # admission; never evict cache during another heavy job or idle ticks.
        at=int((now-60)//BUCKET)*BUCKET
        offset=at%GRID
        recover=offset in (0,CHECKPOINT*60) or HOLD*60<=offset<=HOLD*60+1800
        memory_ok=TrainingAdmission(root) if recover else admission
        def allowed():
            return storage_reason() is None and memory_ok()
        if not allowed():
            return report('RESOURCE_DEFERRED',reason=storage_reason() or 'MEMORY_GUARD',
                          recovery_window=recover)
        audit=root/'runtime_audit.sqlite'
        if not audit.is_file() or audit.is_symlink():
            return report('AUDIT_UNAVAILABLE')
        deadline=time.monotonic()+5.
        with closing(readonly(audit,deadline)) as db:
            for k,digest,raw in _pending(root,now):
                if time.monotonic()>=deadline or not allowed():
                    break
                if len(raw)>MAX_RECORD or hashlib.sha256(raw).hexdigest()!=digest:
                    counts['invalid_archive']+=1;continue
                record=json.loads(raw)
                if key(record['at'],record['market'],record['kind'],record['symbol'])!=k:
                    counts['invalid_archive']+=1;continue
                if now<record['due']+120:
                    continue
                rows=archive_range(db,_aliases(record['symbol']),record['feed'],
                                   record['at'],record['due'])
                result=settle(record,rows,now)
                if result is not None and allowed():
                    append(root,OUTCOME,k,result,immutable=True,timeout=.08,now=now)
                    counts[result['state']]+=1
            kind='ENTRY' if at%GRID==0 else 'EXIT' if at%GRID==CHECKPOINT*60 else None
            if kind is None:
                return report('WAIT_GRID',counts=dict(counts))
            data=read_current_model(root)
            stocks,_=universe(root,now,STOCKS,status=status)
            for market,syms,limit in (('STOCK',stocks,STOCK_LIMIT),('CRYPTO',UNIVERSE,CRYPTO_LIMIT)):
                if not syms:
                    continue
                offset=(at//GRID*limit)%len(syms)
                chosen=(list(syms[offset:])+list(syms[:offset]))[:limit]
                lo=at-PAST-(CHECKPOINT*60 if kind=='EXIT' else 0)
                feed='iex' if market=='STOCK' else 'crypto'
                if market=='STOCK' and not stock_session_path(lo,lo,int((at-lo+HOLD*60)//60)):
                    continue
                ref=('SPY',) if market=='STOCK' else ('BTC/USD','BTCUSD')
                bench=_slice(_index(archive_range(db,ref,feed,at-PAST,at),at),at-PAST,13)
                for symbol in chosen:
                    if time.monotonic()>=deadline or not allowed():
                        return report('RESOURCE_DEFERRED',counts=dict(counts))
                    k=key(at,market,kind,symbol)
                    if _exists(root,k):
                        counts['already_frozen']+=1;continue
                    fit=(data.get('models') or {}).get('v7_replay_'+kind.lower()+'_'+market.lower()) or {}
                    if fit.get('state')!='TRAINED_SHADOW':
                        counts['untrained']+=1;continue
                    aliases=_aliases(symbol)
                    rows=archive_range(db,aliases,feed,lo,at)
                    history={}
                    for t in same_clock_times(at-BUCKET,market):
                        if time.monotonic()>=deadline:
                            break
                        history.update(_index(archive_range(db,aliases,feed,t,t+BUCKET),t+BUCKET))
                    observed=clock()
                    frozen=forecast(rows,at,market,kind,symbol,data,observed,benchmark=bench,history=history)
                    if frozen is None:
                        counts['missing_or_untrained']+=1;continue
                    # Do not backdate observation to the beginning of a slow
                    # database read, or let the forward window already start.
                    completed=clock()
                    if completed-at>360 or completed+2>=frozen['forward_start']:
                        counts['late_observation']+=1;continue
                    frozen['observed_at']=completed
                    if allowed() and clock()+2<frozen['forward_start']:
                        append(root,FORECAST,k,frozen,immutable=True,timeout=.08,now=completed)
                        counts['frozen']+=1
        return report('REHEARSAL_ONLY',counts=dict(counts))
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
        return report('DEFERRED',error_type=type(exc).__name__,counts=dict(counts))
    finally:
        HEAVY_WORK_LOCK.release()
