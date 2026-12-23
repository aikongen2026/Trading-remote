"""Paired research scenarios, never order execution or portfolio P/L."""
import math
import statistics
from collections import defaultdict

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

def _paired_net(rows):
    """Direct AI-minus-control payoff on each identical opportunity.

    Abstention is zero; shared selections cancel. Extra cost applies to each
    selected arm, not to abstentions. Equal-weight UTC days expose busy-day
    dominance; these are descriptive checks, not independent-sample inference.
    """
    daily=defaultdict(list)
    for r in rows:
        selected_difference=int(r['ai'])-int(r['base'])
        daily[int(r['t']//86400)].append((
            selected_difference*r['net'],
            selected_difference*(r['net']-25),
            (r['net']-25) if r['ai'] else 0.))
    by_day=[tuple(statistics.mean(v[i] for v in values) for i in range(3))
            for _,values in sorted(daily.items())]
    pairs=[v for values in daily.values() for v in values]
    return {
        'mean_delta_bps':statistics.mean(v[0] for v in pairs) if pairs else None,
        'mean_delta_stress_25bp':statistics.mean(v[1] for v in pairs) if pairs else None,
        'equal_day_mean_delta_bps':statistics.mean(v[0] for v in by_day) if by_day else None,
        'equal_day_mean_delta_stress_25bp':statistics.mean(v[1] for v in by_day) if by_day else None,
        'equal_day_ai_stress_25bp':statistics.mean(v[2] for v in by_day) if by_day else None,
        'worst_day_mean_delta_bps':min(v[0] for v in by_day) if by_day else None,
        'positive_days':sum(v[0]>0 for v in by_day),
        'disagreements':sum(r['ai']!=r['base'] for r in rows)}


def compare(rows):
    """Same reference outcome, fixed policies and matched coverage.
    No compounding, position sizing, actual fills or causality claim.
    """
    out={'mode':'PAIRED_REFERENCE_MARKS','threshold':THRESHOLD,
         'auto_promotion':False,'order_authority':False,'comparisons':{},
         'note':'Recorded historical action and positive estimated EV are different baselines. Neither is a full portfolio replay. Fixed 60m reference mark, not a target/stop exit or actual fill.'}
    out['paired_net_note']='AI minus baseline on identical opportunities; abstention is zero. Equal UTC-day weighting guards busy-day dominance, not statistical significance or portfolio risk.'
    normalized=[]
    for r in rows:
        if not isinstance(r,dict):
            continue
        net,p,t=(finite(r.get(k)) for k in ('net','p','t'))
        if net is not None and p is not None and t is not None and 0<=p<=1:
            normalized.append({**r,'net':net,'p':p,'t':t})
    for name in ('recorded_buy','positive_ev'):
        paired=[{**r,'ai':r['p']>=THRESHOLD,'base':r[name]} for r in normalized
                if isinstance(r.get(name),bool)]
        a,b=stats_for(paired,'ai'),stats_for(paired,'base')
        days=len({int(r['t']//86400) for r in paired})
        ready=len(paired)>=60 and days>=5 and min(a['selected'],b['selected'])>=30
        net_pair=_paired_net(paired)
        delta=net_pair['mean_delta_bps']
        stress=net_pair['mean_delta_stress_25bp']
        robust=(ready and delta>0 and stress>0 and
                net_pair['equal_day_mean_delta_bps']>0 and
                net_pair['equal_day_mean_delta_stress_25bp']>0 and
                net_pair['equal_day_ai_stress_25bp']>0 and
                sum((r['net']-25) for r in paired if r['ai'])>0)
        out['comparisons'][name]={'common_labeled':len(paired),'days':days,'ai':a,'baseline':b,
           'ai_only':sum(r['ai'] and not r['base'] for r in paired),
           'baseline_only':sum(r['base'] and not r['ai'] for r in paired),
           'delta_per_opportunity_bps':round(delta,3) if delta is not None else None,
           'delta_stress_25bp':round(stress,3) if stress is not None else None,
           'paired_net':{k:round(v,3) if isinstance(v,float) else v for k,v in net_pair.items()},
           'state':('EXPLORATORY_ADVANTAGE' if robust else 'NO_ROBUST_ADVANTAGE') if ready else 'INSUFFICIENT_MATCHED_EVIDENCE'}
    return out

def historic(hold,probabilities):
    if len(hold)!=len(probabilities):
        raise ValueError('hold and probabilities must have the same length')
    rows=[]
    for r,p in zip(hold,probabilities):
        meta=r[3]
        if not isinstance(meta,dict): continue
        ev=finite(meta.get('ev'))
        rows.append({'t':r[0],'net':r[2],'p':p,'recorded_buy':recorded_buy(meta.get('action')),
                     'positive_ev':ev>0 if ev is not None else None})
    return compare(rows)
