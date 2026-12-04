"""Paired research scenarios, never order execution or portfolio P/L."""
import math
import statistics
from collections import Counter

THRESHOLD=.60

def finite(v):
    try:
        if isinstance(v,bool) or v is None: return None
        n=float(v)
        return n if math.isfinite(n) else None
    except (TypeError,ValueError,OverflowError): return None

def recorded_buy(action):
    """Recognize actual snapshot action, not a fill or a fresh replay."""
    s=str(action or '').upper().strip()
    if s.startswith('BUY '): return True
    if s in ('BUY','BUY_SENT'): return True
    if s.startswith(('WAIT','QUOTE_','RISK_','STORAGE_','RENDER_','CORPORATE_',
                     'COOLDOWN','LOSS_','GROUP_LOSS_','OPEN_ORDER','SELL','EXIT','HOLD',
                     'SKIP','NO_SIGNAL','MARKET_CLOSED')) or s in ('NONE','OBSERVE'):
        return False
    return None

def stats_for(rows,key):
    selected=[r['net'] for r in rows if r[key]]
    n=len(selected)
    return {'selected':n,'days':len({int(r['t']//86400) for r in rows if r[key]}),
            'mean_net_mark_bps':round(statistics.mean(selected),3) if n else None,
            'median_net_mark_bps':round(statistics.median(selected),3) if n else None,
            'positive_pct':round(100*sum(v>0 for v in selected)/n,1) if n else None,
            'worst_bps':round(min(selected),3) if n else None,
            'mean_per_opportunity_bps':round(sum(selected)/len(rows),3) if rows else None,
            'mean_per_opportunity_extra_25bp':round((sum(selected)-25*n)/len(rows),3) if rows else None}

def compare(rows):
    """Same reference outcome, fixed policies and matched coverage.
    No compounding, position sizing, actual fills or causality claim.
    """
    out={'mode':'PAIRED_REFERENCE_MARKS','threshold':THRESHOLD,
         'auto_promotion':False,'order_authority':False,'comparisons':{},
         'note':'Recorded historical action and positive estimated EV are different baselines. Neither is a full portfolio replay. Fixed 60m reference mark, not a target/stop exit or actual fill.'}
    for name in ('recorded_buy','positive_ev'):
        common=[r for r in rows if isinstance(r.get(name),bool) and
                finite(r.get('net')) is not None and finite(r.get('p')) is not None and
                finite(r.get('t')) is not None and 0<=r['p']<=1]
        paired=[{**r,'ai':r['p']>=THRESHOLD,'base':r[name]} for r in common]
        a,b=stats_for(paired,'ai'),stats_for(paired,'base')
        days=len({int(r['t']//86400) for r in paired})
        ready=len(paired)>=60 and days>=5 and min(a['selected'],b['selected'])>=30
        delta=(a['mean_per_opportunity_bps']-b['mean_per_opportunity_bps']) if paired else None
        stress=(a['mean_per_opportunity_extra_25bp']-b['mean_per_opportunity_extra_25bp']) if paired else None
        out['comparisons'][name]={'common_labeled':len(paired),'days':days,'ai':a,'baseline':b,
           'ai_only':sum(r['ai'] and not r['base'] for r in paired),
           'baseline_only':sum(r['base'] and not r['ai'] for r in paired),
           'delta_per_opportunity_bps':round(delta,3) if delta is not None else None,
           'delta_stress_25bp':round(stress,3) if stress is not None else None,
           'state':('EXPLORATORY_ADVANTAGE' if delta>0 and stress>0 and a['mean_per_opportunity_extra_25bp']>0 else 'NO_ROBUST_ADVANTAGE') if ready else 'INSUFFICIENT_MATCHED_EVIDENCE'}
    return out

def historic(hold,probabilities):
    rows=[]
    for r,p in zip(hold,probabilities):
        meta=r[3]
        if not isinstance(meta,dict): continue
        ev=finite(meta.get('ev'))
        rows.append({'t':r[0],'net':r[2],'p':p,'recorded_buy':recorded_buy(meta.get('action')),
                     'positive_ev':ev>0 if ev is not None else None})
    return compare(rows)
