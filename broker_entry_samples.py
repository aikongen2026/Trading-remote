"""Bounded broker-fill-anchored held-position research, no order access.

Use existing broker archive and exact order/fill identity. An observed held
snapshot is not proof of exclusive ownership, an executed exit or realized P/L.
Select on confirmed buys and observation time, never on subsequent outcomes.
"""
from contextlib import closing
import json
import re
import sqlite3
import time
from pathlib import Path

MAX_ACTIVITIES=4000
MAX_ENTRIES=240
MAX_PAYLOAD=8192
HOLD_WINDOW_SEC=1800
PLAN='broker_fill_anchored_hold_v1'


def held_samples(root,now,fields,*,memory_ok=lambda:True,time_budget=5.):
    from trading_intelligence_v6 import readonly,epoch,iso,num,EMBARGO
    from market_learning import UNIVERSE
    archive=Path(root)/'broker_history.sqlite'
    journal=Path(root)/'learning_v3.sqlite'
    meta={'plan':PLAN,'state':'UNAVAILABLE','partial':False,
          'activity_cap':MAX_ACTIVITIES,'entry_cap':MAX_ENTRIES,
          'activities_read':0,'confirmed_buy_orders':0,'held_snapshots':0,
          'stock_snapshots':0,'crypto_snapshots':0,'unmatched_orders':0}
    result=[]
    if not archive.is_file() or not journal.is_file():
        return result,meta
    deadline=time.monotonic()+max(0.,min(5.,float(time_budget)))
    checks=0
    def guard():
        nonlocal checks
        checks+=1
        return time.monotonic()<deadline and (checks%16!=1 or memory_ok())
    if not guard():
        return result,{**meta,'state':'DEFERRED','partial':True}
    try:
        with closing(readonly(archive,deadline)) as db:
            buys={}
            for i,(identity,payload) in enumerate(db.execute(
                    "SELECT id,substr(payload,1,?) FROM activities ORDER BY id DESC LIMIT ?",
                    (MAX_PAYLOAD,MAX_ACTIVITIES+1))):
                if i==MAX_ACTIVITIES:
                    meta['activity_sample_capped']=True
                    break
                if not guard():
                    return result,{**meta,'state':'PARTIAL','partial':True}
                meta['activities_read']+=1
                try:
                    a=json.loads(payload)
                    if not isinstance(a,dict) or str(a.get('id'))!=identity:
                        continue
                    if str(a.get('activity_type')).upper()!='FILL' or str(a.get('side')).lower()!='buy':
                        continue
                    t=epoch(a.get('transaction_time'));q=num(a.get('qty'))
                    oid=str(a.get('order_id') or '')
                    symbol=str(a.get('symbol') or '').upper().replace('/','')
                    if (t is None or not now-90*86400<=t<=now-EMBARGO or q is None or q<=0
                            or not 0<len(oid)<=100 or not re.fullmatch(r'[A-Z0-9._-]{1,30}',symbol)):
                        continue
                    old=buys.get(oid)
                    if old is not None and old[1]!=symbol:
                        buys[oid]=(None,None)
                    elif old is None or (old[0] is not None and t>old[0]):
                        buys[oid]=(t,symbol)
                except (ValueError,TypeError,AttributeError):
                    continue
            selected=sorted(((t,oid,s) for oid,(t,s) in buys.items() if t is not None),
                            reverse=True)[:MAX_ENTRIES]
            meta['buy_sample_capped']=len(buys)>MAX_ENTRIES
            confirmed=[]
            for t,oid,s in selected:
                if not guard():
                    return result,{**meta,'state':'PARTIAL','partial':True}
                row=db.execute('SELECT substr(payload,1,?) FROM orders WHERE id=?',(MAX_PAYLOAD,oid)).fetchone()
                try:
                    o=json.loads(row[0]) if row else {}
                    at=epoch(o.get('filled_at'));qty=num(o.get('filled_qty'))
                    kind=str(o.get('asset_class') or '').lower()
                    market='CRYPTO' if kind=='crypto' else 'STOCK' if kind=='us_equity' else None
                    if (str(o.get('id'))!=oid or not str(o.get('client_order_id') or '').startswith('tbe-')
                            or str(o.get('status')).lower()!='filled' or str(o.get('side')).lower()!='buy'
                            or str(o.get('symbol') or '').upper().replace('/','')!=s
                            or at is None or abs(at-t)>5 or qty is None or qty<=0 or market is None):
                        meta['unmatched_orders']+=1
                        continue
                    aliases=[s]
                    if market=='CRYPTO':
                        aliases=[a for a in UNIVERSE if a.replace('/','')==s]
                        if not aliases:
                            continue
                        aliases=list(dict.fromkeys([*aliases,s]))
                    confirmed.append((at,market,aliases))
                except (ValueError,TypeError,AttributeError):
                    meta['unmatched_orders']+=1
        meta['confirmed_buy_orders']=len(confirmed)
        seen=set()
        with closing(readonly(journal,deadline)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_decisions_sym_ts'").fetchone():
                return result,{**meta,'state':'INDEX_UNAVAILABLE','partial':True}
            for t,market,aliases in confirmed:
                if not guard():
                    meta['partial']=True
                    break
                upper=min(t+HOLD_WINDOW_SEC,now-EMBARGO)
                if upper<=t:
                    continue
                candidates=[]
                for alias in aliases:
                    row=db.execute("SELECT "+fields+""" FROM decisions INDEXED BY idx_decisions_sym_ts
                        WHERE symbol=? AND ts>=? AND ts<? AND market=?
                        AND event_type='SNAPSHOT' AND position_qty>1e-9
                        AND quote_age_sec BETWEEN 0 AND 20 AND price>0
                        AND estimated_cost_bps BETWEEN 0 AND 2000
                        ORDER BY ts,id LIMIT 1""",(alias,iso(t),iso(upper),market)).fetchone()
                    if row is not None and epoch(row['ts']) is not None:
                        candidates.append(row)
                if not candidates:
                    continue
                row=min(candidates,key=lambda x:(epoch(x['ts']),x['id']))
                if row['id'] not in seen:
                    seen.add(row['id']);result.append(row)
                    meta[market.lower()+'_snapshots']+=1
        meta['state']='PARTIAL' if meta['partial'] else 'SAMPLED'
    except (OSError,sqlite3.Error,ValueError,TypeError,OverflowError) as exc:
        meta.update(state='PARTIAL' if result else 'UNAVAILABLE',partial=True,
                    error_type=type(exc).__name__)
    meta['held_snapshots']=len(result)
    return result,meta
