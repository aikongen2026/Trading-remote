"""Fixed causal multistrategy comparison in the integrated V7 trainer.

No order interface, parameter optimization, network request or independent
scheduler. These are historical reference-price scenarios on a common
unchanged hypothetical plan, NOT strategy-specific executions or P/L.
The predeclared V7 formal trial and every operational admission remain intact.
"""
from bisect import bisect_right
from collections import Counter, defaultdict
import math
import statistics
import time

from paper_research import aggregate, atr_adx, clean_bars, hour_context_ready, setup, timestamp
from v7_historical_replay import entry_inputs, COST, GRID, HOLD
from v7_plan_learning import path_label, stock_session_path

SCHEMA = 'v7_multistrategy_shared_plan_v2'
FRICTION_SCHEMA = 'crypto_sma_stressed_cost_v1'
COVERAGE_KEYS = ('minute_bars','positive_5m_buckets','positive_hour_buckets',
                 'zero_volume_minutes','conflicting_minutes','eligible_slots','omitted_by_cap')
POLICIES = ('sma_reference', 'trend_pullback', 'donchian_breakout',
            'range_reversion', 'adaptive_regime', 'cash')
HOLD_MINUTES = HOLD
GRID_SECONDS = GRID
LOOKBACK_DAYS = 14
HOLDOUT_DAYS = 4
STRESS_BPS = 25.
MAX_SYMBOL_WINDOWS = 24
MAX_SECONDS_PER_MARKET = 4.
NOTE = ('Retrospective fixed-rule comparison, shared hypothetical 60m plan, '
        '12bp stock/64bp crypto cost assumptions and +25bp stress. '
        'No recorded fills, no verified calendar/corporate-action history, '
        'no independent frozen validation or order authority.')


def decisions(past, hourly, market):
    """Three-valued votes: True, False, or None for unsupported inputs."""
    votes = dict.fromkeys(POLICIES)
    if market not in COST or len(past) < 32:
        return votes, 'UNKNOWN_INPUT'
    last = past[-1]['end']
    if any(b['end'] != b['t']+300 or b['v'] <= 0
           for b in past) or any(b['t']-a['t'] != 300 for a,b in zip(past,past[1:])):
        return votes, 'UNKNOWN_INPUT'
    atr, adx = atr_adx(past)
    if not atr or adx is None or not math.isfinite(adx):
        return votes, 'UNKNOWN_INPUT'
    # No future hourly observations even when called outside the replay.
    hours = [b for b in hourly if b['end'] <= last]
    ready = hour_context_ready(hours, market)
    votes['cash'] = False
    for policy in POLICIES[:4]:
        if policy in ('trend_pullback','donchian_breakout') and not ready:
            continue
        votes[policy] = setup(past, hours, policy, market=market) is not None
    # Fixed routing, not optimized on a holdout. A missing trend filter is
    # unknown rather than a fabricated no-trade or a fallback to range.
    if adx < 20:
        route = 'range_reversion'
    elif not ready:
        return votes, 'UNKNOWN_HOURLY'
    else:
        route = 'donchian_breakout' if votes['donchian_breakout'] else 'trend_pullback'
    votes['adaptive_regime'] = votes[route]
    return votes, route


def unique_crypto_minutes(bars, now, guard):
    """Do not silently choose one of two different valid minute revisions."""
    seen = {}
    conflicts = set()
    lower = now-LOOKBACK_DAYS*86400
    for i, raw in enumerate(bars):
        if i % 1024 == 0 and not guard():
            return None, len(conflicts)
        if not isinstance(raw, dict):
            continue
        try:
            at = timestamp(raw.get('t', raw.get('timestamp')))
        except (ValueError, TypeError, OverflowError):
            continue
        if not math.isfinite(at) or at < lower or at+60 > now or at%60:
            continue
        if at not in seen:
            seen[at] = raw
            continue
        old = clean_bars([seen[at]],now,limit=1)
        new = clean_bars([raw],now,limit=1)
        if old and new and old[0] != new[0]:
            conflicts.add(at)
        elif new and not old:
            seen[at] = raw
    clean = clean_bars((raw for at,raw in seen.items() if at not in conflicts),
                       now,limit=LOOKBACK_DAYS*1440)
    return clean, len(conflicts)


def friction_vote(reference, entry):
    """Fixed challenger only: historical hourly variation is not expected profit."""
    if reference is False:
        return {'vote':False,'reason':'reference_not_selected'}
    if reference is not True or entry is None:
        return {'vote':None,'reason':'unknown_input'}
    x,g,cost = entry
    vol=x[3]
    hurdle=cost+STRESS_BPS
    target=g.get('tp',0.)*10000
    if not all(math.isfinite(v) and v>=0 for v in (vol,hurdle,target)):
        return {'vote':None,'reason':'unknown_input'}
    if vol < hurdle:
        return {'vote':False,'reason':'below_stressed_cost'}
    if target <= hurdle:
        return {'vote':False,'reason':'target_below_stressed_cost'}
    return {'vote':True,'reason':'eligible'}


def evaluate_series(bars, market, now, *, cap=MAX_SYMBOL_WINDOWS, guard=lambda:True):
    """Use completed input windows, fixed UTC grid and common calendar split.

    Choose grid slots on past coverage alone. Missing future paths remain
    missing. An identical plan and cost are applied to all selected policies,
    isolating selection quality rather than comparing different exits.
    """
    meta = {'slots_planned':0,'slots_read':0,'partial':False,'market':market,
            'coverage':dict.fromkeys(COVERAGE_KEYS,0)}
    if market not in COST:
        raise ValueError('multistrategy_market')
    if not guard():
        meta['partial'] = True
        return [], meta
    cap = max(0,min(MAX_SYMBOL_WINDOWS,int(cap)))
    if not cap:
        return [], meta
    if market=='CRYPTO':
        clean, conflicts = unique_crypto_minutes(bars,now,guard)
        meta['coverage']['conflicting_minutes']=conflicts
        if clean is None:
            meta['partial']=True
            return [],meta
    else:
        clean = clean_bars(bars,now,limit=14*1440)
    clean = [b for b in clean if b['t'] >= now-LOOKBACK_DAYS*86400]
    five = [b for b in aggregate(clean,5) if b['v']>0]
    hourly = [b for b in aggregate(clean,60) if b['v']>0]
    meta['coverage'].update(minute_bars=len(clean),positive_5m_buckets=len(five),
          positive_hour_buckets=len(hourly),zero_volume_minutes=sum(b['v']==0 for b in clean))
    hour_ends = [b['end'] for b in hourly]
    by_time = {b['t']:b for b in five}
    split = now-HOLDOUT_DAYS*86400
    slots=[]; run=0; previous=None
    for i,b in enumerate(five):
        at=b['end']
        run=run+1 if previous is not None and b['t']==previous+300 else 1
        previous=b['t']
        if (run<32 or at%GRID_SECONDS or at+HOLD_MINUTES*60>now or
                at<split<at+HOLD_MINUTES*60):
            continue
        if market=='STOCK' and not stock_session_path(at-32*300,at, HOLD_MINUTES):
            continue
        slots.append((i,min(run,90)))
    meta['coverage']['eligible_slots']=len(slots)
    meta['coverage']['omitted_by_cap']=max(0,len(slots)-cap)
    if len(slots)>cap:
        slots=slots[:1] if cap==1 else [slots[round(i*(len(slots)-1)/(cap-1))] for i in range(cap)]
    meta['slots_planned']=len(slots)
    if not guard():
        meta['partial']=True
        return [],meta
    rows=[]
    for i,n in slots:
        if not guard():
            break
        past=five[i-n+1:i+1]
        at=past[-1]['end']
        end=bisect_right(hour_ends,at)
        votes,route=decisions(past,hourly[max(0,end-90):end],market)
        net=None
        selected=any(v is True for v in votes.values())
        entry=entry_inputs(past[-13:],market) if selected else None
        if entry is not None:
            _,geometry,cost=entry
            future=[by_time.get(at+j*300) for j in range(HOLD_MINUTES//5)]
            if all(b is not None for b in future):
                label=path_label(future,at,geometry,cost,bar_seconds=300)
                if label is not None:
                    net=label['net_bps']
        row={'at':at,'period':'development' if at<split else 'holdout',
             'votes':votes,'route':route,'net_bps':net}
        if market=='CRYPTO':
            row['crypto_friction']=friction_vote(votes['sma_reference'],entry)
        rows.append(row)
    meta['slots_read']=len(rows)
    meta['partial']=len(rows)!=len(slots)
    return rows,meta


def friction_summary(rows):
    def mean(values):
        return round(statistics.mean(values),6) if values else None
    periods={}
    for period in ('development','holdout'):
        group=[r for r in rows if r['period']==period and 'crypto_friction' in r]
        selected=[r for r in group if r['crypto_friction']['vote'] is True]
        nets=[r['net_bps'] for r in selected if r['net_bps'] is not None]
        paired=defaultdict(list)
        for r in group:
            a=r['crypto_friction']['vote']
            b=r['votes'].get('sma_reference')
            n=r['net_bps']
            if a is None or b is None or ((a or b) and n is None):
                continue
            paired[r['at']].append(((int(a)-int(b))*(n or 0.),
                                    (int(a)-int(b))*((n or 0.)-STRESS_BPS)))
        periods[period]={'windows':len(group),'selected':len(selected),'measured':len(nets),
            'screened_out':sum(r['votes'].get('sma_reference') is True and
                               r['crypto_friction']['vote'] is False for r in group),
            'unknown_inputs':sum(r['crypto_friction']['vote'] is None for r in group),
            'missing_outcomes':len(selected)-len(nets),
            'mean_selected_net_bps':mean(nets),
            'stress_selected_mean_bps':mean([v-STRESS_BPS for v in nets]),
            'positive_count':sum(v>0 for v in nets),
            'reasons':dict(Counter(r['crypto_friction']['reason'] for r in group)),
            'common_slots':len(paired),'common_windows':sum(map(len,paired.values())),
            'equal_slot_delta_bps':mean([statistics.mean(v[0] for v in p) for p in paired.values()]),
            'stress_equal_slot_delta_bps':mean([statistics.mean(v[1] for v in p) for p in paired.values()])}
    return {'schema':FRICTION_SCHEMA,'periods':periods,
            'note':'Fixed SMA challenger uses past hourly variation and target above 64+25bp assumed friction. Not a return forecast or executable fills.',
            'activation_ready':False,'order_authority':False,'auto_promotion':False}


def summarize(rows, meta):
    def mean(values):
        return round(statistics.mean(values),6) if values else None
    def value(row,policy):
        vote=row['votes'].get(policy)
        if vote is None:
            return None
        return row['net_bps'] if vote else 0.
    def paired(group):
        slots=defaultdict(list)
        for row in group:
            a=value(row,'adaptive_regime')
            b=value(row,'sma_reference')
            if a is not None and b is not None:
                slots[row['at']].append(a-b)
        return {'common_slots':len(slots),'common_windows':sum(map(len,slots.values())),
                'equal_slot_delta_bps':mean([statistics.mean(v) for v in slots.values()])}
    periods={}
    for period in ('development','holdout'):
        group=[r for r in rows if r['period']==period]
        policies={}
        for policy in POLICIES:
            selected=[r for r in group if r['votes'].get(policy) is True]
            measured=[r for r in selected if r['net_bps'] is not None]
            nets=[r['net_bps'] for r in measured]
            policies[policy]={'selected':len(selected),'measured':len(measured),
                'unknown_inputs':sum(r['votes'].get(policy) is None for r in group),
                'missing_outcomes':len(selected)-len(measured),
                'mean_selected_net_bps':mean(nets),
                'stress_selected_mean_bps':mean([n-STRESS_BPS for n in nets]),
                'median_selected_net_bps':round(statistics.median(nets),6) if nets else None,
                'positive_count':sum(n>0 for n in nets),
                'distinct_selected_days':len({int(r['at'])//86400 for r in measured})}
        periods[period]={'windows':len(group),'policies':policies,
                         'routes':dict(Counter(r['route'] for r in group)),
                         'adaptive_vs_sma':paired(group)}
    report={**meta,'schema':SCHEMA,'state':'EVALUATED_RESEARCH_ONLY' if any(
                r['net_bps'] is not None for r in rows) else 'INSUFFICIENT_EVIDENCE',
            'periods':periods,'lookback_days':LOOKBACK_DAYS,'holdout_days':HOLDOUT_DAYS,
            'hold_minutes':HOLD_MINUTES,'grid_seconds':GRID_SECONDS,
            'stress_extra_cost_bps':STRESS_BPS,'note':NOTE,
            'activation_ready':False,'order_authority':False,'auto_promotion':False}
    if meta.get('market')=='CRYPTO' or any('crypto_friction' in r for r in rows):
        report['crypto_friction_challenger']=friction_summary(rows)
    return report


class Collector:
    """Bound optional computation; reuse each symbol's already loaded bars."""
    def __init__(self,market,now,expected):
        self.market=market;self.now=now;self.expected=expected
        self.remaining=MAX_SECONDS_PER_MARKET
        self.rows=[];self.counts=Counter();self.partial=False
        self.coverage=Counter(dict.fromkeys(COVERAGE_KEYS,0))

    def add(self,bars,guard):
        if self.remaining<=0 or not guard():
            self.partial=True
            return
        started=time.monotonic()
        deadline=started+self.remaining
        rows,meta=evaluate_series(bars,self.market,self.now,
                    guard=lambda:time.monotonic()<deadline and guard())
        self.remaining-=time.monotonic()-started
        self.rows.extend(rows)
        self.counts['symbols_read']+=1
        self.counts['symbols_with_windows']+=bool(rows)
        self.counts['slots_planned']+=meta['slots_planned']
        self.counts['slots_read']+=meta['slots_read']
        self.coverage.update(meta['coverage'])
        self.partial |= meta['partial']

    def report(self):
        return summarize(self.rows,{**dict(self.counts),'market':self.market,
              'coverage':dict(self.coverage),
              'source':'existing_IEX_minute_archive' if self.market=='STOCK' else 'existing_crypto_candle_cache',
              'cost_assumption_bps':COST[self.market],'symbols_expected':self.expected,
              'partial':self.partial or self.counts['symbols_read']<self.expected,
              'time_budget_sec':MAX_SECONDS_PER_MARKET})
