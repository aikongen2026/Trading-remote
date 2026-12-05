"""Independent PAPER research. No broker client, network, control or order writes.

Fixed UTC 30-minute opportunities; completed bars only. Historical price
scenarios and prospective bid/ask marks are distinct, never broker fills.
The live companion observes the same data cache, not the champion's signals,
except in explicitly named comparison/learning cohorts.
"""
from collections import defaultdict, deque
import math
import sqlite3
import statistics
from trade_health import stamp

VERSION = 'independent-crypto-v1'
UNIVERSE = ('BTC/USD', 'ETH/USD', 'SOL/USD', 'XRP/USD', 'DOGE/USD', 'LINK/USD', 'AVAX/USD')
HISTORY_UNIVERSE = UNIVERSE[:3]
PERIOD = 1800
GRACE = 90
CAPACITY = 336
FEE = .0025
SLIPPAGE_BPS = 4.
HISTORY_COST = 75.
STRESS = 25.
FIXED = ('multihorizon', 'trend', 'range_reversal', 'recovery')
POLICIES = ('cash', 'always_long', *FIXED, 'learned')
LIVE_POLICIES = (*POLICIES, 'bot_positive')
MIN_GROUP_SLOTS = 30
MIN_GROUP_DAYS = 5


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def features(window, at):
    """Exactly 61 completed contiguous one-minute bars ending at UTC at."""
    if len(window) != 61 or any(b['t'] != at-(61-i)*60 for i, b in enumerate(window)):
        return None
    closes = [b['c'] for b in window]
    if any(not math.isfinite(v) or v <= 0 for v in closes):
        return None
    def ret(n):
        return (closes[-1]/closes[-1-n]-1)*10000
    r5, r15, r60 = ret(5), ret(15), ret(60)
    active = sum(b['v'] > 0 for b in window[-15:])
    # Positive volume is evidence of traded volume, not proof of depth.
    vol = statistics.pstdev((b/a-1)*10000 for a,b in zip(closes, closes[1:]))*math.sqrt(30)
    if not all(math.isfinite(v) and abs(v)<=100000 for v in (r5,r15,r60,vol)):
        return None
    if active < 8:
        regime = 'ILLIQUID'
    elif r60 > 100 and r15 > 0:
        regime = 'UP'
    elif r60 < -100 and r15 <= 0:
        regime = 'DOWN'
    elif r60 < 0 and r15 > 100:
        regime = 'RECOVERY'
    elif abs(r60) <= 100:
        regime = 'RANGE'
    else:
        regime = 'MIXED'
    stop = min(150.,max(60.,vol*.65))
    target = min(300.,max(100.,stop*1.8))
    return {'r5':r5,'r15':r15,'r60':r60,'active15':active,'vol30':vol,
            'regime':regime,'stop_bps':stop,'target_bps':target}


def accepts(policy, f):
    if f['active15'] < 8:
        return False
    if policy == 'multihorizon':
        return f['r5'] > 0 and f['r15'] > 100 and f['r60'] > 0
    if policy == 'trend':
        return f['regime']=='UP' and f['r5']>0
    if policy == 'range_reversal':
        return f['regime']=='RANGE' and f['r15'] < -50 and f['r5']>0
    if policy == 'recovery':
        return f['regime']=='RECOVERY' and f['r5']>0
    return False


def barrier_outcome(future, at, f):
    """Conservative scenario on later complete bars, not execution evidence."""
    if len(future)!=30 or any(b['t']!=at+i*60 for i,b in enumerate(future)):
        return None
    entry=future[0]['o']
    stop=entry*(1-f['stop_bps']/10000)
    target=entry*(1+f['target_bps']/10000)
    price=future[-1]['c'];kind='TIMEOUT'
    for b in future:
        # If both barriers occur in one minute, use the adverse ordering.
        if b['l']<=stop:
            price=min(stop,b['o']);kind='STOP';break
        if b['h']>=target:
            price=target;kind='TARGET';break
    return {'net':(future[-1]['c']/entry-1)*10000-HISTORY_COST,
            'barrier_net':(price/entry-1)*10000-HISTORY_COST,'barrier':kind}


def learn(windows):
    """Estimate payoff from PRIOR completed windows, weighting time slots equally.

    Cross-symbol rows within the same slot are dependent. Keep an empirical
    target/stop/timeout audit separate from the 30-minute net payoff model.
    No direction probability is substituted into a barrier formula.
    """
    groups=defaultdict(list)
    for w in windows:
        by=defaultdict(list)
        for r in w['rows']:
            if r.get('net') is not None:
                by[r['f']['regime']].append(r)
        for regime,rows in by.items():
            groups[regime].append((w['slot'],rows))
    out={}
    for regime,slots in sorted(groups.items()):
        returns=[statistics.mean(r['net'] for r in rows) for _,rows in slots]
        days=len({t//86400 for t,_ in slots})
        measured=[r for _,rows in slots for r in rows if r.get('barrier') is not None]
        # Correlated simultaneous symbols are one time slot, not independent
        # evidence. Distinguish outcome frequencies from expected net payoff.
        barrier_slots=[(t,[r for r in rows if r.get('barrier') in ('TARGET','STOP','TIMEOUT')])
                       for t,rows in slots]
        barrier_slots=[(t,rows) for t,rows in barrier_slots if rows]
        barrier_days=len({t//86400 for t,_ in barrier_slots})
        barrier_mean=(statistics.mean(statistics.mean(r['barrier_net'] for r in rows)
                       for _,rows in barrier_slots) if barrier_slots else None)
        def fraction(kind):
            return round(statistics.mean(sum(r['barrier']==kind for r in rows)/len(rows)
                         for _,rows in barrier_slots),6) if barrier_slots else None
        mean=statistics.mean(returns)
        # Empirical per-slot payoff estimate, no iid significance claim.
        out[regime]={'slots':len(slots),'days':days,'mean_net_bps':round(mean,3),
            'stress_mean_bps':round(mean-STRESS,3),
            'barrier_samples':len(measured),'barrier_slots':len(barrier_slots),'barrier_days':barrier_days,
            'target_first_fraction':fraction('TARGET'),'stop_first_fraction':fraction('STOP'),
            'timeout_fraction':fraction('TIMEOUT'),
            'barrier_mean_net_bps':round(barrier_mean,3) if barrier_mean is not None else None,
            'barrier_stress_mean_bps':round(barrier_mean-STRESS,3) if barrier_mean is not None else None,
            'barrier_supported':bool(regime!='ILLIQUID' and len(barrier_slots)>=MIN_GROUP_SLOTS
                and barrier_days>=MIN_GROUP_DAYS and barrier_mean is not None and barrier_mean>STRESS),
            'supported':bool(regime!='ILLIQUID' and len(slots)>=MIN_GROUP_SLOTS and days>=MIN_GROUP_DAYS and mean>STRESS)}
    return out


def select(rows, policy, model):
    if policy=='cash':
        return None
    if policy=='always_long':
        return rows[0]['symbol'] if rows else None
    if policy=='learned':
        choices=[r for r in rows if r['f']['active15']>=8 and (model.get(r['f']['regime']) or {}).get('supported')]
        return min(choices,key=lambda r:(-model[r['f']['regime']]['mean_net_bps'],-r['f']['r15'],r['symbol']))['symbol'] if choices else None
    if policy=='bot_positive':
        # This is NOT the bot's portfolio: common one-slot virtual comparison.
        choices=[r for r in rows if r.get('bot_signal',0)>0 and r.get('flat') is True and r.get('bot_ev') is not None]
        return min(choices,key=lambda r:(-r['bot_ev'],r['symbol']))['symbol'] if choices else None
    choices=[r for r in rows if accepts(policy,r['f'])]
    return min(choices,key=lambda r:(-r['f']['r15'],r['symbol']))['symbol'] if choices else None


def stats(values, slots):
    """Fixed equal-notional 30m scenarios, closed-window drawdown."""
    measured=[v for v in values if v is not None]
    n=len(measured);missing=len(values)-n
    # Missing selected outcomes invalidate portfolio total/drawdown rather than
    # implicitly pricing missing trades at zero.
    total=sum(measured)
    cum=peak=dd=0.
    for v in measured:
        cum+=v;peak=max(peak,cum);dd=max(dd,peak-cum)
    return {'slots':slots,'selected':len(values),'measured':n,'missing':missing,
        'mean_net_bps':round(total/n,3) if n else None,
        'net_bps_sum':round(total,3) if slots and not missing else None,
        'stress_bps_sum':round(total-STRESS*n,3) if slots and not missing else None,
        'closed_window_drawdown_bps':round(dd,3) if slots and not missing else None,
        'worst_bps':round(min(measured),3) if n else None,
        'wins':sum(v>0 for v in measured),
        'exposure_pct':round(100*len(values)/slots,2) if slots else None}


def compare(windows, policies):
    result={}
    for p in policies:
        values=[]
        for w in windows:
            if p not in w['picks']:
                continue
            symbol=w['picks'][p]
            if symbol is not None:
                values.append(next((r.get('net') for r in w['rows'] if r['symbol']==symbol),None))
        result[p]=stats(values,sum(p in w['picks'] for w in windows))
    return result


def history_report(history, now, memory_ok=lambda:True):
    """One predeclared chronological 60/20/20 evaluation; no holdout tuning.

    Train only on completed historical slots before the first split, validate
    on the next partition, and evaluate untouched later outcomes. All symbols
    must have inputs for a portfolio slot; future missing labels stay missing.
    Rolling runs remain exploratory and cannot promote an order strategy.
    """
    from paper_research import clean_bars, RESEARCH_BARS
    result={'version':VERSION,'mode':'HISTORICAL_PRICE_SCENARIOS','order_authority':False,
        'auto_promotion':False,'cost_bps':HISTORY_COST,'stress_bps':STRESS,
        'universe':list(HISTORY_UNIVERSE),'coverage':{},'state':'INSUFFICIENT_HISTORY'}
    by={}
    for symbol in HISTORY_UNIVERSE:
        if not memory_ok():
            return {**result,'state':'MEMORY_DEFERRED'}
        bars=clean_bars(history.get(symbol,[]),now=now,limit=RESEARCH_BARS)
        result['coverage'][symbol]={'bars':len(bars),'first':bars[0]['t'] if bars else None,'last':bars[-1]['t'] if bars else None}
        for i in range(60,len(bars)):
            at=int(bars[i]['t'])+60
            if at%PERIOD or at+PERIOD>now:
                continue
            f=features(bars[i-60:i+1],at)
            if f is None:
                continue
            label=barrier_outcome(bars[i+1:i+31],at,f)
            by.setdefault(at,[]).append({'symbol':symbol,'f':f,**(label or {'net':None})})
        del bars
    return evaluate_history(by,result,now)


def evaluate_history(by,result,now,*,days=14,actual_span=False):
    """Shared existing regime evaluator; no second model or order pathway."""
    all_times=sorted(by)
    windows=[{'slot':t,'rows':sorted(by[t],key=lambda r:r['symbol'])} for t in all_times
             if len(by[t])==len(HISTORY_UNIVERSE)]
    result['input_slots']=len(all_times);result['common_slots']=len(windows)
    result['incomplete_input_slots']=len(all_times)-len(windows)
    if len(windows)<40:
        return result
    # Predeclared calendar span, not the availability of later labels/inputs.
    hi=int(now//PERIOD)*PERIOD
    lo=hi-days*86400
    if actual_span and windows:
        # Coverage, never returns or labels, determines the available span.
        lo=max(lo,(windows[0]['slot']//86400)*86400)
    windows=[w for w in windows if lo<=w['slot']<hi]
    result['common_slots_in_calendar']=len(windows)
    if actual_span:
        result['coverage_days']={str(n):sum(w['slot']>=hi-n*86400 for w in windows)
                                 for n in (14,30,60,90)}
        result['span_days']=round((hi-lo)/86400,3)
    if len(windows)<40:
        return result
    cut1=lo+(hi-lo)*.6;cut2=lo+(hi-lo)*.8
    partitions={
        'train':[w for w in windows if w['slot']+PERIOD<cut1],
        'validation':[w for w in windows if w['slot']>=cut1 and w['slot']+PERIOD<cut2],
        'test':[w for w in windows if w['slot']>=cut2]}
    # Two expanding-window evaluations inside the DEVELOPMENT partition.
    # They never choose the policy or see final validation/test outcomes.
    folds=[]
    for a,b in ((.4,.5),(.5,.6)):
        first=lo+(hi-lo)*a;end=lo+(hi-lo)*b
        training=[w for w in windows if w['slot']+PERIOD<first]
        evaluation=[w for w in windows if w['slot']>=first and w['slot']+PERIOD<end]
        fold_model=learn(training)
        evaluated=[{**w,'picks':{k:select(w['rows'],k,fold_model) for k in ('cash','multihorizon','learned')}} for w in evaluation]
        folds.append({'train_slots':len(training),'test_start':first,'test_end':end,
                      'results':compare(evaluated,('cash','multihorizon','learned'))})
    model=learn(partitions['train'])
    result.update(split_utc_epoch=[cut1,cut2],start=lo,end=hi,walk_forward_development=folds,
                  learned_regimes=model,partitions={})
    for name,ws in partitions.items():
        for w in ws:
            w['picks']={p:select(w['rows'],p,model) for p in POLICIES}
        result['partitions'][name]=compare(ws,POLICIES)
    val=result['partitions']['validation']['learned']
    val_days=len({w['slot']//86400 for w in partitions['validation'] if w['picks']['learned']})
    passed=val['measured']>=15 and val_days>=3 and not val['missing'] and (val['stress_bps_sum'] or 0)>0
    if actual_span:
        from crypto_archive_evidence import evaluate_barriers
        result['barrier_evaluation']=evaluate_barriers(partitions,model)
    result.update(state='EVALUATED_RESEARCH_ONLY',validation_passed=bool(passed),
        validation_selected_days=val_days,
        note='Training regime means use historical price scenarios. Validation cannot change parameters; later test is reporting only. Equal notional, one position per window. Always-long is a fixed alphabetical-symbol reference, not production bot. No prospective or fill-profit claim.')
    return result


def quote(row, now, boundary):
    t=stamp(row.get('quote_time'));bid=number(row.get('bid'));ask=number(row.get('ask'))
    if (t is None or bid is None or ask is None or not 0<bid<=ask
            or not boundary<=now<=boundary+GRACE or not boundary<=t<=boundary+GRACE or not 0<=now-t<=20):
        return None
    return {'t':t,'bid':bid,'ask':ask,'spread_bps':10000*(ask-bid)/((ask+bid)/2)}


def quote_net(ask,bid):
    return 10000*((bid/ask)*(1-FEE)**2-1)-SLIPPAGE_BPS


def action_class(row):
    action=str(row.get('action') or 'UNKNOWN').split(':',1)[0][:80]
    # Fixed categories bound report growth and avoid emitting arbitrary text.
    if action.startswith('WAIT_EDGE'):
        return 'WAIT_EDGE'
    for prefix in ('WAIT_SCORE','WAIT_TIER2_EDGE','WAIT_INTEL','WAIT_BROKER_DATA',
                   'WAIT_FRESH_BARS','WAIT_BROKER_ARCHIVE','WAIT_HISTORY_RESTORE',
                   'WAIT_EVENT_BLACKOUT','WAIT_RISK_VETO','WAIT_NEW_SIGNAL','WAIT_CONFIRM',
                   'WAIT_CONTROL_CHANGED','QUOTE_STALE','SPREAD_BPS_TOO_WIDE',
                   'COOLDOWN','MAX_CRYPTO_POSITIONS','OPEN_ORDER','RISK_BLOCKED',
                   'STORAGE_BUDGET_GUARD','RENDER_USAGE_GUARD','BUY','SELL','HOLD'):
        if action==prefix or action.startswith(prefix+'_'):
            return prefix
    return 'OTHER'


class MarketLearning:
    """Single-thread-owned, bounded volatile experiment on the shared cache.

    First complete seven-symbol input snapshot within the fixed grace period.
    Freeze choices before outcomes. No retrospective reconstruction of a
    missing quote. No order/risk effects. Optional append-only PAPER archive.
    """
    def __init__(self, started_at, state_dir=None):
        self.started_at=started_at
        self.state_dir=state_dir
        self.archive_ready=state_dir is None
        self.archived_completed=0
        self.legacy_recovery_loaded=False
        self.windows=deque(maxlen=CAPACITY)
        self.pending=None
        self.last_slot=None
        self.skipped=0
        self.missing_input=0
        self.last_attempt=None
        self._report={'version':VERSION,'state':'WAIT_BOUNDARY','order_authority':False,
                      'auto_promotion':False,'storage':'VOLATILE_RAM_ONLY' if state_dir is None else 'ARCHIVE_PENDING','started_at':started_at,
                      'universe':list(UNIVERSE)}

    def report(self):
        return self._report

    def restore(self, now):
        from research_archive import restore_windows
        completed,pending,total=restore_windows(self.state_dir,VERSION,CAPACITY,now)
        self.windows.extend(completed)
        self.pending=pending
        self.last_slot=pending['slot'] if pending else completed[-1]['slot'] if completed else None
        self.archived_completed=total
        self.archive_ready=True
        self._report={**self._report,'storage':'PERSISTENT_SQLITE'}
        self.refresh('OBSERVING' if pending or completed else 'WAIT_BOUNDARY')

    def save(self, phase, window, now):
        if self.state_dir is None:
            return True
        from research_archive import save_window
        try:
            save_window(self.state_dir,VERSION,phase,window,now)
            self._report={**self._report,'archive_error':None,'storage':'PERSISTENT_SQLITE'}
            return True
        except (OSError,ValueError,TypeError,sqlite3.Error) as exc:
            self._report={**self._report,'state':'ARCHIVE_DEFERRED','archive_error':type(exc).__name__}
            return False

    def refresh(self, state):
        rejected=defaultdict(list)
        for w in self.windows:
            for r in w['rows']:
                if r.get('bot_signal',0)>0 and r.get('flat') is True and r.get('bot_action','').startswith(('WAIT','BLOCK','QUOTE','SPREAD','COOLDOWN','MAX_','OPEN_ORDER','RISK','STORAGE','RENDER')):
                    rejected[r['bot_action']].append(r.get('net'))
        self._report={**self._report,'state':state,'completed_windows':len(self.windows),
            'pending_slot':self.pending['slot'] if self.pending else None,
            'skipped_windows':self.skipped,'missing_input_symbols':self.missing_input,
            'capacity_windows':CAPACITY,'archived_completed_windows':self.archived_completed,
            'results':compare(self.windows,LIVE_POLICIES),
            'rejected_signal_scenarios':{k:{'observations':len(v),'measured':sum(x is not None for x in v),
                'missing':sum(x is None for x in v),'positive':sum(x is not None and x>0 for x in v),
                'mean_net_bps':round(statistics.mean(x for x in v if x is not None),3) if any(x is not None for x in v) else None}
                for k,v in sorted(rejected.items())},
            'learned_regimes':learn(self.windows),
            'last_window':self.windows[-1]['slot'] if self.windows else None,
            'note':'Bid/ask marks with two 25bp fees and 4bp extra slippage; displayed quote size not verified. One virtual position per policy per common window. Bot-positive is a hypothetical signal comparator, not actual fills. The bounded working set is restored from SQLite when an archive is configured.'}

    def tick(self, now, rows, bar_reader, *, paper, enabled, storage_allowed=True):
        if not paper:
            self.pending=None
            self.refresh('PAPER_REQUIRED')
            return []
        events=[]
        if self.state_dir is not None:
            if not storage_allowed:
                self._report={**self._report,'state':'ARCHIVE_STORAGE_DEFERRED'}
                return events
            if not self.archive_ready:
                try:
                    self.restore(now)
                except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                    self._report={**self._report,'state':'ARCHIVE_DEFERRED','archive_error':type(exc).__name__}
                    return events
        # Import may finish after the trading engine has started. Reload only
        # historical completed windows; do not overwrite today's frozen pick
        # or pending partial observations. No historical selections are rerun.
        if self.state_dir is not None and not self.legacy_recovery_loaded:
            from pathlib import Path
            from research_archive import restore_windows,read_file
            from legacy_research_recovery import MARKER
            if (Path(self.state_dir)/MARKER).is_file():
                try:
                    receipt=read_file(self.state_dir,MARKER)
                    completed,_,total=restore_windows(self.state_dir,VERSION,CAPACITY,now)
                    self.windows=deque(completed,maxlen=CAPACITY)
                    self.archived_completed=total
                    self.legacy_recovery_loaded=True
                    self._report={**self._report,'legacy_recovered_windows':receipt['paired_windows'],
                                  'legacy_unpaired_slots':receipt['unpaired_slots']}
                    self.refresh('OBSERVING' if self.pending or completed else 'WAIT_BOUNDARY')
                except (OSError,ValueError,TypeError,KeyError,sqlite3.Error):
                    self._report={**self._report,'legacy_recovery_state':'RELOAD_DEFERRED'}
        # An existing window is settled before any new decisions are frozen.
        p=self.pending
        if p is not None and now>=p['slot']+PERIOD:
            boundary=p['slot']+PERIOD
            changed=False
            for r in p['rows']:
                if 'net' in r:
                    continue
                q=quote(rows.get(r['symbol']) or {},now,boundary) if enabled else None
                if q:
                    r['exit_quote']=q
                    r['net']=quote_net(r['entry_quote']['ask'],q['bid'])
                    changed=True
                elif now>boundary+GRACE:
                    r['net']=None
                    changed=True
            if all('net' in r for r in p['rows']):
                if not self.save('settled',p,now):
                    return events
                self.windows.append(p)
                if self.state_dir is not None:
                    self.archived_completed+=1
                self.pending=None
                events.append({'event':'SETTLED','window':p})
                self.refresh('OBSERVING')
            elif changed or self._report.get('archive_error'):
                if not self.save('progress',p,now):
                    return events
        slot=int(now//PERIOD)*PERIOD
        if self.pending is not None or slot==self.last_slot:
            return events
        # A process starting between boundaries must not invent earlier
        # observations. Start at the next boundary if the grace has expired.
        if now>slot+GRACE:
            if self.last_slot is not None:
                self.skipped+=1
            self.last_slot=slot
            self.refresh('WAIT_BOUNDARY')
            return events
        if not enabled:
            return events
        # Retry until complete, but at most one attempt per five seconds.
        if self.last_attempt is not None and 0<=now-self.last_attempt<5:
            return events
        self.last_attempt=now
        from paper_research import clean_bars
        inputs=[]
        for symbol in UNIVERSE:
            row=rows.get(symbol) or {}
            q=quote(row,now,slot)
            if q is None or row.get('market')!='CRYPTO':
                continue
            bars=clean_bars(bar_reader(symbol),now=slot,limit=61)
            f=features(bars,slot)
            if f is None:
                continue
            sig=number(row.get('signal'));qty=number(row.get('pos_qty'))
            # Preserve independence: only quote/market features drive fixed
            # policies. Champion metadata exists solely for comparison.
            inputs.append({'symbol':symbol,'f':f,'entry_quote':q,
                'bot_signal':sig if sig is not None else 0,
                'flat':qty is not None and abs(qty)<1e-9,
                'bot_action':action_class(row),'bot_ev':number((row.get('debug') or {}).get('ev_bps'))})
        self.missing_input=len(UNIVERSE)-len(inputs)
        if self.missing_input:
            self._report={**self._report,'state':'WAIT_COMMON_INPUT','missing_input_symbols':self.missing_input}
            return events
        # The same <=20s-old snapshots are used for every virtual policy.
        # The fee scenario includes the observed spread. Apply the frozen
        # maximum 15bp spread to independent entries, not to cash or benchmark.
        candidates=[r for r in inputs if r['entry_quote']['spread_bps']<=15]
        model=learn(self.windows)
        picks={k:select(inputs if k in ('cash','always_long','bot_positive') else candidates,k,model)
               for k in LIVE_POLICIES}
        pending={'slot':slot,'observed_at':now,'rows':inputs,'picks':picks}
        if not self.save('frozen',pending,now):
            return events
        self.pending=pending
        self.last_slot=slot
        events.append({'event':'FROZEN','window':self.pending})
        self.refresh('OBSERVING')
        return events
