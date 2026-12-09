"""Offline, long-only strategy comparisons. No broker client or order methods.

Uses only existing candles, rejects gaps/forming candles, enters on the next
minute, charges realistic round-trip costs and treats ambiguous bars as losses.
Parameters are fixed before the chronological 70/30 development/holdout split.
"""
from __future__ import annotations

import bisect
import gzip
import json
import math
import os
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SYMBOLS = ('BTC/USD', 'ETH/USD', 'SOL/USD')
MAX_BARS = 4096
RESEARCH_BARS = 14 * 1440
RESEARCH_HISTORY_FILE = 'paper_research_history.json.gz'
STRATEGIES = ('sma_reference', 'trend_pullback', 'donchian_breakout', 'range_reversion')
_LAST_SAVE = {}


def validate_news_decisions(rows, *, asof, split_at, min_samples=30):
    """Fixed chronological holdout, 24h embargo, net-of-cost label report.

    No policy is fitted to the holdout and no result can promote a strategy.
    Submitted ENTRY events are not represented as broker-confirmed fills.
    Missing, overlapping and not-yet-matured labels are explicitly excluded.
    """
    from global_intelligence import HORIZONS, dt
    end, split = dt(asof), dt(split_at)
    if end is None or split is None or split >= end:
        raise ValueError('INVALID_VALIDATION_DATES')
    report = {'asof': end.isoformat(), 'split_at': split.isoformat(),
              'embargo_minutes': 1440, 'automatic_promotion': False,
              'note': 'Candidate mark returns minus estimated round-trip costs; not fill PnL',
              'groups': {}, 'excluded': 0}
    seen = set()
    for row in sorted(rows, key=lambda r: str(r.get('ts', ''))):
        at = dt(row.get('ts'))
        if at is None or at > end or int(row.get('signal') or 0) <= 0:
            report['excluded'] += 1
            continue
        context = row.get('context_json') or {}
        if isinstance(context, str):
            try:
                context = json.loads(context)
            except ValueError:
                context = {}
        world_at = dt(context.get('world_asof'))
        if world_at is None or world_at > at or not context.get('event_ids'):
            report['excluded'] += 1
            continue
        partition = 'development' if at.timestamp()+1440*60 <= split.timestamp() else 'holdout' if at >= split else None
        if partition is None:
            report['excluded'] += 1
            continue
        # One candidate per symbol/day removes overlapping horizon duplicates.
        key = (row.get('symbol'), at.date(), partition)
        if key in seen:
            report['excluded'] += 1
            continue
        seen.add(key)
        action = str(row.get('action', ''))
        cohort = 'submitted' if row.get('event_type') == 'ENTRY' and action.startswith('BUY') else 'rejected' if action.startswith(('WAIT', 'BLOCK', 'QUOTE')) else 'observed'
        for horizon in HORIZONS:
            outcome = row.get(f'outcome_{horizon}m')
            cost = row.get('estimated_cost_bps')
            if outcome is None or cost is None or at.timestamp()+horizon*60+120 > end.timestamp():
                continue
            outcome, cost = float(outcome), float(cost)
            if not math.isfinite(outcome) or not math.isfinite(cost) or cost < 0:
                continue
            k = f'{partition}:{cohort}:{horizon}m'
            report['groups'].setdefault(k, []).append(outcome*10000-cost)
    for key, values in list(report['groups'].items()):
        n = len(values)
        mean = statistics.mean(values)
        error = 1.96*statistics.stdev(values)/math.sqrt(n) if n > 1 else None
        report['groups'][key] = {'samples': n, 'mean_net_bps': round(mean, 4),
                                 'mean_lower_95_bps': round(mean-error, 4) if error is not None else None,
                                 'status': 'DESCRIPTIVE_ONLY' if n >= min_samples else 'INSUFFICIENT_SAMPLES'}
    return report


def timestamp(value):
    if isinstance(value, (int, float)):
        return float(value)
    dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('research_timestamp_timezone_required')
    return dt.timestamp()


def clean_bars(bars, now=None, *, limit=MAX_BARS):
    now = time.time() if now is None else timestamp(now)
    out = {}
    for raw in bars:
        try:
            t = timestamp(raw.get('t', raw.get('timestamp')))
            vals = {k: float(raw[k]) for k in ('o', 'h', 'l', 'c', 'v')}
            if not all(math.isfinite(v) for v in vals.values()):
                continue
            if t % 60 or t + 60 > now or min(vals[k] for k in ('o', 'h', 'l', 'c')) <= 0 or vals['v'] < 0:
                continue
            if vals['l'] > min(vals['o'], vals['c']) or vals['h'] < max(vals['o'], vals['c']) or vals['l'] > vals['h']:
                continue
            out[t] = {'t': t, **vals}
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    return [out[t] for t in sorted(out)][-limit:]


def aggregate(bars, minutes):
    """Only complete UTC-aligned buckets; a gap is never forward-filled."""
    grouped = {}
    for b in bars:
        start = int(b['t'] // (minutes * 60)) * minutes * 60
        grouped.setdefault(start, []).append(b)
    out = []
    for start, rows in sorted(grouped.items()):
        if [b['t'] for b in rows] != [start + n * 60 for n in range(minutes)]:
            continue
        out.append({'t': start, 'end': start + minutes * 60, 'o': rows[0]['o'],
                    'h': max(b['h'] for b in rows), 'l': min(b['l'] for b in rows),
                    'c': rows[-1]['c'], 'v': sum(b['v'] for b in rows)})
    return out


def ema(values, period):
    if len(values) < period:
        return None
    result = sum(values[:period]) / period
    for value in values[period:]:
        result += 2 / (period + 1) * (value - result)
    return result


def atr_adx(bars, period=14):
    if len(bars) < 2 * period + 1:
        return None, None
    trs, plus, minus = [], [], []
    for a, b in zip(bars, bars[1:]):
        trs.append(max(b['h'] - b['l'], abs(b['h'] - a['c']), abs(b['l'] - a['c'])))
        up, down = b['h'] - a['h'], a['l'] - b['l']
        plus.append(up if up > down and up > 0 else 0)
        minus.append(down if down > up and down > 0 else 0)
    tr, p, m = sum(trs[:period]), sum(plus[:period]), sum(minus[:period])
    dx = []
    for i in range(period - 1, len(trs)):
        if i >= period:
            tr, p, m = tr - tr / period + trs[i], p - p / period + plus[i], m - m / period + minus[i]
        pd, md = (100 * p / tr, 100 * m / tr) if tr else (0, 0)
        dx.append(100 * abs(pd - md) / (pd + md) if pd + md else 0)
    adx = sum(dx[:period]) / period
    for value in dx[period:]:
        adx += (value - adx) / period
    return tr / period, adx


def hour_context_ready(hourly, market='CRYPTO'):
    """Require 51 complete earlier hours; never bridge an unexplained gap.

    IEX regular-session research uses full 10:00–16:00 New York buckets.
    Weekends are expected gaps; holidays, early closes and missing data
    remain unsupported until a verified historical calendar is supplied.
    """
    if market not in ('STOCK', 'CRYPTO') or len(hourly) < 51:
        return False
    rows = hourly[-51:]
    if market == 'CRYPTO':
        return all(b['t'] - a['t'] == 3600 for a, b in zip(rows, rows[1:]))
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    zone = ZoneInfo('America/New_York')
    for b in rows:
        dt = datetime.fromtimestamp(b['t'], zone)
        if (dt.weekday() >= 5 or not 10 <= dt.hour <= 15 or
                dt.minute or dt.second or b['end'] != b['t'] + 3600):
            return False
    for a, b in zip(rows, rows[1:]):
        expected = datetime.fromtimestamp(a['t'], zone) + timedelta(hours=1)
        if expected.hour == 16:
            expected = (expected + timedelta(days=1)).replace(hour=10)
            while expected.weekday() >= 5:
                expected += timedelta(days=1)
        if b['t'] != expected.timestamp():
            return False
    return True


def setup(bars, hourly, strategy, *, market='CRYPTO'):
    if len(bars) < 32 or any(b['t'] - a['t'] != bars[-1]['end'] - bars[-1]['t'] for a, b in zip(bars[-32:], bars[-31:])):
        return None
    rows = bars[-90:]
    closes = [b['c'] for b in rows]
    last, prev = rows[-1], rows[-2]
    atr, adx = atr_adx(rows)
    if not atr or atr <= 0:
        return None
    level = ema(closes, 20)
    volume = sum(b['v'] for b in rows[-21:-1]) / 20
    volume_ok = volume > 0 and last['v'] >= volume * 1.2
    high, low = max(b['h'] for b in rows[-21:-1]), min(b['l'] for b in rows[-21:-1])
    stop, target = None, None
    if strategy == 'sma_reference':
        # Transparent comparator only, NOT a reproduction of production routing.
        if sum(closes[-8:]) / 8 <= sum(closes[-24:]) / 24 or last['c'] <= prev['c']:
            return None
        stop, target = last['c'] - 2 * atr, last['c'] + 4 * atr
    elif strategy in {'trend_pullback', 'donchian_breakout'}:
        if not hour_context_ready(hourly, market):
            return None
        hc = [b['c'] for b in (hourly[-51:] if market == 'STOCK' else hourly[-90:])]
        if not (hc[-1] > ema(hc, 50) > ema(hc[:-1], 50) and last['c'] > ema(hc, 50) and adx >= 20 and volume_ok):
            return None
        if strategy == 'trend_pullback':
            if not (prev['l'] <= level + 0.25 * atr and last['c'] > prev['h'] and last['c'] > level):
                return None
            stop = min(b['l'] for b in rows[-4:]) - 0.25 * atr
            target = last['c'] + 2 * (last['c'] - stop)
        else:
            if last['c'] <= high:
                return None
            stop, target = last['c'] - 2 * atr, last['c'] + 6 * atr
    elif strategy == 'range_reversion':
        touches = sum(b['l'] <= low + 0.3 * atr for b in rows[-21:-1])
        upper_touches = sum(b['h'] >= high - 0.3 * atr for b in rows[-21:-1])
        if not (adx < 20 and touches >= 2 and upper_touches >= 2 and last['l'] <= low + 0.25 * atr and last['c'] > low and last['c'] > last['o']):
            return None
        stop, target = min(low, last['l']) - 0.25 * atr, (high + low) / 2
    if stop is None or not (0 < stop < last['c'] < target):
        return None
    return {'signal_at': last['end'], 'price': last['c'], 'stop': stop, 'target': target,
            'atr': atr, 'adx': adx, 'volume_ratio': last['v'] / volume if volume else None,
            'strategy': strategy, 'timeframe': str(int((last['end']-last['t'])/60))+'m', 'confirmation_timeframe': '1h' if strategy in {'trend_pullback', 'donchian_breakout'} else None}


def metrics(trades):
    values = [t['net_bps'] for t in trades]
    # Equal-day summaries reveal when many trades come from one regime/day.
    # These are descriptive, not independent confidence intervals.
    day_values={}
    for trade in trades:
        if 'entry_at' in trade:
            day_values.setdefault(int(trade['entry_at'])//86400,[]).append(trade['net_bps'])
    day_means=[statistics.mean(v) for v in day_values.values()]
    gain, loss = sum(max(x, 0) for x in values), -sum(min(x, 0) for x in values)
    equity, peak, dd = 1.0, 1.0, 0.0
    for value in values:
        equity *= max(0, 1 + value / 10000)
        peak = max(peak, equity)
        dd = max(dd, (peak - equity) / peak)
    return {'trades': len(values), 'win_rate_pct': round(100 * sum(x > 0 for x in values) / len(values), 2) if values else None,
            'net_expectancy_bps': round(statistics.mean(values), 3) if values else None,
            'profit_factor': round(gain / loss, 3) if loss else None,
            'profit_factor_note': 'no_losses' if values and not loss else 'no_trades' if not values else '',
            'max_drawdown_pct': round(dd * 100, 3), 'total_net_bps': round(sum(values), 3),
            'median_net_bps':round(statistics.median(values),3) if values else None,
            'stress_expectancy_bps':round(statistics.mean(values)-25.,3) if values else None,
            'stress_extra_cost_bps':25.,
            'distinct_utc_days':len(day_means),
            'equal_day_mean_net_bps':round(statistics.mean(day_means),3) if day_means else None,
            'worst_day_mean_net_bps':round(min(day_means),3) if day_means else None,
            'positive_days':sum(x>0 for x in day_means)}


def replay(bars, strategy, *, fee_bps=25, spread_bps=10, slippage_bps=4, execution='market', exit_mode='fixed', split_at=None, timeframe_minutes=5, diagnostics=None, prepared=None, candidate_cache=None):
    if prepared is None:
        five, hourly = aggregate(bars, timeframe_minutes), aggregate(bars, 60)
        hour_ends = [b['end'] for b in hourly]
        by_time = {b['t']: i for i, b in enumerate(bars)}
    else:
        five, hourly, hour_ends, by_time = prepared
    trades, busy_until, missed = [], 0, 0
    def censor_entry(signal_time, reason):
        if diagnostics is not None:
            diagnostics[reason]=diagnostics.get(reason,0)+1
            diagnostics['gap_censored']=diagnostics.get('gap_censored',0)+1
            partition='development' if split_at is not None and signal_time<split_at else 'holdout'
            key=partition+'_gap_censored'
            diagnostics[key]=diagnostics.get(key,0)+1
    for i in range(31, len(five)):
        signal_time = five[i]['end']
        if signal_time < busy_until:
            continue
        # Fixed four-hour embargo BEFORE seeing whether a trade exits early.
        # Development must never select based on the holdout price path.
        if split_at is not None and signal_time < split_at < signal_time + 240*60:
            continue
        # Slice ends at the decision: no later hourly candle can enter the filter.
        # The pure setup is shared only for the identical strategy/timeframe/data.
        if candidate_cache is not None and i in candidate_cache:
            candidate = candidate_cache[i]
        else:
            n_hour = bisect.bisect_right(hour_ends, signal_time)
            candidate = setup(five[max(0, i-89):i + 1], hourly[max(0, n_hour-90):n_hour], strategy)
            if candidate_cache is not None:
                candidate_cache[i] = candidate
        if not candidate:
            continue
        # Admission is decided from the completed signal bar, never the
        # following open. Once committed, a missing/adverse execution path
        # cannot disappear from the development or holdout denominator.
        stop, target = candidate['stop'], candidate['target']
        reference = candidate['price'] * (0.9995 if execution=='resting_limit' else 1.)
        costs = 2*fee_bps + spread_bps + slippage_bps
        planned_risk = reference-stop
        if planned_risk<=0 or target<=reference or (target-reference-reference*costs/10000)/planned_risk<1.5:
            continue
        if signal_time not in by_time:
            censor_entry(signal_time,'entry_missing_bar')
            busy_until=signal_time+240*60
            continue
        n = by_time[signal_time]
        first = bars[n]
        entry = first['o']
        if execution == 'resting_limit':
            # Price is fixed at signal time, NOT selected from the future open.
            # A mere touch does not establish queue priority. No assumed price
            # improvement or maker fee without actual broker evidence.
            entry = candidate['price'] * 0.9995
            if first['v'] <= 0 or first['l'] >= entry:
                missed += 1
                continue
        elif first['v'] <= 0:
            censor_entry(signal_time,'entry_no_trade')
            busy_until=signal_time+240*60
            continue
        risk = entry - stop
        if risk <= 0 or target <= entry or (target-entry-entry*costs/10000)/risk<1.5:
            # A market execution may have occurred despite a price gap. We
            # cannot invent its protective exit or retrospectively reject it.
            censor_entry(signal_time,'entry_geometry_censored')
            busy_until=signal_time+240*60
            continue
        exit_price, exit_time, reason = None, None, None
        peak = entry
        prior_time = signal_time - 60
        for b in bars[n:n + 240]:
            if b['t'] > signal_time and b['t'] - prior_time != 60:
                reason = 'DATA_GAP'
                break
            prior_time = b['t']
            # Stops use only the previous bar's peak. Stop first when both hit.
            if b['l'] <= stop:
                if b['v']<=0:
                    reason='DATA_GAP'
                    break
                exit_price, reason = min(b['o'], stop), 'STOP'
            elif (exit_mode == 'fixed' and b['v'] > 0 and b['h'] > target
                  and (execution == 'market' or b['t'] > signal_time)):
                # Conservative execution scenario; no presumed improvement
                # from a gap above target or queue priority at a mere touch.
                exit_price, reason = target, 'TARGET'
            elif b['t'] >= signal_time + 239 * 60:
                if b['v']<=0:
                    reason='DATA_GAP'
                    break
                exit_price, reason = b['c'], 'TIME'
            if exit_price is not None:
                exit_time = b['t'] + 60
                break
            peak = max(peak, b['h']) if execution == 'market' or b['t'] > signal_time else peak
            if exit_mode == 'atr_trail' and peak - entry >= risk:
                stop = max(stop, peak - 2 * candidate['atr'])
        if exit_price is None:
            # Censor missing paths; do not fabricate a close or halt a whole
            # historical run. Embargo the full configured holding window.
            if diagnostics is not None:
                key = 'gap_censored' if reason == 'DATA_GAP' else 'end_censored'
                diagnostics[key] = diagnostics.get(key, 0) + 1
                partition = 'development' if split_at is not None and signal_time < split_at else 'holdout'
                name = partition + '_' + key
                diagnostics[name] = diagnostics.get(name, 0) + 1
            busy_until = signal_time + 240 * 60
            continue
        busy_until = exit_time
        if split_at and signal_time < split_at < exit_time:
            continue  # embargo trades crossing development/holdout boundary
        gross = (exit_price / entry - 1) * 10000
        trades.append({'entry_at': signal_time, 'exit_at': exit_time, 'entry': entry, 'exit': exit_price,
                       'gross_bps': gross, 'cost_bps': costs, 'net_bps': gross - costs, 'reason': reason,
                       'initial_risk_pct': risk / entry * 100})
    return trades, missed


def comparison(bars, *, fee_bps=25, spread_bps=10, slippage_bps=4, now=None):
    clean = clean_bars(bars, now, limit=RESEARCH_BARS)
    result = {'paper': True, 'mode': 'RESEARCH_ONLY', 'auto_promotion': False, 'bars': len(clean),
              'source': 'existing_closed_candles_only', 'models': [],
              'limitations': ['Historical simulation; no broker orders.',
                             'SMA reference is not the complete production strategy.',
                             'Candidate selection uses development only with a fixed four-hour split embargo; holdout is evaluation only.',
                             'Fees, spread and slippage are assumptions; queue position is unknown.',
                             'Missing paths are excluded, not treated as profitable.',
                             'Results use unit notional; drawdown is a strategy-path statistic, not account drawdown.']}
    if len(clean) < 300:
        result['state'] = 'WAIT_HISTORY'
        result['selection'] = {'state': 'WAIT_HISTORY', 'candidate': None}
        return result
    dev_bars = clean[:int(len(clean) * .7)]
    split = clean[len(dev_bars)]['t']
    hourly = aggregate(clean, 60)
    hour_ends = [b['end'] for b in hourly]
    by_time = {b['t']:i for i,b in enumerate(clean)}
    completed_hours = len(hourly)
    development_hours = len(aggregate(dev_bars,60))
    result['completed_hour_bars'] = completed_hours
    # Precompute bar aggregation once per timeframe; cache pure setup for
    # only one strategy/timeframe at a time across its three execution variants.
    for timeframe_minutes in (5, 15):
        five=aggregate(clean,timeframe_minutes)
        prepared=(five,hourly,hour_ends,by_time)
        development_bars=len(aggregate(dev_bars,timeframe_minutes))
        for strategy in STRATEGIES:
            candidate_cache={}
            needs_hours=strategy in {'trend_pullback','donchian_breakout'}
            for execution,exit_mode in (('market','fixed'),('resting_limit','fixed'),('market','atr_trail')):
                diagnostics={}
                trades,missed=replay(clean,strategy,fee_bps=fee_bps,spread_bps=spread_bps,
                    slippage_bps=slippage_bps,execution=execution,exit_mode=exit_mode,
                    split_at=split,timeframe_minutes=timeframe_minutes,diagnostics=diagnostics,
                    prepared=prepared,candidate_cache=candidate_cache)
                development=[t for t in trades if t['entry_at']<split]
                holdout=[t for t in trades if t['entry_at']>=split]
                result['models'].append({'strategy':strategy,'execution':execution,'exit_mode':exit_mode,'timeframe_minutes':timeframe_minutes,
                    'development':metrics(development),'holdout':metrics(holdout),
                    'data_ready':len(five)>=32 and (not needs_hours or completed_hours>=51),
                    'development_data_ready':development_bars>=32 and (not needs_hours or development_hours>=51),
                    'completed_hour_bars':completed_hours,'required_hour_bars':51 if needs_hours else 0,
                    'missed_limits':missed,'sufficient_samples':len(holdout)>=30,
                    'entry_no_trade':diagnostics.get('entry_no_trade',0),
                    'entry_missing_bar':diagnostics.get('entry_missing_bar',0),
                    'entry_geometry_censored':diagnostics.get('entry_geometry_censored',0),
                    'gap_censored':diagnostics.get('gap_censored',0),'end_censored':diagnostics.get('end_censored',0),
                    'development_gap_censored':diagnostics.get('development_gap_censored',0),
                    'holdout_gap_censored':diagnostics.get('holdout_gap_censored',0),
                    'development_lower_mean_bps':lower_mean(development),
                    'holdout_lower_mean_bps':lower_mean(holdout),
                    'cost_bps':2*fee_bps+spread_bps+slippage_bps})
    result['state'] = 'EVALUATED'
    result['selection'] = select_research_candidate(result['models'])
    result['split_at_utc'] = datetime.fromtimestamp(split, timezone.utc).isoformat()
    return result


def persist_candles(state_dir, by_symbol, *, now=None):
    """Bounded working cache; append observations before replacing it."""
    root = Path(state_dir)
    at = time.time() if now is None else now
    if at - _LAST_SAVE.get(str(root), 0) < 300:
        return 'skipped_interval'
    from resource_policy import disk_budget, small_research_allowed
    if not small_research_allowed(disk_budget(root)):
        return 'skipped_budget'
    previous = load_candles(root)
    data = {}
    for symbol in SYMBOLS:
        rows = clean_bars(previous.get(symbol, []) + by_symbol.get(symbol, []), now=at)
        if rows:
            data[symbol] = rows
    packed = gzip.compress(json.dumps(data, separators=(',', ':')).encode(), compresslevel=1, mtime=0)
    if len(packed) > 2 * 1024 * 1024:
        return 'skipped_size'
    if not data:
        return 'skipped_no_data'
    if not small_research_allowed(disk_budget(root, refresh=True)):
        return 'skipped_budget'
    path = root / 'paper_research_candles.json.gz'
    if disk_budget(root,refresh=True)['telemetry_allowed']:
        from research_archive import archive_bars
        added=archive_bars(root,previous,'crypto_research_cache',now=at)
        added+=archive_bars(root,by_symbol,'crypto_research_cache',now=at)
        if added:
            print('RESEARCH_ARCHIVE_CANDLES '+json.dumps({'new_revisions':added}),flush=True)
    elif path.exists():
        return 'skipped_archive_budget'
    pending = path.with_suffix('.tmp')
    try:
        pending.write_bytes(packed)
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)
    _LAST_SAVE[str(root)] = at


def load_candles(state_dir):
    path = Path(state_dir) / 'paper_research_candles.json.gz'
    if not path.exists():
        return {}
    try:
        with gzip.open(path, 'rt') as src:
            text = src.read(4 * 1024 * 1024 + 1)
        if len(text) > 4 * 1024 * 1024:
            return {}
        raw = json.loads(text)
        return {s: clean_bars(raw[s]) for s in SYMBOLS if raw.get(s)}
    except (OSError, ValueError, TypeError):
        return {}


def lower_mean(trades):
    vals = [t['net_bps'] for t in trades]
    if len(vals) < 30:
        return None
    return round(statistics.mean(vals) - 1.96 * statistics.stdev(vals) / math.sqrt(len(vals)), 3)


def select_research_candidate(models):
    """Choose ONE variant using development alone; then inspect its holdout.

    A failed holdout cannot be rescued by selecting a different variant on
    the same holdout. Repeated rolling runs remain exploratory, never promotion.
    """
    eligible=[]
    for model in models:
        dev=model['development']
        lower=model.get('development_lower_mean_bps')
        if (model.get('development_data_ready') and not model.get('development_gap_censored')
                and dev['trades']>=30 and (dev['net_expectancy_bps'] or 0)>0
                and (dev['profit_factor'] or 0)>=1.2 and lower is not None and lower>0
                and dev.get('stress_expectancy_bps',dev['net_expectancy_bps'])>0):
            eligible.append(model)
    if not eligible:
        return {'state':'NO_VALIDATED_CANDIDATE','candidate':None,'eligible_count':0,
                'selection_basis':'development_only'}
    # Stable tie break by fixed variant identity, never holdout.
    best=sorted(eligible,key=lambda m:(-m['development_lower_mean_bps'],m['strategy'],
              m['timeframe_minutes'],m['execution'],m['exit_mode']))[0]
    holdout=best['holdout']
    lower=best['holdout_lower_mean_bps']
    tested={k:best[k] for k in ('strategy','execution','exit_mode','timeframe_minutes','holdout_lower_mean_bps')}
    tested['development_lower_mean_bps']=best['development_lower_mean_bps']
    passed=(best['data_ready'] and not best.get('holdout_gap_censored',best.get('gap_censored'))
            and holdout['trades']>=30 and (holdout['net_expectancy_bps'] or 0)>0
            and (holdout['profit_factor'] or 0)>=1.2 and lower is not None and lower>0
            and holdout.get('stress_expectancy_bps',holdout['net_expectancy_bps'])>0)
    return {'state':'SHADOW_SHORTLIST_ONLY' if passed else 'NO_VALIDATED_CANDIDATE',
            'eligible_count':len(eligible),'candidate':tested if passed else None,
            'tested_development_candidate':tested,'selection_basis':'development_only',
            'holdout_passed':bool(passed),
            'note':'One development-selected variant evaluated on later data; repeated windows remain exploratory. Lower mean is a ranking heuristic, not correlation-adjusted confidence. No auto-promotion.'}


def load_long_history(state_dir):
    path = Path(state_dir) / RESEARCH_HISTORY_FILE
    try:
        with gzip.open(path, 'rt') as f:
            raw = f.read(24 * 1024 * 1024 + 1)
        if len(raw) > 24 * 1024 * 1024:
            return {}
        data = json.loads(raw)
        return {s: clean_bars(data.get(s, []), limit=RESEARCH_BARS) for s in SYMBOLS}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def save_long_history(state_dir, data):
    path = Path(state_dir) / RESEARCH_HISTORY_FILE
    data = {s: clean_bars(data.get(s, []), limit=RESEARCH_BARS) for s in SYMBOLS}
    raw = json.dumps(data, separators=(',', ':'), allow_nan=False).encode()
    packed = gzip.compress(raw, compresslevel=1, mtime=0)
    if len(raw) > 24 * 1024 * 1024 or len(packed) > 8 * 1024 * 1024:
        raise ValueError('research_history_budget')
    from resource_policy import disk_budget
    if not disk_budget(state_dir,refresh=True)['telemetry_allowed']:
        raise ValueError('research_archive_budget')
    from research_archive import archive_bars
    added=archive_bars(state_dir,load_long_history(state_dir),'crypto_rolling_history')
    added+=archive_bars(state_dir,data,'crypto_rolling_history')
    print('RESEARCH_ARCHIVE_HISTORY '+json.dumps({'new_revisions':added}),flush=True)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(packed)
    os.replace(tmp, path)
