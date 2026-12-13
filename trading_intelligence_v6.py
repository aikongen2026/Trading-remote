"""Bounded, CPU-only PAPER learning. No broker or execution interface."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import statistics as stats
import time
import threading
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from ai_knowledge import metadata as knowledge_metadata, recommendations, library

from ai_strategy_comparison import historic
from ai_payoff_research import evaluate as payoff_evaluate, support_indices, feature_audit

VERSION='trading-intelligence-v6.8'
MODEL_FILE='trading_ai_models_v6.json'
HORIZON=60
EMBARGO=62*60
EXIT_SAMPLE_EMBARGO=17*60
JOURNAL_WINDOWS=64
JOURNAL_WINDOW_WIDTH=384
SUPERVISOR='trading_ai_supervisor.json'
JFEATURES=('technical','mtf','relative','news','regime','global_risk','composite','spread_bps','estimated_cost_bps')
TECHNICAL_FEATURES=('technical','mtf','relative','spread_bps','estimated_cost_bps')
# Crypto relative strength is currently a constant zero. Do not require that
# field or unrelated external news features for a separate technical cohort.
CRYPTO_TECHNICAL_FEATURES=('technical','mtf','spread_bps','estimated_cost_bps')
CRYPTO_SAMPLER_TRAVERSAL='symbol_round_robin_v1'
CRYPTO_BUCKETS=64
CRYPTO_ROWS_PER_BUCKET=8
CRYPTO_BUCKET_SECONDS=7200
CRYPTO_SAMPLE_MAX_ROWS=7*CRYPTO_BUCKETS*CRYPTO_ROWS_PER_BUCKET
CFEATURES=('return_5m_bps','return_15m_bps','return_60m_bps','volatility_bps','range_position','relative_volume','stop_bps','target_bps','cost_bps')
STOCKS=('SPY','QQQ','IWM','AAPL','MSFT','NVDA','XLE','XLF')
DOC=Path(__file__).resolve().parent/'docs'/'TRADING_KNOWLEDGE_AND_EVIDENCE.md'


def num(x):
    try:
        if x is None or isinstance(x,bool): return None
        x=float(x)
        return x if math.isfinite(x) else None
    except (ValueError,TypeError,OverflowError):
        return None


def epoch(x):
    try:
        if isinstance(x,(int,float)) and not isinstance(x,bool): return num(x)
        d=datetime.fromisoformat(str(x).replace('Z','+00:00'))
        return d.timestamp() if d.tzinfo is not None else None
    except (ValueError,TypeError,OverflowError,OSError): return None


def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def read_json(path,limit=256*1024):
    try:
        with Path(path).open('rb') as f: raw=f.read(limit+1)
        if len(raw)>limit: return {}
        out=json.loads(raw)
        return out if isinstance(out,dict) else {}
    except (OSError,ValueError,TypeError): return {}


# The Render launcher runs the trading and learning workers in one process.
# At low disk headroom use one immutable bounded model slot, never a journal.
# A restart intentionally loses this slot; the persistent model is untouched.
_MODEL_LOCK=threading.Lock()
_MODEL_RUNTIME=None
from research_archive import MAX_JSON as MODEL_LIMIT

def publish_runtime_model(root,raw):
    global _MODEL_RUNTIME
    if not isinstance(raw,bytes) or len(raw)>MODEL_LIMIT:
        raise ValueError('runtime_model_size')
    data=json.loads(raw)
    if (not isinstance(data,dict) or data.get('version')!=VERSION
            or data.get('mode')!='PAPER_SHADOW_ONLY' or data.get('order_authority') is not False
            or data.get('auto_promotion') is not False or epoch(data.get('asof')) is None
            or not re.fullmatch('[a-f0-9]{16}',str(data.get('model_id') or ''))
            or not isinstance(data.get('models'),dict)):
        raise ValueError('runtime_model_schema')
    key=str(Path(root).resolve())
    with _MODEL_LOCK:
        if _MODEL_RUNTIME is not None and _MODEL_RUNTIME[0]==key and _MODEL_RUNTIME[1]>epoch(data['asof']):
            raise ValueError('runtime_model_older')
        _MODEL_RUNTIME=(key,epoch(data['asof']),raw)

def read_current_model(root):
    disk=read_json(Path(root)/MODEL_FILE,MODEL_LIMIT)
    key=str(Path(root).resolve())
    with _MODEL_LOCK:
        slot=_MODEL_RUNTIME
    if slot is not None and slot[0]==key:
        stamp=epoch(disk.get('asof'))
        if disk.get('version')!=VERSION or stamp is None or slot[1]>stamp:
            return {**json.loads(slot[2]),'storage_mode':'VOLATILE_RAM_ONLY'}
    return {**disk,'storage_mode':'PERSISTENT_FILE'} if disk else {}

def write_summary(path,data):
    raw=json.dumps(data,sort_keys=True,allow_nan=False,separators=(',',':')).encode()
    if len(raw)>32*1024: raise ValueError('supervisor_size')
    tmp=path.with_suffix('.tmp')
    try:
        tmp.write_bytes(raw)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def knowledge(reports,prior):
    """Curated executable principles from the reviewed research document.
    
    Read its fingerprint, not arbitrary instructions from a document or news.
    Actual report selections and prior results are contextual evidence only.
    """
    try:
        with DOC.open('rb') as f: raw=f.read(65537)
        digest=hashlib.sha256(raw).hexdigest() if len(raw)<=65536 else None
    except OSError:
        digest=None
    def selection(items):
        return {s:(items.get(s,{}).get('selection') or {}).get('state')
                for s in ('BTC/USD','ETH/USD','SOL/USD')}
    return {'report':'docs/TRADING_KNOWLEDGE_AND_EVIDENCE.md','sha256':digest,
            'report_available':digest is not None,'library':knowledge_metadata(),'previous_report_at':prior.get('updated_at'),
            'previous_strategy_results':selection(prior.get('symbols') or {}),
            'current_strategy_results':selection(reports),
            'principles':['PAPER_ONLY','NO_ORDER_AUTHORITY','FROZEN_FEATURES','NO_LOOKAHEAD',
                          'CHRONOLOGICAL_SPLIT','NONOVERLAP','COST_ADJUSTED_MARKS',
                          'SEPARATE_TARGET_STOP_TIMEOUT','BASELINE_REQUIRED',
                          'MISSING_DATA_NOT_ZERO','NO_AUTOMATIC_PROMOTION'],
            'note':'Reviewed report translated into fixed algorithms; not a language model or raw PDF training.'}


def readonly(path,deadline):
    db=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=1)
    try:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA cache_size=-2048')
        db.execute('PRAGMA mmap_size=0')
        db.execute('PRAGMA temp_store=MEMORY')
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        return db
    except BaseException:
        db.close()
        raise


JOURNAL_FIELDS="""id,substr(ts,1,80) AS ts,substr(symbol,1,40) AS symbol,
    substr(market,1,10) AS market,signal,price,position_qty,
    substr(event_type,1,20) AS event_type,quote_age_sec,
    technical,mtf,relative,news,regime,global_risk,composite,
    spread_bps,estimated_cost_bps,outcome_60m,outcome_15m,
    substr(action,1,100) AS action,expected_value_bps"""


def crypto_snapshot_rows(path,now,*,time_budget=4,memory_ok=lambda:True):
    """Bounded, indexed extra coverage of the seven existing crypto symbols.

    Fixed 2-hour calendar buckets, spread across the available 90-day span
    and its most recent day. Select on ex-ante fields only, not outcomes.
    Plan the same buckets first, then interleave symbols so a partial read
    does not always exhaust its deadline on the first few symbols.
    No full table scan, schema changes, network, or execution authority.
    """
    from market_learning import UNIVERSE
    meta={'state':'UNAVAILABLE','plan':'CRYPTO_FIXED_TIME_BUCKETS_V1',
          'max_rows':CRYPTO_SAMPLE_MAX_ROWS,'rows':0,'symbols':{},'partial':False,
          'traversal':CRYPTO_SAMPLER_TRAVERSAL}
    rows=[]
    deadline=time.monotonic()+time_budget
    if not memory_ok() or time_budget<=0:
        return rows,{**meta,'state':'DEFERRED','partial':True}
    try:
        with closing(readonly(path,deadline)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_decisions_sym_ts'").fetchone():
                return rows,{**meta,'state':'INDEX_UNAVAILABLE'}
            mature=int(now-EMBARGO)
            work=[]
            for symbol in UNIVERSE:
                if time.monotonic()>deadline or not memory_ok():
                    meta['partial']=True
                    break
                first=db.execute("""SELECT ts FROM decisions INDEXED BY idx_decisions_sym_ts
                    WHERE symbol=? AND ts>=? AND ts<=? ORDER BY ts LIMIT 1""",
                    (symbol,iso(now-90*86400),iso(mature))).fetchone()
                if not first or epoch(first[0]) is None:
                    meta['symbols'][symbol]={'buckets_planned':0,'buckets_read':0,'rows':0}
                    continue
                lo=max(int(now-90*86400),int(epoch(first[0])))
                # Start a bucket at the first observed timestamp's UTC grid
                # boundary; never use a partial final hour as a new cohort.
                first_slot=lo//CRYPTO_BUCKET_SECONDS
                last_slot=mature//CRYPTO_BUCKET_SECONDS
                n=last_slot-first_slot+1
                if n<=0:
                    continue
                recent=min(16,n)
                older=n-recent
                old_count=min(CRYPTO_BUCKETS-recent,older)
                old_slots={first_slot+round(i*(older-1)/max(1,old_count-1))
                           for i in range(old_count)}
                slots=sorted(old_slots|set(range(last_slot-recent+1,last_slot+1)),reverse=True)
                entry={'buckets_planned':len(slots),'buckets_read':0,'rows':0}
                meta['symbols'][symbol]=entry
                work.append((symbol,lo,slots,entry))
            # The calendar sample and query/row/time limits are unchanged.
            # Only traversal changes; no later outcome affects selection.
            for depth in range(max((len(slots) for _,_,slots,_ in work),default=0)):
                if meta['partial']:
                    break
                for symbol,lo,slots,entry in work:
                    if depth>=len(slots):
                        continue
                    slot=slots[depth]
                    if time.monotonic()>deadline or not memory_ok():
                        meta['partial']=True
                        break
                    lower=max(lo,slot*CRYPTO_BUCKET_SECONDS)
                    upper=min(mature+1,(slot+1)*CRYPTO_BUCKET_SECONDS)
                    if lower>=upper:
                        continue
                    part=db.execute("SELECT "+JOURNAL_FIELDS+"""
                        FROM decisions INDEXED BY idx_decisions_sym_ts
                        WHERE symbol=? AND ts>=? AND ts<? AND market='CRYPTO'
                        AND event_type='SNAPSHOT' AND signal>0
                        AND abs(position_qty)<1e-9 AND quote_age_sec BETWEEN 0 AND 20
                        AND estimated_cost_bps BETWEEN 0 AND 2000 AND price>0
                        ORDER BY ts,id LIMIT ?""",
                        (symbol,iso(lower),iso(upper),CRYPTO_ROWS_PER_BUCKET)).fetchall()
                    rows.extend(part)
                    entry['rows']+=len(part)
                    entry['buckets_read']+=1
                if meta['partial']:
                    break
        meta['state']='PARTIAL' if meta['partial'] else 'SAMPLED'
    except (sqlite3.Error,OSError,ValueError) as exc:
        meta.update(state='PARTIAL' if rows else 'UNAVAILABLE',partial=True,error_type=type(exc).__name__)
    meta['rows']=len(rows)
    return rows,meta


def journal_samples(root,now,time_budget=12,memory_ok=lambda:True,stock_selection=None,*,stock_time_budget=None,v7_sink=None):
    """Sample ID windows and a separate bounded crypto cohort, without outcome selection."""
    path=Path(root)/'learning_v3.sqlite'
    groups={'STOCK':[],'CRYPTO':[],'CRYPTO_TECH':[],'STOCK_TECH':[],'STOCK_EXIT':[],'CRYPTO_EXIT':[]}
    meta={'state':'UNAVAILABLE','source':'learning_v3.sqlite','rows':0,'windows_read':0,'windows_planned':0,'partial':False,
          'sampling_plan':'FIXED_ID_WINDOWS_64_V1','max_rows':JOURNAL_WINDOWS*JOURNAL_WINDOW_WIDTH,
          'exit_nonoverlap_seconds':EXIT_SAMPLE_EMBARGO}
    if not path.is_file(): return groups,meta
    rows=[]
    deadline=time.monotonic()+time_budget
    try:
        with closing(readonly(path,deadline)) as db:
            lo=db.execute('SELECT min(id) FROM decisions').fetchone()[0]
            hi=db.execute('SELECT max(id) FROM decisions').fetchone()[0]
            if lo is None: return groups,{**meta,'state':'EMPTY'}
            width=JOURNAL_WINDOW_WIDTH
            n=min(JOURNAL_WINDOWS,max(1,math.ceil((hi-lo+1)/width)))
            first_end=min(hi,lo+width-1)
            # Sample both ends of the source span with complete-width windows.
            # Selection is fixed by source IDs, not labels or model scores.
            anchors=sorted({round(hi-(hi-first_end)*i/max(n-1,1)) for i in range(n)},reverse=True)
            meta['windows_planned']=len(anchors)
            for anchor in anchors:
                if time.monotonic()>deadline or not memory_ok():
                    break
                part=db.execute('SELECT '+JOURNAL_FIELDS+
                    ' FROM decisions WHERE id BETWEEN ? AND ? ORDER BY id',
                    (max(lo,anchor-width+1),anchor)).fetchall()
                rows.extend(part);meta['windows_read']+=1
            meta['state']='SAMPLED'
    except (sqlite3.Error,OSError,ValueError) as exc:
        meta.update(state='PARTIAL' if rows else 'UNAVAILABLE',partial=True,error_type=type(exc).__name__)
    meta['partial']=meta['partial'] or meta['windows_read']<meta['windows_planned']
    # Reserve a separate small read budget so stock sampling is unchanged.
    # Missing index or resource pressure cannot trigger an unbounded scan.
    extra,meta['crypto_coverage']=crypto_snapshot_rows(path,now,
        time_budget=min(4.,max(0.,time_budget)),memory_ok=memory_ok)
    unique={r['id']:r for r in rows}
    meta['base_rows']=len(unique)
    unique.update({r['id']:r for r in extra})
    meta['crypto_additional_rows']=len(unique)-meta['base_rows']
    from stock_learning_universe import universe, sample_journal
    stock_symbols,universe_meta=stock_selection if stock_selection is not None else universe(root,now)
    before=len(unique)
    if stock_symbols:
        stock_extra,stock_meta=sample_journal(path,now,stock_symbols,JOURNAL_FIELDS,
            time_budget=min(45.,max(0.,time_budget if stock_time_budget is None else stock_time_budget)),memory_ok=memory_ok)
        unique.update({r['id']:r for r in stock_extra})
        del stock_extra
    else:
        stock_meta={'state':'UNIVERSE_UNAVAILABLE','partial':False,'rows':0,
                    'symbols_planned':0,'symbols_read':0}
    meta['stock_coverage']={**universe_meta,**stock_meta}
    meta['stock_additional_rows']=len(unique)-before
    if stock_meta.get('partial') or universe_meta['universe_truncated']:
        meta.update(partial=True,state='PARTIAL')
    from broker_entry_samples import held_samples
    before=len(unique)
    fill_rows,meta['broker_held_coverage']=held_samples(root,now,JOURNAL_FIELDS,memory_ok=memory_ok)
    unique.update({r['id']:r for r in fill_rows})
    meta['broker_held_additional_rows']=len(unique)-before
    # A partial optional broker cohort cannot contaminate entry readiness.
    # It remains explicitly marked and never counts as verified exit authority.
    meta['rows']=len(unique)
    del rows,extra,fill_rows
    counts={m:Counter() for m in groups};ordered=[]
    for i,r in enumerate(unique.values()):
        if i%512==0 and not memory_ok():
            meta.update(partial=True,state='PARTIAL',error_type='memory_guard')
            break
        m=r['market']
        if m not in ('STOCK','CRYPTO'): continue
        t=epoch(r['ts']);age=num(r['quote_age_sec']);q=num(r['position_qty'])
        if q is not None and q>1e-9: m=m+'_EXIT'
        c=counts[m];c['raw']+=1
        cost=num(r['estimated_cost_bps']);price=num(r['price'])
        symbol=str(r['symbol'] or '').upper().replace('/','')
        if (t is None or not now-90*86400<=t<=now-EMBARGO or
                age is None or not 0<=age<=20 or q is None or (not m.endswith('_EXIT') and abs(q)>1e-9) or
                price is None or price<=0 or cost is None or not 0<=cost<=2000 or
                not re.fullmatch(r'[A-Z0-9._-]{1,30}',symbol) or
                r['event_type']!='SNAPSHOT' or num(r['signal']) is None or (not m.endswith('_EXIT') and num(r['signal'])<=0)):
            c['excluded']+=1;continue
        # Predeclared technical-only cohort is not conditioned on availability
        # of unrelated news, regime or composite features. Missing values remain
        # missing. The full-feature challenger still uses its matched cohort.
        if m in ('STOCK','STOCK_EXIT'):
            lane='STOCK_TECH' if m=='STOCK' else 'STOCK_EXIT'
            if lane!=m: counts[lane]['raw']+=1
            tech=[num(r[k]) for k in TECHNICAL_FEATURES]
            if any(v is None or abs(v)>1e5 for v in tech) or tech[-2]<0:
                counts[lane]['missing_features']+=1
            else:
                ordered.append((t,r['id'],lane,symbol,tech,cost,r))
        if m=='STOCK_EXIT':
            continue
        if m=='CRYPTO_EXIT':
            tech=[num(r[k]) for k in CRYPTO_TECHNICAL_FEATURES]
            if any(v is None or abs(v)>1e5 for v in tech) or tech[-2]<0:
                counts[m]['missing_features']+=1
            else:
                ordered.append((t,r['id'],m,symbol,tech,cost,r))
            continue
        if m=='CRYPTO':
            lane='CRYPTO_TECH'
            counts[lane]['raw']+=1
            tech=[num(r[k]) for k in CRYPTO_TECHNICAL_FEATURES]
            if any(v is None or abs(v)>1e5 for v in tech) or tech[-2]<0:
                counts[lane]['missing_features']+=1
            else:
                ordered.append((t,r['id'],lane,symbol,tech,cost,r))
        x=[num(r[k]) for k in JFEATURES]
        absent=[k for k,v in zip(JFEATURES,x) if v is None or abs(v)>1e5]
        if absent:
            c['missing_features']+=1
            if m=='CRYPTO':
                c.update('missing_'+k for k in absent)
            continue
        ordered.append((t,r['id'],m,symbol,x,cost,r))
    if v7_sink is not None:
        from v7_plan_learning import candidate_samples
        candidates,v7_meta=candidate_samples(root,ordered,now,memory_ok=memory_ok,
            stock_symbols=stock_symbols if stock_symbols else None)
        v7_meta['partial'] = v7_meta['partial'] or meta['partial']
        v7_sink.update(candidates=candidates,metadata=v7_meta)
    last={}
    for t,_id,m,symbol,x,cost,r in sorted(ordered,key=lambda x:(x[0],x[1])):
        key=(m,symbol)
        # A held-position exit uses a 15m reference label (+2m tolerance),
        # not a 60m entry label. Keep the longer training/holdout embargo.
        gap=EXIT_SAMPLE_EMBARGO if m.endswith('_EXIT') else EMBARGO
        if t-last.get(key,-math.inf)<gap:
            counts[m]['overlap']+=1;continue
        last[key]=t
        counts[m]['selected']+=1
        outcome=num(r['outcome_15m'] if m.endswith('_EXIT') else r['outcome_60m'])
        if outcome is None or not -1<outcome<=10:
            counts[m]['missing_label']+=1;continue
        # The exit target is the reference-price advantage of selling now vs
        # waiting 15 minutes; neither is an executed sale. Do not deduct a
        # second full round-trip cost. Apply the same extra 25bp stress later.
        if m.endswith('_EXIT'):
            groups[m].append((t,x,-outcome*10000,None))
        else:
            groups[m].append((t,x,outcome*10000-cost,{'action':r['action'],'ev':num(r['expected_value_bps'])}))
    meta['markets']={m:dict(c) for m,c in counts.items()}
    meta['note']='Sampled flat positive snapshots; separate technical-only stock and crypto cohorts; separate held-stock and held-crypto 15m exit labels. Crypto coverage uses fixed indexed time buckets and no outcome selection. Legacy session, ownership and feed provenance incomplete. No realized fill claim.'
    return groups,meta


def candle_examples(bars,cost):
    """Disjoint 60m reference-price paths. No fabricated bars or fills."""
    out=[];counts=Counter();last=-math.inf
    for i in range(60,len(bars)-HORIZON):
        t=bars[i]['t']+60
        if t-last<EMBARGO: continue
        w=bars[i-60:i+1]
        if w[-1]['t']-w[0]['t']!=3600 or any(b['t']-a['t']!=60 for a,b in zip(w,w[1:])):
            continue
        entry=w[-1]['c']
        ret=[math.log(b['c']/a['c']) for a,b in zip(w,w[1:])]
        vol=stats.pstdev(ret)*math.sqrt(60)*10000
        high=max(b['h'] for b in w);low=min(b['l'] for b in w)
        volume=stats.mean(b['v'] for b in w[:-1])
        stop=min(150.,max(30.,vol*.65))
        target=min(300.,max(60.,stop*1.8,cost+20.))
        x=[(entry/w[-6]['c']-1)*10000,(entry/w[-16]['c']-1)*10000,
           (entry/w[0]['c']-1)*10000,vol,(entry-low)/max(high-low,1e-12),
           min(20.,w[-1]['v']/volume) if volume>0 else 0.,stop,target,cost]
        if any(not math.isfinite(v) or abs(v)>1e5 for v in x): continue
        last=t;counts['selected']+=1
        future=bars[i+1:i+HORIZON+1]
        if future[-1]['t']-bars[i]['t']!=HORIZON*60 or any(b['t']-a['t']!=60 for a,b in zip(bars[i:i+HORIZON],future)):
            counts['gap']+=1;continue
        upper=entry*(1+target/10000);lower=entry*(1-stop/10000)
        state='TIMEOUT'
        for bar in future:
            if bar['l']<=lower:
                state='STOP';break
            if bar['h']>=upper:
                state='TARGET';break
        counts[state]+=1
        net=(future[-1]['c']/entry-1)*10000-cost
        if math.isfinite(net): out.append((t,x,net,state))
    return out,dict(counts)


def stock_samples(root,now,time_budget=45,memory_ok=lambda:True,stock_selection=None,*,v7_sink=None):
    from paper_research import clean_bars
    from zoneinfo import ZoneInfo
    path=Path(root)/'runtime_audit.sqlite'
    from stock_learning_universe import universe
    stock_symbols,universe_meta=stock_selection if stock_selection is not None else universe(root,now,STOCKS)
    meta={'source':'runtime_audit.sqlite/IEX','state':'UNAVAILABLE','symbols':{},'partial':False,'cost_assumption_bps':12,**universe_meta}
    out=[]
    def read_v7_paths():
        if v7_sink is not None:
            from v7_plan_learning import stock_paths
            allowed=set(stock_symbols)
            selected={k:rows for k,rows in v7_sink['candidates'].items()
                      if k[0]=='STOCK' and k[1] in allowed}
            paths=stock_paths(root,selected,now,v7_sink['groups']['STOCK'],
                              v7_sink['coverage']['STOCK'],memory_ok=memory_ok,recovery=v7_sink.get('recovery'))
            v7_sink.setdefault('metadata',{})['stock_paths']=paths
    if not path.is_file():
        read_v7_paths()
        return out,meta
    started=time.monotonic()
    deadline=started+time_budget
    meta['time_budget_sec']=time_budget
    zone=ZoneInfo('America/New_York')
    try:
        with closing(readonly(path,deadline)) as db:
            for symbol in stock_symbols:
                if time.monotonic()>deadline or not memory_ok():
                    meta['partial']=True
                    break
                raw=[]
                for i,row in enumerate(db.execute("""SELECT ts,substr(payload,1,2048) FROM bars
                         WHERE symbol=? AND feed='iex' ORDER BY ts DESC LIMIT 4800""",(symbol,))):
                    if i%512==0 and (time.monotonic()>deadline or not memory_ok()):
                        meta['partial']=True
                        break
                    try:
                        b=json.loads(row[1])
                        if (isinstance(b,dict) and epoch(b.get('t',b.get('timestamp'))) is not None
                                and epoch(b.get('t',b.get('timestamp')))==epoch(row[0])):
                            raw.append(b)
                    except (ValueError,TypeError): pass
                if meta['partial'] or time.monotonic()>deadline:
                    meta['partial']=True
                    break
                clean=clean_bars(raw,now=now,limit=4800)
                del raw
                regular=[]
                for b in clean:
                    dt=datetime.fromtimestamp(b['t'],zone)
                    if dt.weekday()<5 and 570<=dt.hour*60+dt.minute<960:
                        regular.append(b)
                rows,counts=candle_examples(regular,12.)
                out.extend(rows)
                meta['symbols'][symbol]={'bars':len(regular),**counts}
                if v7_sink is not None and 'multistrategy_stock' in v7_sink:
                    v7_sink['multistrategy_stock'].add(regular,
                        lambda:time.monotonic()<deadline and memory_ok())
                del clean,regular,rows
            meta['state']='SAMPLED'
    except (sqlite3.Error,OSError,ValueError) as exc:
        meta.update(state='PARTIAL' if out else 'UNAVAILABLE',partial=True,error_type=type(exc).__name__)
    meta['partial']=meta['partial'] or len(meta['symbols'])<len(stock_symbols) or meta['universe_truncated']
    if meta['partial'] and meta['state']=='SAMPLED': meta['state']='PARTIAL'
    meta['elapsed_sec']=round(max(0.,time.monotonic()-started),3)
    meta['note']='Current stock/ETF universe, one symbol at a time. IEX regular-hours contiguous paths only; historical revisions and corporate actions not independently verified.'
    read_v7_paths()
    return out,meta


def sigmoid(v):
    return 1/(1+math.exp(-max(-35.,min(35.,v))))


def norm(x,means,scales):
    return [max(-5.,min(5.,(v-m)/s)) for v,m,s in zip(x,means,scales)]


def predict(model,x):
    z=norm(x,model['means'],model['scales'])
    return sigmoid(model['bias']+sum(a*b for a,b in zip(z,model['weights'])))


def fit(rows,features,target='net_mark'):
    """Fixed L2-regularized logistic model, trained on earlier data only."""
    out={'state':'INSUFFICIENT_EVIDENCE','target':target,'samples':len(rows),
         'features':list(features),'model':None,'auto_promotion':False}
    if not rows: return out
    rows=sorted(rows,key=lambda r:r[0])
    policy=library()[0]['validation']
    split=rows[int(policy['development_fraction']*len(rows))][0]
    dev=[r for r in rows if r[0]+EMBARGO<=split]
    hold=[r for r in rows if r[0]>=split]
    days=lambda rr:len({int(r[0]//86400) for r in rr})
    out.update(development=len(dev),holdout=len(hold),development_days=days(dev),
               holdout_days=days(hold),split_utc=iso(split),last_sample_utc=iso(rows[-1][0]),
               embargoed=len(rows)-len(dev)-len(hold))
    if (len(dev)<policy['minimum_development'] or len(hold)<policy['minimum_holdout'] or
            days(dev)<policy['minimum_development_days'] or days(hold)<policy['minimum_holdout_days']): return out
    label=lambda r:int(r[2]>0) if target in ('net_mark','exit_mark','plan_net','exit_advantage') else int(r[3]=='TARGET')
    y=[label(r) for r in dev];h=[label(r) for r in hold]
    if min(sum(y),len(y)-sum(y))<10 or min(sum(h),len(h)-sum(h))<5: return out
    d=len(features);means=[stats.mean(r[1][j] for r in dev) for j in range(d)]
    scales=[max(1e-6,stats.pstdev(r[1][j] for r in dev)) for j in range(d)]
    prior=sum(y)/len(y)
    bias=math.log(prior/(1-prior));weights=[0.]*d
    z=[norm(r[1],means,scales) for r in dev]
    for _ in range(32):
        grad=[0.]*d;gb=0.
        for x,yy in zip(z,y):
            e=sigmoid(bias+sum(a*b for a,b in zip(x,weights)))-yy;gb+=e
            for j,v in enumerate(x):grad[j]+=e*v
        bias-=.2*gb/len(y)
        weights=[w-.2*(g/len(y)+.04*w) for w,g in zip(weights,grad)]
    model={'means':means,'scales':scales,'weights':weights,'bias':bias}
    p=[predict(model,r[1]) for r in hold]
    score=stats.mean((a-b)**2 for a,b in zip(p,h))
    baseline=stats.mean((prior-b)**2 for b in h)
    selected=[r[2] for r,prob in zip(hold,p) if prob>=.6]
    out.update(state='TRAINED_SHADOW',model=model,brier=round(score,6),
               baseline_brier=round(baseline,6),beats_baseline=score<baseline,
               high_score_count=len(selected),
               high_score_mean_net_mark_bps=round(stats.mean(selected),3) if selected else None,
               high_score_cost_stress_bps={str(extra):round(stats.mean(selected)-extra,3) if selected else None
                                           for extra in policy['cost_stress_bps']},
               note='Exploratory rolling holdout; no prospective validation or execution-profit claim.')
    if target in ('net_mark','exit_mark','plan_net','exit_advantage'):
        out['payoff_validation']=payoff_evaluate(dev,hold,p,model)
        if target in ('plan_net','exit_advantage'):
            out['payoff_validation']['note']='Chronological price-path scenarios with recorded geometry and costs; not fills or independent promotion evidence.'
        out['feature_support']=feature_audit(dev,hold,model,features)
    if tuple(features)==JFEATURES and target=='net_mark':
        out['strategy_comparison']=historic(hold,p)
        # One predeclared research challenger, same chronological split and
        # outcome labels. Composite is excluded because it contains macro/news.
        indices=[JFEATURES.index(k) for k in TECHNICAL_FEATURES]
        reduced=[(t,[x[j] for j in indices],net,meta) for t,x,net,meta in rows]
        c=fit(reduced,TECHNICAL_FEATURES,target)
        out['technical_challenger']={k:c[k] for k in ('state','target','model','features','samples','development','holdout','split_utc','brier','baseline_brier','high_score_count','high_score_mean_net_mark_bps','high_score_cost_stress_bps','feature_support','payoff_validation') if k in c}
        out['technical_challenger'].update(order_authority=False,auto_promotion=False,
            note='Predeclared technical-only challenger; same later holdout. PAPER pilot requires separate readiness checks, not holdout-based model selection.')
    return out


def fit_crypto_reference(rows,*,complete=True):
    """Fit fixed-horizon price references separately from recorded-plan exits."""
    from v7_plan_learning import CRYPTO_FEATURES,PLAN_FEATURES
    fitted=fit(rows if complete else [],CRYPTO_FEATURES+PLAN_FEATURES,'net_mark')
    if not complete:
        fitted.update(state='PARTIAL_EVIDENCE',samples=len(rows))
    keys=('state','target','samples','features','model','development','holdout',
          'development_days','holdout_days','split_utc','last_sample_utc','embargoed',
          'brier','baseline_brier','beats_baseline','high_score_count',
          'high_score_mean_net_mark_bps','high_score_cost_stress_bps')
    out={k:fitted[k] for k in keys if k in fitted}
    out.update(cohort='v7_crypto_indicative_open_close_v1',
               basis='fixed_horizon_price_reference_not_plan_exit_or_fill',
               activation_ready=False,order_authority=False,auto_promotion=False)
    return out


def train(root,history,reports,prior,*,now=None,memory_ok=lambda:True,stock_selection=None,history_fetch=None):
    from paper_research import SYMBOLS,clean_bars,RESEARCH_BARS
    now=time.time() if now is None else now
    models={};sources={}
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    from v7_plan_learning import SCHEMA,PATH_READER,SAMPLING_PLAN,STOCK_FEATURES,CRYPTO_FEATURES,PLAN_FEATURES,EXIT_FEATURES,crypto_paths
    from v7_history_recovery import Recovery
    recovery=Recovery(root,now,history_fetch,memory_ok=memory_ok)
    v7={'recovery':recovery,'candidates':{},'metadata':{'schema':SCHEMA,'state':'UNAVAILABLE','partial':True,
            'selected':0,'order_authority':False,'auto_promotion':False},
        'groups':{m:{'ENTRY':[],'EXIT':[]} for m in ('STOCK','CRYPTO')},
        'coverage':{m:Counter() for m in ('STOCK','CRYPTO')}}
    journal,sources['decisions']=journal_samples(root,now,memory_ok=memory_ok,stock_selection=stock_selection,
        stock_time_budget=45.,v7_sink=v7)
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    for market in ('STOCK','CRYPTO'):
        if not memory_ok(): raise RuntimeError('ai_memory_deferred')
        models['decision_'+market.lower()]=fit(journal[market],JFEATURES)
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    # A separate technical-only crypto challenger does not replace the
    # full-feature model or participate in entry decisions. Preserve its
    # original cost-adjusted 60m label and chronological embargo.
    challenger=fit(journal['CRYPTO_TECH'],CRYPTO_TECHNICAL_FEATURES,'net_mark')
    models['decision_crypto']['technical_challenger']={k:challenger[k] for k in (
        'state','target','features','model','samples','development','holdout',
        'development_days','holdout_days','split_utc','brier','baseline_brier',
        'high_score_count','high_score_mean_net_mark_bps','high_score_cost_stress_bps') if k in challenger}
    models['decision_crypto']['technical_challenger'].update(
        cohort='PREDECLARED_CRYPTO_TECHNICAL_ONLY',order_authority=False,auto_promotion=False)
    models['pilot_stock']=fit(journal['STOCK_TECH'],TECHNICAL_FEATURES,'net_mark')
    models['pilot_stock']['cohort']='PREDECLARED_TECHNICAL_ONLY'
    models['exit_stock']=fit(journal['STOCK_EXIT'],TECHNICAL_FEATURES,'exit_mark')
    models['exit_crypto']=fit(journal['CRYPTO_EXIT'],CRYPTO_TECHNICAL_FEATURES,'exit_mark')
    models['exit_crypto'].update(cohort='PREDECLARED_HELD_CRYPTO_TECHNICAL_ONLY',order_authority=False)
    del journal
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    from v7_multistrategy import Collector, SCHEMA as MULTISTRATEGY_SCHEMA
    from stock_learning_universe import universe
    stock_selection=stock_selection if stock_selection is not None else universe(root,now,STOCKS)
    v7['multistrategy_stock']=Collector('STOCK',now,len(stock_selection[0]))
    stock,sources['stock']=stock_samples(root,now,memory_ok=memory_ok,stock_selection=stock_selection,v7_sink=v7)
    stock_multistrategy=v7.pop('multistrategy_stock').report()
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    models['price_stock']=fit(stock,CFEATURES)
    models['target_stock']=fit(stock,CFEATURES,'target_first')
    del stock
    crypto=[];meta={'source':'existing Alpaca crypto candles','symbols':{},'cost_assumption_bps':64}
    crypto_multistrategy=Collector('CRYPTO',now,len(SYMBOLS))
    for s in SYMBOLS:
        if not memory_ok(): raise RuntimeError('ai_memory_deferred')
        bars=clean_bars(history.get(s,[]),now=now,limit=RESEARCH_BARS)
        crypto_multistrategy.add(bars,memory_ok)
        rows,counts=candle_examples(bars,64.)
        crypto.extend(rows)
        meta['symbols'][s]={'bars':len(bars),'last_bar_utc':iso(bars[-1]['t']+60) if bars else None,**counts}
    sources['crypto']=meta
    sources['v7_multistrategy']={'schema':MULTISTRATEGY_SCHEMA,
        'markets':{'STOCK':stock_multistrategy,'CRYPTO':crypto_multistrategy.report()},
        'activation_ready':False,'order_authority':False,'auto_promotion':False}
    del crypto_multistrategy,stock_multistrategy
    models['price_crypto']=fit(crypto,CFEATURES)
    models['target_crypto']=fit(crypto,CFEATURES,'target_first')
    del crypto
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    reference_rows=[]
    crypto_meta=crypto_paths(root,v7['candidates'],now,history,v7['groups']['CRYPTO'],
                            v7['coverage']['CRYPTO'],memory_ok=memory_ok,recovery=recovery,
                            reference_rows=reference_rows)
    v7meta=v7['metadata']
    v7meta['path_recovery']=recovery.apply(v7['groups'],v7['coverage'])
    v7meta['path_reader']=PATH_READER
    v7meta['sampling_plan']=SAMPLING_PLAN
    v7meta['partial'] = (v7meta.get('partial') is not False or sources['stock'].get('partial') is not False
                         or (v7meta.get('stock_paths') or {}).get('partial') is not False
                         or crypto_meta['partial'])
    v7meta['crypto_paths']=crypto_meta
    v7meta['coverage']={}
    for market,base in (('STOCK',STOCK_FEATURES),('CRYPTO',CRYPTO_FEATURES)):
        planned=Counter(c[2] for (m,_s),cs in v7['candidates'].items() if m==market for c in cs)
        cov=v7['coverage'][market]
        v7meta['coverage'][market]={**dict(cov),'planned_entry':planned['ENTRY'],'planned_exit':planned['EXIT'],
            'unread_entry':max(0,planned['ENTRY']-cov['ENTRY_selected']),
            'unread_exit':max(0,planned['EXIT']-cov['EXIT_selected'])}
        for kind,target in (('ENTRY','plan_net'),('EXIT','exit_advantage')):
            if not memory_ok(): raise RuntimeError('ai_memory_deferred')
            fs=base+PLAN_FEATURES+(EXIT_FEATURES if kind=='EXIT' else ())
            fitted=fit(v7['groups'][market][kind],fs,target)
            fitted.update(order_authority=False,auto_promotion=False,cohort=SCHEMA,
                          activation_ready=False)
            models['v7_'+kind.lower()+'_'+market.lower()]=fitted
    if not memory_ok(): raise RuntimeError('ai_memory_deferred')
    reference_fit=fit_crypto_reference(reference_rows,complete=not v7meta['partial'])
    crypto_meta['indicative_reference']['entry_fit']={k:v for k,v in reference_fit.items() if k!='model'}
    del reference_rows
    sources['v7_plan_learning']=v7meta
    del v7
    from v7_historical_replay import train_replay
    replay,sources['v7_replay']=train_replay(root,history,now,stock_selection,memory_ok=memory_ok)
    models.update(replay)
    from market_learning import history_report
    # Reuse the same integrated archive regime evaluation, not a parallel
    # trading model. Retain the ordinary bounded history fallback when absent.
    archive=prior.get('independent_market_archive') or {}
    archive_at=num(archive.get('asof_epoch'))
    if (archive.get('state')=='EVALUATED_RESEARCH_ONLY'
            and archive.get('evidence_schema')=='archive_regime_evidence_v1'
            and archive.get('order_authority') is False and archive.get('auto_promotion') is False
            and archive_at is not None and 0<=now-archive_at<=21600):
        independent=archive
    else:
        independent=history_report(history,now,memory_ok=memory_ok)
    paths=(prior.get('decision_evidence') or {}).get('recorded_plan_paths') or {}
    if paths.get('schema')=='recorded_plan_paths_v1' and paths.get('order_authority') is False:
        empirical=paths.get('empirical') or {}
        sources['recorded_plan_paths']={'state':paths.get('state'),'opportunities':paths.get('opportunities'),
            'paired_opportunities':paths.get('paired_opportunities'),'calibration_state':empirical.get('state'),
            'calibration_validation_passed':empirical.get('validation_passed') is True,
            'order_authority':False,'purpose':'research_evidence_not_fitted_features'}
    stock_paths=(prior.get('decision_evidence') or {}).get('recorded_stock_plan_paths') or {}
    if (stock_paths.get('schema')=='recorded_stock_plan_paths_v1'
            and stock_paths.get('market')=='STOCK' and stock_paths.get('feed')=='iex'
            and stock_paths.get('order_authority') is False and stock_paths.get('auto_promotion') is False):
        empirical=stock_paths.get('empirical') or {}
        sources['recorded_stock_plan_paths']={'state':stock_paths.get('state'),
            'opportunities':stock_paths.get('opportunities'),
            'paired_opportunities':stock_paths.get('paired_opportunities'),
            'journal_sample_complete':stock_paths.get('journal_sample_complete') is True,
            'calibration_state':empirical.get('state'),
            'calibration_validation_passed':empirical.get('validation_passed') is True,
            'order_authority':False,'purpose':'research_evidence_not_fitted_features'}
    adaptive=prior.get('adaptive_v7') or {}
    if adaptive.get('order_authority') is False and adaptive.get('auto_promotion') is False:
        sources['adaptive_v7']={k:adaptive.get(k) for k in
            ('version','state','evidence','periods_utc','validation_passed','test_passed','activation_ready')}
        pre=adaptive.get('preliminary')
        if isinstance(pre,dict) and pre.get('order_authority') is False and pre.get('auto_promotion') is False:
            sources['adaptive_v7']['preliminary']={k:pre.get(k) for k in
                ('state','asof','windows','pretrial_windows','eligible_measured','rejected_measured','invalid_records')}
        sources['adaptive_v7']['purpose']='empirical_quote_regime_research_not_operational_fit'
    result={'version':VERSION,'mode':'PAPER_SHADOW_ONLY','asof':iso(now),
            'independent_market_history':independent,
            'models':models,'sources':sources,'knowledge':knowledge(reports,prior),
            'research_only_models':{'crypto_recorded_horizon_reference':reference_fit},
            'auto_promotion':False,'order_authority':False,
            'trained_models':sum(m['model'] is not None for m in models.values())}
    result['model_id']=hashlib.sha256(json.dumps(models,sort_keys=True,allow_nan=False).encode()).hexdigest()[:16]
    return result


def summary(ai):
    return {**{k:ai.get(k) for k in ('version','mode','asof','model_id','trained_models','sources','knowledge','auto_promotion','order_authority')},
            'independent_market_history':ai.get('independent_market_history'),
            'models':{k:{f:v for f,v in m.items() if f not in ('model','features')} for k,m in ai.get('models',{}).items()}}


def supervise(root,now=None):
    """Ten-minute read-only advisor; no decisions are sent to order engine."""
    from memory_runtime import memory_snapshot
    from resource_policy import disk_budget,small_research_allowed
    now=time.time() if now is None else now
    root=Path(root)
    status=read_json(root/'status.json',2*1024*1024)
    updated=epoch(status.get('last_update'))
    if status.get('paper') is not True or status.get('auth_ok') is not True or updated is None or not -2<=now-updated<=90:
        return None
    report=read_json(root/'paper_research_results.json')
    ai=read_current_model(root) or report.get('trading_ai_v6') or {}
    d=status.get('entry_diagnostics') or {}
    mem=memory_snapshot();disk=disk_budget(root,refresh=True)
    alerts=[]
    if not disk.get('telemetry_allowed'): alerts.append('BULK_TELEMETRY_DEFERRED')
    pilot=status.get('paper_ai_stock_pilot') or {}
    if pilot.get('requested') and (pilot.get('entry_readiness')!='READY' or pilot.get('exit_readiness')!='READY'):
        alerts.append('AI_PILOT_NOT_READY')
    if (mem.get('cgroup_working_set_headroom_bytes') or 0)<128*1048576: alerts.append('LOW_OR_UNKNOWN_MEMORY')
    if not ai.get('trained_models'): alerts.append('NO_TRAINED_MODEL')
    if not any(m.get('beats_baseline') for m in ai.get('models',{}).values()): alerts.append('NO_MODEL_BEATS_BASELINE')
    from symbol_pnl_view import reconciliation_health
    pnl_meta=status.get('symbol_pnl')
    pnl_meta=pnl_meta if isinstance(pnl_meta,dict) else {}
    pnl_state=reconciliation_health(pnl_meta,now)
    if (pnl_state!='OK' or pnl_meta.get('positions_status')!='OK'
            or pnl_meta.get('open_unverified_rows')!=0):
        alerts.append('PNL_NOT_VERIFIED')
    fitted_at=epoch(ai.get('asof'))
    age_hours=(now-fitted_at)/3600 if fitted_at is not None and fitted_at<=now else None
    if ai.get('trained_models') and ai.get('version')!=VERSION: alerts.append('MODEL_VERSION_BEHIND')
    if ai.get('trained_models') and (age_hours is None or age_hours>=24): alerts.append('MODEL_TRAINING_STALE')
    predictions={m:{'eligible_for_features':0,'complete_features':0,'scored':0,'above_60pct':0,'outside_support':0,'payoff_buffer_candidates':0,'payoff_policy_scored':0,
                    'missing_by_feature':{k:0 for k in JFEATURES},'outside_by_feature':{k:0 for k in JFEATURES}} for m in ('STOCK','CRYPTO')}
    debug_fields=('technical_score','mtf_score','relative_strength','news_score','regime_score','global_risk','intel_score','spread_bps','estimated_rt_cost_bps')
    for row in list((status.get('symbols') or {}).values())[:128]:
        if not isinstance(row,dict): continue
        m=row.get('market')
        if m not in predictions: continue
        entry=ai.get('models',{}).get('decision_'+m.lower()) or {}
        model=entry.get('model')
        dbg=row.get('debug') or {};qt=epoch(row.get('quote_time'));age=num(dbg.get('quote_age_sec'));qty=num(row.get('pos_qty'))
        if (qty is None or abs(qty)>1e-9 or (num(row.get('signal')) or 0)<=0 or
                qt is None or not -2<=now-qt<=20 or age is None or not 0<=age<=20): continue
        predictions[m]['eligible_for_features']+=1
        x=[num(dbg.get(k)) for k in debug_fields]
        missing=[j for j,v in enumerate(x) if v is None or abs(v)>1e5]
        if missing:
            for j in missing: predictions[m]['missing_by_feature'][JFEATURES[j]]+=1
            continue
        predictions[m]['complete_features']+=1
        if not model: continue
        p=predict(model,x);predictions[m]['scored']+=1
        predictions[m]['above_60pct']+=int(p>=.6)
        hits=support_indices(model,x)
        ood=bool(hits)
        predictions[m]['outside_support']+=int(ood)
        for j in hits: predictions[m]['outside_by_feature'][JFEATURES[j]]+=1
        policy=(entry.get('payoff_validation') or {}).get('development_policy') or {}
        threshold=num(policy.get('probability_threshold'))
        if threshold is not None:
            predictions[m]['payoff_policy_scored']+=1
            predictions[m]['payoff_buffer_candidates']+=int(p>=threshold and not ood)
    if any(p['scored']>=10 and p['outside_support']*2>=p['scored'] for p in predictions.values()):
        alerts.append('FEATURE_SUPPORT_DRIFT')
    signals={m:{k:((d.get('edge_admission') or {}).get(m) or {}).get(k)
                for k in ('positive','planned','strict_pass','research_pass','total_pass')} for m in predictions}
    result={'version':VERSION,'mode':'READ_ONLY_ADVISOR','asof':iso(now),
            'model_id':ai.get('model_id'),'trained_models':ai.get('trained_models',0),
            'fitted_model_version':ai.get('version'),'model_storage':ai.get('storage_mode'),'model_age_hours':round(age_hours,2) if age_hours is not None else None,
            'summary_storage_allowed':small_research_allowed(disk),
            'signals':signals,'predictions':predictions,'alerts':alerts,
            'pnl_reconciliation':{'state':pnl_state,
                **{k:pnl_meta.get(k) for k in ('asof','reason','incomplete_rows','report_incomplete_rows',
                    'history_rows_omitted','positions_status','open_unverified_rows')}},
            'knowledge':knowledge_metadata(),'recommendations':recommendations(alerts),
            'disk_remaining_mb':disk.get('remaining_mb'),'order_authority':False,
            'working_set_headroom_mb':round(mem['cgroup_working_set_headroom_bytes']/1048576,1)
            if mem.get('cgroup_working_set_headroom_bytes') is not None else None}
    if small_research_allowed(disk):
        from prospective_ai import update
        try:
            prospective=update(root,status,ai,now)
            # The trial has its own frozen models, independent of rolling fit.
            result['prospective']=prospective
        except (OSError,ValueError,TypeError,KeyError,OverflowError) as exc:
            result['prospective']={'state':'DEFERRED','error_type':type(exc).__name__}
        if disk.get('telemetry_allowed') is True:
            from research_archive import archive_json
            archive_json(root,'supervisor',SUPERVISOR,result)
            write_summary(root/SUPERVISOR,result)
        elif not (root/SUPERVISOR).exists():
            write_summary(root/SUPERVISOR,result)
    return result
