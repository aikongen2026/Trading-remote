"""Bounded immutable-at-entry forecast observations; no order authority."""
import json
import math
import re
from pathlib import Path
from collections import Counter
from ai_strategy_comparison import compare, finite, recorded_buy
from resource_policy import disk_budget, small_research_allowed

FILE='trading_ai_prospective.json'
LIMIT=384*1024
MAX_ROWS=640
TRIAL_SECONDS=14*86400
HORIZON=3600
TOLERANCE=120
FIELDS=('technical_score','mtf_score','relative_strength','news_score','regime_score','global_risk','intel_score','spread_bps','estimated_rt_cost_bps')

def update(root,status,ai,now):
    from trading_intelligence_v6 import read_json,epoch,predict
    root=Path(root); path=root/FILE
    if not small_research_allowed(disk_budget(root)):
        return {'state':'STORAGE_DEFERRED'}
    existing=read_json(path,LIMIT)
    if path.exists() and not existing:
        return {'state':'JOURNAL_UNREADABLE_PRESERVED'}
    rows=existing.get('rows',[])
    if not isinstance(rows,list) or len(rows)>MAX_ROWS: return {'state':'JOURNAL_INVALID_PRESERVED'}
    quotes={}
    for s,row in (status.get('symbols') or {}).items():
        if not isinstance(row,dict): continue
        m=row.get('market');symbol=str(s).upper()
        if m not in ('STOCK','CRYPTO') or not re.fullmatch(r'[A-Z0-9./_-]{1,30}',symbol): continue
        t=epoch(row.get('quote_time'));price=finite(row.get('price'))
        if t is None or not -2<=now-t<=20 or price is None or price<=0: continue
        quotes[(m,symbol)]=(t,price,row)
    frozen=existing.get('frozen_models',{})
    if not isinstance(frozen,dict): return {'state':'JOURNAL_INVALID_PRESERVED'}
    # Freeze the first available model independently for each market. Rolling
    # training can continue, but this prospective experiment must not change.
    dirty=False
    modelid=ai.get('model_id')
    if isinstance(modelid,str) and re.fullmatch(r'[0-9a-f]{16}',modelid):
        for m in ('STOCK','CRYPTO'):
            model=(ai.get('models',{}).get('decision_'+m.lower()) or {}).get('model')
            if m not in frozen and model:
                frozen[m]={'model_id':modelid,'model':model,'started_at':now}
                dirty=True
    for r in rows:
        if r['outcome']!='PENDING': continue
        due=r['t']+HORIZON
        q=quotes.get((r['market'],r['symbol']))
        if q and due<=q[0]<=due+TOLERANCE:
            r['net']=(q[1]/r['price']-1)*10000-r['cost']
            r['marked_at']=q[0];r['outcome']='MEASURED';dirty=True
        elif now>due+TOLERANCE:
            r['outcome']='MISSING';dirty=True
    # One deterministic candidate per market per half hour; not chosen by
    # future returns or by the AI's own probability. No overlapping symbol.
    slot=int(now//1800)
    occupied={(r['market'],r['slot']) for r in rows}
    last={}
    for r in rows:
        key=(r['market'],r['symbol']);last[key]=max(last.get(key,0),r['t'])
    if frozen:
        for m in ('STOCK','CRYPTO'):
            if (m,slot) in occupied or len(rows)>=MAX_ROWS: continue
            trial=frozen.get(m) or {}
            model=trial.get('model');modelid=trial.get('model_id')
            if not model or not 0<=now-trial['started_at']<TRIAL_SECONDS: continue
            eligible=[]
            for (market,s),(t,price,row) in sorted(quotes.items()):
                if market!=m or t-last.get((m,s),-math.inf)<HORIZON+TOLERANCE: continue
                dbg=row.get('debug') or {}
                qty=finite(row.get('pos_qty'));signal=finite(row.get('signal'));age=finite(dbg.get('quote_age_sec'))
                x=[finite(dbg.get(k)) for k in FIELDS]
                if qty is None or abs(qty)>1e-9 or signal is None or signal<=0 or age is None or not 0<=age<=20: continue
                if any(v is None or abs(v)>1e5 for v in x) or not 0<=x[-1]<=2000: continue
                # Only actual recorded actions / known EV. Unknowns stay unknown.
                ev=finite(dbg.get('ev_bps'))
                eligible.append({'t':t,'symbol':s,'market':m,'price':price,'cost':x[-1],
                    'x':x,'p':predict(model,x),'model_id':modelid,'slot':slot,
                    'recorded_buy':recorded_buy(row.get('action')),'positive_ev':ev>0 if ev is not None else None,
                    'outcome':'PENDING'})
            if eligible:
                candidate=eligible[slot%len(eligible)]
                # Reserve space for eventual outcomes and leave the existing
                # evidence intact when the fixed-size file reaches its limit.
                preview=json.dumps({'schema':2,'frozen_models':frozen,'rows':rows+[candidate]},allow_nan=False,separators=(',',':')).encode()
                pending_count=sum(r['outcome']=='PENDING' for r in rows)+1
                if len(preview)+pending_count*96<=LIMIT:
                    rows.append(candidate);dirty=True
    if dirty:
        raw=json.dumps({'schema':2,'frozen_models':frozen,'rows':rows},allow_nan=False,separators=(',',':')).encode()
        if len(raw)>LIMIT:
            return {'state':'CAP_REACHED_OR_PENDING_UPDATES_DEFERRED','rows':len(existing.get('rows',[]))}
        if not small_research_allowed(disk_budget(root,refresh=True)):
            return {'state':'STORAGE_DEFERRED'}
        pending=path.with_suffix('.tmp')
        try:
            pending.write_bytes(raw);pending.replace(path)
        finally: pending.unlink(missing_ok=True)
    counts=Counter(r['outcome'] for r in rows)
    finished=bool(frozen) and all(now-v['started_at']>=TRIAL_SECONDS+HORIZON+TOLERANCE for v in frozen.values())
    # Evaluate each frozen model separately, never pool rolling models.
    return {'state':'CAP_REACHED' if len(rows)>=MAX_ROWS else 'TRIAL_WINDOW_COMPLETE' if finished else 'OBSERVING',
            'rows':len(rows),'capacity':MAX_ROWS,'outcomes':dict(counts),
            'frozen_models':{m:{'model_id':v['model_id'],'started_at':v['started_at'],'duration_days':14} for m,v in frozen.items()},
            'frozen_results':{m:compare([r for r in rows if r['model_id']==v['model_id'] and r['market']==m and r['outcome']=='MEASURED']) for m,v in frozen.items()},
            'note':'Recorded forecasts are frozen before outcomes. Missing timely quotes remain missing; no retrospective price fills.'}
