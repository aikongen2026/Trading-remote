"""Predeclared, causal V7 signal variables; research only.

Five-minute OHLCV proxies are not proprietary Trade Ideas algorithms.
A clock-adjusted volume ratio compares one traded bucket to the same
exchange-local clock bucket on at least three earlier dates. Missing
context has an explicit support flag and neutral feature value.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import math
import statistics

SIGNAL_SCHEMA='v7_advanced_signals_v1'
SIGNAL_FEATURES=('momentum_acceleration_bps','volume_acceleration_ratio',
    'nr7_5m','range_contraction_ratio','window_high_age_min',
    'breakout_distance_bps','same_clock_rvol_5m','clock_rvol_supported',
    'relative_strength_60m_bps','relative_strength_supported')


def _valid(rows,at):
    if rows is None or len(rows)!=13:
        return False
    return all(b['t']==at-(13-i)*300 and
               all(math.isfinite(b[k]) for k in ('o','h','l','c','v')) and
               0<b['l']<=min(b['o'],b['c'])<=max(b['o'],b['c'])<=b['h']
               and b['v']>0 for i,b in enumerate(rows))


def same_clock_times(t,market):
    zone=ZoneInfo('America/New_York') if market=='STOCK' else timezone.utc
    local=datetime.fromtimestamp(t,zone)
    return tuple(int((local-timedelta(days=d)).timestamp()) for d in range(1,8))


def same_clock_rvol(last,market,history):
    values=[]
    for prev in same_clock_times(last['t'],market):
        bar=history.get(prev)
        if (bar is not None and bar.get('t')==prev
                and 0<bar['v']<float('inf')):
            values.append(bar['v'])
    if len(values)<3:
        return 1.,0.
    return min(20.,last['v']/statistics.mean(values)),1.


def signal_features(rows,at,market,*,history=None,benchmark=None):
    if market not in ('STOCK','CRYPTO') or not _valid(rows,at):
        return None
    c=[b['c'] for b in rows];v=[b['v'] for b in rows]
    ranges=[(b['h']-b['l'])/b['c']*10000 for b in rows]
    accel=((c[-1]/c[-2]-1)-(c[-2]/c[-3]-1))*10000
    volacc=min(20.,sum(v[-3:])/sum(v[-6:-3]))
    absolute_ranges=[b['h']-b['l'] for b in rows[-7:]]
    nr7=float(absolute_ranges[-1]<min(absolute_ranges[:-1]))
    contraction=min(20.,sum(ranges[-3:])/max(sum(ranges[-6:-3]),1e-9))
    high=max(b['h'] for b in rows)
    age=next(i*5 for i,b in enumerate(reversed(rows)) if b['h']==high)
    breakout=(c[-1]/max(b['h'] for b in rows[-7:-1])-1)*10000
    rv,rsupport=same_clock_rvol(rows[-1],market,history or {})
    rel=0.;support=0.
    if _valid(benchmark,at):
        rel=((c[-1]/c[0]-1)-(benchmark[-1]['c']/benchmark[0]['c']-1))*10000
        support=1.
    out=[accel,volacc,nr7,contraction,float(age),breakout,rv,rsupport,rel,support]
    return out if all(math.isfinite(x) and abs(x)<=1e5 for x in out) else None


def add_pair(sink,kind,row,past,market,history=None,benchmark=None):
    if sink is None:
        return
    t,x,net,label=row
    extra=signal_features(past,t,market,history=history,benchmark=benchmark)
    if extra is not None:
        sink[kind].append((t,x+extra,net,label))


def paired_comparison(base,expanded,features,target,*,baseline=None):
    from trading_intelligence_v6 import fit
    result={'schema':SIGNAL_SCHEMA,'state':'INSUFFICIENT_COMMON_EVIDENCE',
            'common_samples':0,'order_authority':False,'auto_promotion':False}
    # Do not let a changed sample, label or chronological order masquerade
    # as improved feature quality. Never select the winner on this holdout.
    if len(base)!=len(expanded) or any(
            (a[0],a[2],a[3])!=(b[0],b[2],b[3]) or
            a[1]!=b[1][:len(features)] or len(b[1])!=len(features)+len(SIGNAL_FEATURES)
            for a,b in zip(base,expanded)):
        result['state']='PAIR_MISMATCH'
        return result
    result['common_samples']=len(base)
    if not base:
        return result
    result['clock_rvol_supported']=sum(int(b[1][-3]) for b in expanded)
    result['relative_strength_supported']=sum(int(b[1][-1]) for b in expanded)
    old=baseline if baseline is not None else fit(base,features,target)
    if old.get('state')!='TRAINED_SHADOW':
        return result
    new=fit(expanded,tuple(features)+SIGNAL_FEATURES,target)
    keys=('state','samples','development','holdout','split_utc','brier',
          'baseline_brier','beats_baseline','high_score_count',
          'high_score_mean_net_mark_bps','high_score_cost_stress_bps')
    result.update(state='EXPLORATORY_PAIRED_HOLDOUT',
                  baseline={k:old[k] for k in keys if k in old},
                  advanced={k:new[k] for k in keys if k in new})
    if old.get('brier') is not None and new.get('brier') is not None:
        result['brier_delta']=round(new['brier']-old['brier'],6)
    return result
