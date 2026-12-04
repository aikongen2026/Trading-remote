"""One-shot virtual PAPER experiment, no brokerage client or control writes."""
import json
import math
import re
import time
from pathlib import Path
from datetime import datetime,timezone
from resource_policy import disk_budget,small_research_allowed
from trading_intelligence_v6 import read_json,epoch,num,predict,MODEL_FILE
from prospective_ai import FIELDS

FILE='ai_half_hour_trial_20261204.json'
DURATION=1800
LIMIT=64*1024
NOTIONAL=100.
MAX_TRADES=3
MAX_LOSSES=2
MAX_GAP=45
DAY='2026-12-04'
POLICIES=('ai','baseline')

def safe_status(s,now):
    t=epoch(s.get('last_update'))
    return (s.get('paper') is True and s.get('auth_ok') is True and
            s.get('engine_state')=='RUNNING' and t is not None and -2<=now-t<=30
            and s.get('armed') is True and s.get('paused') is False and s.get('kill') is False
            and s.get('risk_blocked') is False and s.get('stock_session')=='REGULAR'
            and s.get('entry_close_window') is False and
            (s.get('order_audit') or {}).get('verified') is True and
            (s.get('storage_budget') or {}).get('new_entries_blocked') is False and
            (s.get('render_usage') or {}).get('new_entries_blocked') is False)

def quote(row,now):
    t=epoch(row.get('quote_time'));bid=num(row.get('bid'));ask=num(row.get('ask'))
    if t is None or not -2<=now-t<=20 or bid is None or ask is None or not 0<bid<=ask:
        return None
    return t,(bid+ask)/2

def eligible(s,now,model):
    out=[]
    for symbol,row in (s.get('symbols') or {}).items():
        if not isinstance(row,dict) or row.get('market')!='STOCK' or not re.fullmatch(r'[A-Z0-9._-]{1,25}',symbol):
            continue
        d=row.get('debug') or {};q=quote(row,now)
        if not q or d.get('half_hour_trial_eligible') is not True: continue
        x=[num(d.get(k)) for k in FIELDS]
        if any(v is None or abs(v)>1e5 for v in x) or not 0<=x[-1]<=2000: continue
        stop=num(d.get('dynamic_sl_pct'));target=num(d.get('dynamic_tp_pct'))
        if stop is None or target is None or not 0<stop<=.05 or not 0<target<=.1: continue
        out.append({'symbol':symbol,'quote_at':q[0],'price':q[1],'cost_bps':x[-1],
                    'stop':stop,'target':target,'p':predict(model,x),'features':x,
                    'baseline':d.get('half_hour_trial_edge_allowed') is True})
    return sorted(out,key=lambda r:r['symbol'])

def report(state):
    result={}
    for name,p in state['portfolios'].items():
        closed=[t for t in p['trades'] if t.get('net_bps') is not None]
        net=sum(t['net_bps'] for t in closed)
        result[name]={'entries':len(p['trades'])+int(bool(p['open'])),
                      'closed':len(closed),'unmeasured':len(p['trades'])-len(closed),
                      'open':int(bool(p['open'])),'net_usd_on_100_per_trade':round(net/100,4),
                      'net_usd_extra_25bp':round((net-25*len(closed))/100,4),
                      'wins':sum(t['net_bps']>0 for t in closed),'losses':sum(t['net_bps']<0 for t in closed),
                      'trades':p['trades'],'stop_reason':p.get('stop_reason')}
    return {'state':state['state'],'started_at':state['started_at'],'ends_at':state['ends_at'],
            'model_id':state['model_id'],'samples':state['samples'],'eligible_samples':state['eligible_samples'],
            'mode':'VIRTUAL_PAPER_QUOTES_NOT_BROKER_FILLS','order_authority':False,
            'reason':state.get('reason'),'portfolios':result,
            'note':'Same conservative non-edge gates; two observed policy choices, identical virtual $100 sizing, maximum one open and three entries each. Mid-price marks less estimated round-trip costs, not executable quotes or actual broker P/L. Sampled 15s paths can miss intraperiod stops. Not proof of superiority.'}

def persist(root,state):
    raw=json.dumps(state,allow_nan=False,separators=(',',':')).encode()
    if len(raw)>LIMIT: raise ValueError('trial_size')
    p=root/FILE;tmp=p.with_suffix('.tmp')
    try:
        tmp.write_bytes(raw);tmp.replace(p)
    finally:tmp.unlink(missing_ok=True)

def tick(root,now=None,status=None,ai=None):
    root=Path(root);now=time.time() if now is None else now
    path=root/FILE
    state=read_json(path,LIMIT)
    if path.exists() and not state:return {'state':'INVALID_PRESERVED'}
    if state and state.get('state')!='RUNNING':return {'state':'ALREADY_FINISHED'}
    if not small_research_allowed(disk_budget(root,refresh=True)):
        return {'state':'STORAGE_DEFERRED'}
    s=status if status is not None else read_json(root/'status.json',2*1024*1024)
    good=safe_status(s,now)
    if not state:
        if datetime.fromtimestamp(now,timezone.utc).date().isoformat()!=DAY: return {'state':'EXPIRED'}
        if not good:return {'state':'WAIT_SAFE_PAPER_STATUS'}
        ai=ai if ai is not None else read_json(root/MODEL_FILE,64*1024)
        model=(ai.get('models',{}).get('decision_stock') or {}).get('model')
        mid=ai.get('model_id')
        if not model or not isinstance(mid,str) or not re.fullmatch(r'[a-f0-9]{16}',mid):return {'state':'WAIT_MODEL'}
        state={'state':'RUNNING','started_at':now,'ends_at':now+DURATION,'model_id':mid,'model':model,
               'samples':0,'eligible_samples':0,'last_sample':now,'previous':[],
               'portfolios':{p:{'open':None,'trades':[],'stop_reason':None} for p in POLICIES}}
    late=now-state['last_sample']>MAX_GAP
    deadline=now>=state['ends_at']
    finish=deadline or not good or late
    reason='TIME_LIMIT' if deadline else 'SAFETY_OR_STALE_STATUS' if not good else 'OBSERVATION_GAP' if late else None
    state['samples']+=1
    state['last_sample']=now
    candidates=eligible(s,now,state['model']) if good and not finish else []
    state['eligible_samples']+=len(candidates)
    prev=set(state['previous'])
    state['previous']=[r['symbol'] for r in candidates]
    for name,p in state['portfolios'].items():
        pos=p['open']
        if pos:
            row=(s.get('symbols') or {}).get(pos['symbol']) or {}
            q=quote(row,now) if good else None
            why=None
            if finish:why=reason
            elif q and q[0]>pos['quote_at']:
                if q[1]<=pos['price']*(1-pos['stop']):why='STOP'
                elif q[1]>=pos['price']*(1+pos['target']):why='TARGET'
            if q and q[0]>pos['last_quote_at']:
                pos['last_quote_at']=q[0]
            if not why and now-pos['last_quote_at']>MAX_GAP:why='MISSING_QUOTE';q=None
            if why:
                measured=bool(q and q[0]>pos['quote_at'] and q[0]<=state['ends_at']+15 and not late)
                p['trades'].append({**pos,'closed_at':now,'exit_reason':why,
                                    'exit_price':q[1] if measured else None,
                                    'net_bps':(q[1]/pos['price']-1)*10000-pos['cost_bps'] if measured else None})
                p['open']=None
                if not measured:p['stop_reason']='UNMEASURED_EXIT'
        losses=sum(t.get('net_bps') is not None and t['net_bps']<0 for t in p['trades'])
        if losses>=MAX_LOSSES:p['stop_reason']='LOSS_LIMIT'
        if not finish and not p['open'] and not p['stop_reason'] and len(p['trades'])<MAX_TRADES:
            used={t['symbol'] for t in p['trades']}
            possible=[r for r in candidates if r['symbol'] in prev and r['symbol'] not in used and
                      (r['p']>=.6 if name=='ai' else r['baseline'])]
            if possible:
                # Same deterministic selection among policy-admitted candidates.
                pick=possible[0]
                p['open']={**pick,'entered_at':now,'last_quote_at':pick['quote_at'],'virtual_notional':NOTIONAL}
    if finish:state.update(state='FINISHED' if deadline and good and not late else 'STOPPED_SAFETY',reason=reason)
    persist(root,state)
    return report(state)
