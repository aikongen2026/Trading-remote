"""V7 decision-compatible historical price scenarios. No order interface.

Match the current entry policy before looking at outcomes, retain explicit
missing data, and replay recorded protection geometry. Historical bars are
price scenarios, not executable quotes, actual fills, or independent proof
of a profitable strategy. No automatic promotion.
"""
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from contextlib import closing
from zoneinfo import ZoneInfo
import json
import math
import sqlite3
import time

SCHEMA = 'v7_recorded_plan_payoff_v1'
MAX_MINUTES = 60
MAX_RECORDS = 2048
SAMPLING_PLAN = 'balanced_market_action_v1'
MAX_CONTEXT = 16384
STOCK_FEATURES = ('technical','mtf','relative','spread_bps','estimated_cost_bps')
CRYPTO_FEATURES = ('technical','mtf','spread_bps','estimated_cost_bps')
PLAN_FEATURES = ('take_profit_bps','stop_loss_bps','trail_activate_bps',
                 'trail_stop_bps','hold_minutes')
EXIT_FEATURES = ('entry_distance_bps','peak_distance_bps','remaining_minutes')


def number(x):
    if x is None or isinstance(x, bool):
        return None
    try:
        n = float(x)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def limits(control):
    """Snapshot existing control limits; never write or widen them."""
    keys = {'max_spread_bps':8., 'max_spread_usd':.10,
            'crypto_max_spread_bps':25.}
    out = {}
    for key, default in keys.items():
        v = number(control.get(key, default))
        if v is None or v < 0:
            return None
        out[key] = v
    return out


def entry_eligible(market, price, spread, policy):
    price, spread = number(price), number(spread)
    if not policy or price is None or price <= 0 or spread is None or spread < 0:
        return False
    if market == 'STOCK':
        bps, usd = policy['max_spread_bps'], policy['max_spread_usd']
        return (not bps or spread <= bps) and (not usd or price*spread/10000 <= usd+1e-12)
    if market == 'CRYPTO':
        bps = policy['crypto_max_spread_bps']
        return not bps or spread <= bps
    return False


def geometry(market, context, tp, sl):
    """Do not substitute forecast horizon or unrecorded protection settings."""
    if not isinstance(context, dict) or market not in ('STOCK','CRYPTO'):
        return None
    feeds = ('iex','iex') if market == 'STOCK' else ('alpaca_crypto_us','crypto')
    if (context.get('bar_timeframe') != '1Min' or
            (context.get('quote_feed'), context.get('bar_feed')) != feeds):
        return None
    hold = number(context.get('configured_hold_limit_sec'))
    tp, sl, ta, ts = (number(x) for x in (tp, sl, context.get('trail_activate_pct'),
                                          context.get('trail_stop_pct')))
    if (hold is None or hold%60 or not 60 <= hold <= MAX_MINUTES*60 or
            tp is None or sl is None or not 0 < tp <= 1 or not 0 < sl < 1 or
            ta is None or ts is None or not 0 <= ta <= 1 or not 0 <= ts < 1):
        return None
    return dict(minutes=int(hold//60), tp=tp, sl=sl, trail_activate=ta, trail_stop=ts)


# These four reviewed revisions recorded hold duration and feed origin, and
# have byte-identical ProfitEngine code (blob c4d7ff3766913338e39a376e4e8d8a1a4a6a0e7a).
# Earlier revisions did not record equivalent provenance. Do not extend this
# allowlist based on date or use the current control file as historical truth.
HISTORICAL_PLAN_VERSIONS=frozenset('4.20.1+'+rev for rev in
                                 ('8951e89','9839249','155d029','aba730d'))


def historical_entry_geometry(market,context,tp,sl,version):
    """Recover a uniquely determined six-decimal planned trailing geometry.

    Only for flat historical entry snapshots, never a held or actual executed
    position. The known code computed protection from unrounded TP/SL.
    Evaluate outward bounds on both inputs; if either rounded output varies,
    do not infer a value. All other fields must already have been recorded.
    """
    if (version not in HISTORICAL_PLAN_VERSIONS or not isinstance(context,dict)
            or market not in ('STOCK','CRYPTO')
            or context.get('probability_model')!='directional_calibration_with_unvalidated_barrier_prior'
            or context.get('trail_activate_pct') is not None or context.get('trail_stop_pct') is not None):
        return None
    dbg=context.get('debug')
    if not isinstance(dbg,dict) or any(k in dbg for k in ('active_tp_pct','active_sl_pct')):
        return None
    tp,sl=number(tp),number(sl)
    if (tp is None or sl is None or not 0<tp<=1 or not 0<sl<1
            or round(tp,6)!=tp or round(sl,6)!=sl
            or number(dbg.get('dynamic_tp_pct'))!=tp or number(dbg.get('dynamic_sl_pct'))!=sl):
        return None
    def trail(t,s):
        # Historical clamp is max(lo,min(hi,value)), monotone in both inputs.
        return (round(max(s*.65,min(t*.85,t*.55)),6),
                round(max(.0015 if market=='STOCK' else .0035,min(s,s*.70)),6))
    lo=trail(math.nextafter(tp-.0000005,-math.inf),math.nextafter(sl-.0000005,-math.inf))
    hi=trail(math.nextafter(tp+.0000005,math.inf),math.nextafter(sl+.0000005,math.inf))
    if lo!=hi:
        return None
    return geometry(market,{**context,'trail_activate_pct':lo[0],'trail_stop_pct':lo[1]},tp,sl)


def stock_session_path(t, start, minutes):
    """Shared standard-session constraint; absent early-close bars stay missing."""
    zone=ZoneInfo('America/New_York')
    decision=datetime.fromtimestamp(t,zone)
    end=datetime.fromtimestamp(start+minutes*60,zone)
    return (decision.weekday()<5 and decision.date()==end.date()
            and decision.hour*60+decision.minute>=570
            and end.hour*60+end.minute<=960
            and not (end.hour==16 and end.minute==0 and end.second!=0))


def path_label(bars, start, g, cost, *, held=None, bar_seconds=60):
    """Replay complete later minute bars, adverse ordering for ambiguity.

    Entry is the next minute open; stop gaps use the adverse open. A trailing
    stop can use the prior peak or a potentially reached same-bar peak, never
    a later bar. Held-position labels compare selling at the next open to
    continuing the recorded plan. Both hypothetical exits use an equal cost
    assumption; they are not realized P/L or an entry target.
    """
    cost = number(cost)
    if not g or cost is None or not 0 <= cost <= 2000:
        return None
    minutes = g['minutes'] if held is None else held.get('minutes')
    if type(bar_seconds) is not int or bar_seconds not in (60,300):
        return None
    step_minutes=bar_seconds//60
    if (type(minutes) is not int or not 1 <= minutes <= g['minutes']
            or minutes%step_minutes):
        return None
    n=minutes//step_minutes
    if len(bars)!=n:
        return None
    clean = []
    for i,b in enumerate(bars):
        if not isinstance(b,dict) or b.get('t') != start+i*bar_seconds:
            return None
        v = [number(b.get(k)) for k in ('o','h','l','c','v')]
        if any(x is None for x in v):
            return None
        o,h,l,c,volume = v
        if not 0 < l <= min(o,c) <= max(o,c) <= h or volume <= 0:
            return None
        clean.append((o,h,l,c))
    first = clean[0][0]
    entry = first if held is None else number(held.get('avg_entry'))
    peak = first if held is None else number(held.get('peak'))
    if entry is None or entry <= 0 or peak is None or peak < entry:
        return None
    hard = entry*(1-g['sl'])
    target = entry*(1+g['tp'])
    kind, price, end = 'TIMEOUT', clean[-1][3], n
    for i,(o,h,l,c) in enumerate(clean):
        # An already active higher sell stop must be crossed before a
        # lower stop. A gap through either executes at the opening price.
        activation=entry*(1+g['trail_activate'])
        trailing=g['trail_activate']>0 and g['trail_stop']>0
        old_trail=peak*(1-g['trail_stop']) if trailing and peak>=activation else None
        active_stop=max(hard,old_trail) if old_trail is not None else hard
        active_kind='TRAIL' if old_trail is not None and old_trail>hard else 'STOP'
        if o<=active_stop:
            kind,price,end=active_kind,o,i+1
            break
        if o>=target:
            kind,price,end='TARGET',target,i+1
            break
        # The open is observed before the ambiguous intrabar high and low.
        # It can raise or activate a trail which is already in force when
        # the subsequent downward path crosses its threshold.
        peak=max(peak,o)
        old_trail=peak*(1-g['trail_stop']) if trailing and peak>=activation else None
        active_stop=max(hard,old_trail) if old_trail is not None else hard
        active_kind='TRAIL' if old_trail is not None and old_trail>hard else 'STOP'
        if l<=active_stop:
            kind,price,end=active_kind,active_stop,i+1
            break
        # The current high can activate a trail before a later low, but
        # a peak beyond an already-hit target cannot be used for that exit.
        possible_peak=max(peak,min(h,math.nextafter(target,0.)))
        if (trailing and
                possible_peak>=activation and l<=possible_peak*(1-g['trail_stop'])):
            trail_floor=max(peak,activation)*(1-g['trail_stop'])
            kind,price,end='TRAIL',max(l,trail_floor),i+1
            break
        if h >= target:
            kind,price,end='TARGET',target,i+1
            break
        peak=max(peak,h)
    if held is None:
        net=(price/first-1)*10000-cost
        basis='entry_plan_reference_net'
    else:
        net=(1-price/first)*10000
        basis='sell_now_minus_continue_reference'
    return {'outcome':kind,'net_bps':round(net,6),'hold_minutes':end*step_minutes,'basis':basis}


def balanced_candidate_sample(valid, limit):
    """Allocate a bounded metadata budget across market/action cohorts.

    Input is chronological and already policy eligible. Only market,
    action, time and ID determine selection; future outcomes are unread.
    Sparse cohorts retain their unused-share redistribution.
    """
    if limit <= 0:
        return []
    if len(valid) <= limit:
        return list(valid)
    groups = defaultdict(list)
    for row in valid:
        groups[(row[2], row[3])].append(row)
    keys = sorted(groups)
    quota = {k: 0 for k in keys}
    remaining = limit
    while remaining:
        active = [k for k in keys if quota[k] < len(groups[k])]
        share = max(1, remaining // len(active))
        for k in active:
            n = min(share, remaining, len(groups[k]) - quota[k])
            quota[k] += n
            remaining -= n
            if not remaining:
                break
    sampled = []
    for k in keys:
        rows, n = groups[k], quota[k]
        if n == 1:
            sampled.append(rows[0])
        elif n > 1:
            sampled.extend(rows[round(i * (len(rows) - 1) / (n - 1))]
                           for i in range(n))
    return sorted(sampled, key=lambda row: (row[0], row[1]))


def candidate_samples(root, ordered, now, *, memory_ok=lambda:True, time_budget=8., stock_symbols=None):
    """Read only metadata of already sampled IDs; selection never uses labels.

    Earlier rows without recorded hold, feed or trailing values remain
    unknown. Do not reconstruct historical settings from today's defaults.
    Separate the legacy reference-mark evidence from this compatible cohort.
    """
    from trading_intelligence_v6 import readonly, read_json
    root=Path(root)
    policy=limits(read_json(root/'control.json',256*1024))
    meta={'schema':SCHEMA,'state':'UNAVAILABLE','policy':policy,
          'entry_policy_basis':'current_config_research_counterfactual',
          'partial':False,'order_authority':False,'auto_promotion':False,
          'counts':{},'selected':0}
    out=defaultdict(list)
    if not policy:
        return out,meta
    deadline=time.monotonic()+max(0.,min(8.,float(time_budget)))
    def guard():
        return time.monotonic()<deadline and memory_ok()
    counts=Counter()
    # The existing sampler already validates positive signal, quote age,
    # price, cost and position sign. Only the predeclared technical lanes
    # enter this path. Exits never inherit the flat-entry spread restriction.
    valid=[]
    from market_learning import UNIVERSE
    crypto_symbols={s.replace('/','') for s in UNIVERSE}
    stock_symbols=set(stock_symbols) if stock_symbols is not None else None
    for i,(t,identity,lane,symbol,x,cost,row) in enumerate(ordered):
        if i%512==0 and not guard():
            meta['partial']=True
            break
        if lane not in ('STOCK_TECH','CRYPTO_TECH','STOCK_EXIT','CRYPTO_EXIT'):
            continue
        market=lane.split('_')[0];kind='EXIT' if lane.endswith('EXIT') else 'ENTRY'
        counts[market+'_'+kind+'_raw']+=1
        if ((market=='STOCK' and stock_symbols is not None and symbol not in stock_symbols)
                or (market=='CRYPTO' and symbol not in crypto_symbols)):
            counts[market+'_outside_current_universe']+=1
            continue
        if kind=='ENTRY' and not entry_eligible(market,row['price'],x[-2],policy):
            counts[market+'_entry_spread_excluded']+=1
            continue
        counts[market+'_'+kind+'_policy_eligible']+=1
        valid.append((t,identity,market,kind,symbol,x,cost,number(row['price'])))
    valid.sort(key=lambda x:(x[0],x[1]))
    # Reserve the same bounded metadata budget across the four distinct
    # market/action populations. Keep chronology within each cohort.
    if len(valid)>MAX_RECORDS:
        counts['bounded_candidates_excluded']=len(valid)-MAX_RECORDS
        valid=balanced_candidate_sample(valid,MAX_RECORDS)
    for row in valid:
        counts[row[2]+'_'+row[3]+'_metadata_sampled']+=1
    if not valid:
        return out,{**meta,'state':'PARTIAL' if meta['partial'] else 'NO_COMPATIBLE_CANDIDATES',
                    'counts':dict(counts)}
    last={}
    try:
        with closing(readonly(root/'learning_v3.sqlite',deadline)) as db:
            cols={r[1] for r in db.execute('PRAGMA table_info(decisions)')}
            required={'context_json','take_profit_pct','stop_loss_pct',
                      'avg_entry','held_sec','peak_price'}
            if not required<=cols:
                return out,{**meta,'state':'LEGACY_SCHEMA','counts':dict(counts)}
            version_projection='bot_version' if 'bot_version' in cols else 'NULL AS bot_version'
            for start in range(0,len(valid),128):
                if not guard():
                    meta['partial']=True
                    break
                batch=valid[start:start+128]
                by_id={r['id']:r for r in db.execute(
                    "SELECT id,take_profit_pct,stop_loss_pct,avg_entry,held_sec,peak_price,"+version_projection+","
                    "CASE WHEN length(context_json)<=? THEN context_json END AS context "
                    "FROM decisions WHERE id IN ("+','.join('?' for _ in batch)+")",
                    (MAX_CONTEXT,*[v[1] for v in batch]))}
                for t,identity,market,kind,symbol,x,cost,price in batch:
                    row=by_id.get(identity)
                    try:
                        ctx=json.loads(row['context']) if row and row['context'] else None
                    except (ValueError,TypeError):
                        ctx=None
                    g=geometry(market,ctx,row['take_profit_pct'],row['stop_loss_pct']) if row else None
                    if g is None and row is not None and kind=='ENTRY':
                        g=historical_entry_geometry(market,ctx,row['take_profit_pct'],
                                                    row['stop_loss_pct'],row['bot_version'])
                        if g is not None:
                            counts[market+'_entry_geometry_reconstructed']+=1
                    if g is None:
                        counts[market+'_'+kind+'_unknown_geometry']+=1
                        continue
                    at=int(t//60)*60+60
                    held=None
                    f=[*x,g['tp']*10000,g['sl']*10000,g['trail_activate']*10000,
                       g['trail_stop']*10000,float(g['minutes'])]
                    if kind=='EXIT':
                        entry,peak,age=(number(row[k]) for k in ('avg_entry','peak_price','held_sec'))
                        if (ctx.get('plan_source')!='saved_entry' or entry is None or entry<=0
                                or peak is None or peak<entry or age is None or age<0):
                            counts[market+'_exit_unknown_saved_plan']+=1
                            continue
                        remaining=int((g['minutes']*60-age-(at-t))//60)
                        if not 1<=remaining<=g['minutes']:
                            counts[market+'_exit_no_remaining_path']+=1
                            continue
                        held={'avg_entry':entry,'peak':peak,'minutes':remaining}
                        f.extend(((price/entry-1)*10000,(price/peak-1)*10000,float(remaining)))
                    n=held['minutes'] if held else g['minutes']
                    if market=='STOCK' and not stock_session_path(t,at,n):
                        counts['stock_outside_standard_session']+=1
                        continue
                    if at+n*60+120>now:
                        counts[market+'_'+kind+'_not_mature']+=1
                        continue
                    key=(market,kind,symbol)
                    if t-last.get(key,-math.inf)<62*60:
                        counts['overlap']+=1
                        continue
                    # Reserve the first compatible opportunity before loading
                    # future bars; missing bars cannot select a later winner.
                    last[key]=t
                    out[(market,symbol)].append((t,at,kind,f,g,cost,held))
                    meta['selected']+=1
        meta['state']='PARTIAL' if meta['partial'] else 'SAMPLED'
    except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError) as exc:
        meta.update(state='PARTIAL' if out else 'UNAVAILABLE',partial=True,
                    error_type=type(exc).__name__)
    meta['counts']=dict(counts)
    return out,meta


class IndicativeReference:
    """Fixed recorded-horizon endpoint marks, never strict plan or fill labels.

    Read the same preselected observations before any outcome selection.
    Exact endpoints can describe price direction despite a missing interior
    minute or zero traded volume. Do not interpolate, infer TP/SL touches,
    combine feeds, or use malformed/conflicting evidence.
    """
    def __init__(self,entry_rows=None):
        self.entry_rows=entry_rows
        self.counts={k:Counter() for k in ('ENTRY','EXIT')}
        self.reasons={k:Counter() for k in self.counts}
        self.sums={k:0. for k in self.counts}

    def observe(self,candidate,index,strict_result,invalid_reason=None,alternative=None):
        t,at,kind,x,g,cost,held=candidate
        counts=self.counts[kind]
        counts['selected']+=1
        n=held['minutes'] if held else g['minutes']
        reason=invalid_reason
        first=last=None
        if reason is None:
            if type(n) is not int or not 1<=n<=MAX_MINUTES:
                reason='invalid_plan'
            else:
                first=index.get(at)
                last=index.get(at+(n-1)*60)
                if first is None or last is None:
                    reason='missing_endpoint'
                elif any(b['v']==0 for b in index.values()):
                    reason='zero_volume'
                elif any(at+i*60 not in index for i in range(n)):
                    reason='interior_gap'
                elif strict_result is None:
                    reason='invalid_plan_or_path'
        if strict_result is None:
            self.reasons[kind][reason or 'unknown']+=1
        recovered=False
        if reason=='missing_endpoint' and alternative is not None:
            first=alternative.get(at)
            last=alternative.get(at+(n-1)*60)
            if first is None or last is None:
                return
            recovered=True
        elif reason not in (None,'zero_volume','interior_gap'):
            return
        start,end=number(first['o']),number(last['c'])
        cost=number(cost)
        if (start is None or end is None or start<=0 or end<=0
                or cost is None or not 0<=cost<=2000):
            return
        # ENTRY is a round-trip reference mark, not a simulated barrier exit.
        # EXIT compares selling now with selling at the recorded horizon,
        # not with following the recorded protective plan. Equal exit costs.
        net=(end/start-1)*10000-cost if kind=='ENTRY' else (1-end/start)*10000
        if not math.isfinite(net):
            return
        counts['measured']+=1
        counts['positive']+=int(net>0)
        if recovered:
            counts['recovered_endpoints']+=1
        if kind=='ENTRY' and self.entry_rows is not None:
            if len(self.entry_rows)<MAX_RECORDS:
                self.entry_rows.append((t,x,net,None))
            else:
                counts['fit_budget_excluded']+=1
        if reason:
            counts['measured_'+reason]+=1
        self.sums[kind]+=net

    def report(self):
        out={'schema':'v7_crypto_indicative_open_close_v1',
             'source':'existing_same_feed_runtime_audit_or_compatible_recovered_window',
             'basis':'fixed_horizon_price_reference_not_plan_exit_or_fill',
             'strict_reason_stage':'before_queued_provider_recovery',
             'order_authority':False,'auto_promotion':False}
        for kind,counts in self.counts.items():
            n=counts['measured']
            out[kind]={**dict(counts),'selected':counts['selected'],'measured':n,
                       'missing':counts['selected']-n,
                       'mean_net_bps':round(self.sums[kind]/n,6) if n else None,
                       'strict_missing_reasons':dict(self.reasons[kind])}
        return out


def label_symbol(candidates,bars,groups,coverage,*,reference=None,invalid_reason=None,reference_bars=None):
    """Reuse the existing homogeneous price-cache read, one symbol at a time."""
    if not candidates:
        return
    index={b['t']:b for b in bars}
    for t,at,kind,x,g,cost,held in candidates:
        n=held['minutes'] if held else g['minutes']
        result=path_label([index.get(at+i*60) for i in range(n)],at,g,cost,held=held)
        coverage[kind+'_selected']+=1
        if reference is not None:
            reference.observe((t,at,kind,x,g,cost,held),index,result,invalid_reason,reference_bars)
        if result is None:
            coverage[kind+'_missing']+=1
            continue
        coverage[kind+'_'+result['outcome']]+=1
        groups[kind].append((t,x,result['net_bps'],result['outcome']))


# Version only the historical path reader, not the locked evaluation protocol.
PATH_READER = 'indexed_exact_utc_windows_v6'


def label_archived_symbol(db, symbols, feed, candidates, now, groups, coverage,
                          *, deadline, memory_ok=lambda:True,recovery=None,reference=None):
    """Read the whole preselected path, independent of its price outcome.

    The archive primary key starts with (symbol, ts). UTC minute prefixes
    bound indexed reads and accept the recorded +00:00 and Z spellings.
    No cross-feed backfill, ambiguous duplicate or partial-window label.
    At most four rows per minute per alias; an overflow is unknown.
    """
    from trading_intelligence_v6 import epoch,iso
    from paper_research import clean_bars
    if feed not in ('iex','crypto') or not 1<=len(symbols)<=2:
        raise ValueError('invalid_archive_source')
    for candidate in candidates:
        if time.monotonic()>=deadline or not memory_ok():
            return False
        _t,at,kind,_x,g,_cost,held=candidate
        n=held['minutes'] if held else g['minutes']
        if type(n) is not int or not 1<=n<=MAX_MINUTES:
            coverage[kind+'_selected']+=1
            coverage[kind+'_missing']+=1
            if reference is not None:
                reference.observe(candidate,{},None,'invalid_plan')
            continue
        end=at+n*60
        lower,upper=iso(at)[:17],iso(end)[:17]
        index={};invalid=False;invalid_reason=None
        for symbol in symbols:
            if time.monotonic()>=deadline or not memory_ok():
                return False
            rows=db.execute(
                "SELECT ts,substr(payload,1,2048) FROM bars "
                "WHERE symbol=? AND ts>=? AND ts<? AND feed=? "
                "ORDER BY ts LIMIT ?",
                (symbol,lower,upper,feed,4*n+1)).fetchall()
            if len(rows)>4*n:
                invalid=True;invalid_reason=invalid_reason or 'invalid_archive'
            for raw_ts,payload in rows:
                try:
                    bar=json.loads(payload)
                    t=epoch(raw_ts)
                    if (not isinstance(bar,dict) or t is None or not at<=t<end
                            or t%60 or epoch(bar.get('t',bar.get('timestamp')))!=t):
                        invalid=True;invalid_reason=invalid_reason or 'invalid_archive'
                        continue
                    clean=clean_bars([bar],now=now,limit=1)
                    if len(clean)!=1 or clean[0]['t']!=t:
                        invalid=True;invalid_reason=invalid_reason or 'invalid_archive'
                        continue
                    value=clean[0]
                    if t in index and index[t]!=value:
                        invalid=True;invalid_reason='conflict'
                    index[t]=value
                except (ValueError,TypeError,OverflowError):
                    invalid=True;invalid_reason=invalid_reason or 'invalid_archive'
        if time.monotonic()>=deadline or not memory_ok():
            return False
        bars=[] if invalid else list(index.values())
        reference_bars=None
        if not invalid and recovery is not None and len(index)<n:
            recovered=recovery.offer(feed,symbols[0],candidate,index,deadline)
            if recovered is not None:
                bars=recovered
            elif (reference is not None and feed=='crypto'
                  and (at not in index or at+(n-1)*60 not in index)):
                reference_bars=recovery.reference_window(symbols[0],candidate,index,deadline)
        if time.monotonic()>=deadline or not memory_ok():
            return False
        label_symbol([candidate],bars,groups,coverage,reference=reference,
                     invalid_reason=invalid_reason,reference_bars=reference_bars)
    return True


def stock_paths(root,candidates,now,groups,coverage,*,memory_ok=lambda:True,time_budget=8.,recovery=None):
    """Only existing selected stock windows; independent bounded read budget."""
    from trading_intelligence_v6 import readonly
    path=Path(root)/'runtime_audit.sqlite'
    deadline=time.monotonic()+max(0.,min(8.,float(time_budget)))
    selected=[(symbol,rows) for (market,symbol),rows in candidates.items()
              if market=='STOCK' and rows]
    meta={'partial':False,'symbols_with_candidates':len(selected),'symbols_read':0}
    if not selected:
        return meta
    if not path.is_file():
        meta['partial']=True
        return meta
    try:
        with closing(readonly(path,deadline)) as db:
            for symbol,rows in selected:
                if not label_archived_symbol(db,(symbol,),'iex',rows,now,groups,coverage,
                                             deadline=deadline,memory_ok=memory_ok,recovery=recovery):
                    meta['partial']=True
                    break
                meta['symbols_read']+=1
    except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError) as exc:
        meta.update(partial=True,error_type=type(exc).__name__)
    return meta


def crypto_paths(root,candidates,now,history,groups,coverage,*,memory_ok=lambda:True,time_budget=8.,recovery=None,reference_rows=None):
    """Read exact selected windows, keeping the original source separation."""
    from trading_intelligence_v6 import readonly
    from paper_research import clean_bars,RESEARCH_BARS
    from market_learning import UNIVERSE
    path=Path(root)/'runtime_audit.sqlite'
    deadline=time.monotonic()+max(0.,min(8.,float(time_budget)))
    meta={'partial':False,'symbols_read':0,'symbols_with_candidates':0,
          'audit_symbols':0,'rolling_history_symbols':0,'missing_symbols':0}
    reference=IndicativeReference(reference_rows)
    for pair in UNIVERSE:
        symbol=pair.replace('/','')
        rows=candidates.get(('CRYPTO',symbol),())
        if not rows:
            continue
        meta['symbols_with_candidates']+=1
        if time.monotonic()>=deadline or not memory_ok():
            meta['partial']=True
            continue
        archived=False
        if path.is_file():
            try:
                with closing(readonly(path,deadline)) as db:
                    aliases=(pair,symbol) if pair!=symbol else (pair,)
                    # If the archive has this source, use it even when the
                    # selected window is missing. Do not choose a later
                    # rolling source according to the observed outcome.
                    archived=any(db.execute(
                        "SELECT 1 FROM bars WHERE symbol=? AND feed='crypto' LIMIT 1",
                        (alias,)).fetchone() is not None for alias in aliases)
                    if archived:
                        meta['audit_symbols']+=1
                        complete=label_archived_symbol(db,aliases,'crypto',rows,now,groups,coverage,
                                                       deadline=deadline,memory_ok=memory_ok,recovery=recovery,
                                                       reference=reference)
                        if not complete:
                            meta['partial']=True
                            continue
            except (sqlite3.Error,OSError,ValueError,TypeError,OverflowError):
                meta['partial']=True
                continue
        if time.monotonic()>=deadline or not memory_ok():
            meta['partial']=True
            continue
        if not archived:
            if history.get(pair):
                bars=clean_bars(history[pair],now=now,limit=RESEARCH_BARS)
                meta['rolling_history_symbols']+=1
            else:
                bars=[]
                meta['missing_symbols']+=1
            if recovery is None:
                label_symbol(rows,bars,groups,coverage,reference=reference,
                             invalid_reason='rolling_provenance_unverified')
            else:
                index={b['t']:b for b in bars}
                for candidate in rows:
                    if time.monotonic()>=deadline or not memory_ok():
                        meta['partial']=True
                        break
                    _,at,_,_,g,_,held=candidate
                    n=held['minutes'] if held else g['minutes']
                    observed={at+i*60:index[at+i*60] for i in range(n) if at+i*60 in index}
                    recovered=recovery.offer('crypto',pair,candidate,observed,deadline)
                    label_symbol([candidate],recovered if recovered is not None else list(observed.values()),groups,coverage,
                                 reference=reference,invalid_reason=None if recovered is not None else 'rolling_provenance_unverified')
        meta['symbols_read']+=1
    meta['indicative_reference']=reference.report()
    return meta
