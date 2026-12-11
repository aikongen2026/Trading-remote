"""Offline V7 comparison of rankings at equal hypothetical slot capacity.

The input adapter supplies recorded pre-qualified candidates and the existing
15-minute path-outcome labels. No live eligibility, execution, configuration,
network, model publication or scheduler. A slot represents at most one
hypothetical position; it is not a portfolio or a complete bot replay.
"""
from collections import Counter, defaultdict
import math
import statistics

SCHEMA = 'v7_equal_capacity_rank_v1'
POLICIES = ('recorded_ev', 'ev_mtf', 'empirical_ev', 'empirical_mtf')
KINDS = ('TARGET', 'STOP', 'TIMEOUT')
HOLD_SECONDS = 900
STRESS_BPS = 25.
MAX_CANDIDATES = 100000


def _number(v):
    if type(v) not in (int, float):
        return None
    return float(v) if math.isfinite(v) else None


def _mean(values):
    return round(statistics.mean(values), 6) if values else None


def _label(row):
    a = row.get('label')
    if not isinstance(a, dict) or a.get('outcome') not in KINDS:
        return None
    net = _number(a.get('net_bps'))
    return (a['outcome'], net) if net is not None else None


def _bucket(ev):
    return 'negative' if ev < 0 else 'zero_to_four' if ev < 4 else 'four_plus'


def _slots(rows, split, asof):
    counts = Counter(raw_candidates=len(rows))
    by_identity = {}
    conflicts = set()
    label_conflicts = set()
    for r in rows:
        if not isinstance(r, dict):
            counts['invalid_inputs'] += 1
            continue
        at, observed, ev, score, mtf = (_number(r.get(k)) for k in
                                         ('at','observed','ev_bps','score','mtf'))
        symbol = r.get('symbol')
        if (any(v is None for v in (at, observed, ev, score, mtf))
                or at % 60 or not at-60 <= observed < at
                or not isinstance(symbol, str) or not 0 < len(symbol) <= 40):
            counts['invalid_inputs'] += 1
            continue
        if at+HOLD_SECONDS > asof:
            counts['not_mature'] += 1
            continue
        if at < split < at+HOLD_SECONDS:
            counts['embargoed_candidates'] += 1
            continue
        key = (int(at), symbol)
        candidate = (observed, ev, score, mtf, _label(r))
        prev = by_identity.get(key)
        # First observation is selected without seeing its outcome. Conflicting
        # immutable inputs are excluded; conflicting outcomes remain missing.
        if prev is None or observed < prev[0]:
            by_identity[key] = candidate
            conflicts.discard(key)
            label_conflicts.discard(key)
        elif observed == prev[0]:
            if candidate[:4] != prev[:4]:
                conflicts.add(key)
            elif candidate[4] != prev[4]:
                label_conflicts.add(key)
                by_identity[key] = (*prev[:4], None)
    for key in conflicts:
        by_identity.pop(key, None)
    counts['conflicting_earliest'] = len(conflicts)
    counts['conflicting_labels'] = len(label_conflicts - conflicts)
    by_time = defaultdict(list)
    for (at, symbol), (_, ev, score, mtf, label) in by_identity.items():
        by_time[at].append(dict(symbol=symbol, ev=ev, score=score,
                                mtf=mtf, label=label))
    periods = {'development': [], 'later': []}
    next_free = -math.inf
    for at, group in sorted(by_time.items()):
        if len(group) < 2:
            counts['single_candidate_minutes'] += 1
            continue
        if at < next_free:
            counts['overlapping_minutes'] += 1
            continue
        next_free = at+HOLD_SECONDS
        period = 'development' if at < split else 'later'
        periods[period].append((at, group))
    counts['contested_slots'] = sum(map(len, periods.values()))
    return periods, dict(counts)


def _fit(slots):
    # Fixed EV buckets, equal time-slot weights. Never fit on later data.
    groups = defaultdict(list)
    for at, rows in slots:
        by_bucket = defaultdict(list)
        for row in rows:
            by_bucket[_bucket(row['ev'])].append(row['label'])
        for bucket, labels in by_bucket.items():
            groups[bucket].append((at, labels))
    out = {}
    for bucket, rows in sorted(groups.items()):
        measured = [(at, [a for a in labels if a is not None]) for at, labels in rows]
        measured = [(at, labels) for at, labels in measured if labels]
        total = sum(len(labels) for _, labels in rows)
        n = sum(len(labels) for _, labels in measured)
        days = len({at//86400 for at, _ in measured})
        coverage = n/total if total else 0.
        probabilities = {k: _mean([sum(a[0]==k for a in labels)/len(labels)
                                  for _, labels in measured]) for k in KINDS}
        contributions = {k: _mean([sum(a[1] for a in labels if a[0]==k)/len(labels)
                                  for _, labels in measured]) for k in KINDS}
        mean = _mean([statistics.mean(a[1] for a in labels) for _, labels in measured])
        out[bucket] = {'slots':len(rows),'measured_slots':len(measured),
                       'days':days,'candidates':total,'measured':n,
                       'coverage_pct':round(100*coverage, 3),
                       'probabilities':probabilities,'expected_contribution_bps':contributions,
                       'mean_net_bps':mean,
                       'supported':len(measured)>=30 and days>=5 and coverage>=.8}
    return out


def _picks(rows, model):
    # Existing research selector's EV/score ordering within pre-qualified rows;
    # not the full production loop, which has further priorities and gates.
    baseline = sorted(rows, key=lambda r:(-r['ev'],-r['score'],r['symbol']))
    mtf = sorted(rows, key=lambda r:(-r['mtf'],-r['ev'],-r['score'],r['symbol']))
    mtf_rank = {r['symbol']:i for i,r in enumerate(mtf)}
    base_rank = {r['symbol']:i for i,r in enumerate(baseline)}
    def combined(ranking):
        rank = {r['symbol']:i for i,r in enumerate(ranking)}
        return min(ranking, key=lambda r:(rank[r['symbol']]+mtf_rank[r['symbol']],
                                          rank[r['symbol']],base_rank[r['symbol']]))
    picked = {'recorded_ev':baseline[0], 'ev_mtf':combined(baseline),
              'empirical_ev':None, 'empirical_mtf':None}
    # Unsupported training buckets leave an unknown comparison. Never
    # eliminate individual candidates or use the later labels to backfill.
    if all(model.get(_bucket(r['ev']),{}).get('supported') for r in rows):
        empirical = sorted(rows, key=lambda r:(-model[_bucket(r['ev'])]['mean_net_bps'],
                                              base_rank[r['symbol']]))
        picked.update(empirical_ev=empirical[0],empirical_mtf=combined(empirical))
    return picked


def _metric(picks):
    chosen = [r for r in picks if r is not None]
    labels = [r['label'] for r in chosen if r['label'] is not None]
    values = [a[1] for a in labels]
    counts = Counter(a[0] for a in labels)
    return {'selected':len(chosen),'unsupported_slots':len(picks)-len(chosen),
            'measured':len(values),'missing':len(chosen)-len(values),
            'mean_net_bps':_mean(values),
            'median_net_bps':round(statistics.median(values),6) if values else None,
            'stress_mean_bps':_mean([v-STRESS_BPS for v in values]),
            'positive':sum(v>0 for v in values),
            'outcomes':{k:counts[k] for k in KINDS}}


def compare(rows, split_at, asof):
    """Predeclare a split and compare the same contested nonoverlapping slots."""
    split, end = _number(split_at), _number(asof)
    if split is None or end is None or split >= end or len(rows)>MAX_CANDIDATES:
        raise ValueError('invalid_or_unbounded_rank_research_input')
    slots, coverage = _slots(rows, split, end)
    training = _fit(slots['development'])
    periods = {}
    for period, group in slots.items():
        decisions = [_picks(rows, training) for _,rows in group]
        policies = {p:_metric([d[p] for d in decisions]) for p in POLICIES}
        paired = {}
        for p in POLICIES[1:]:
            pairs = [(d['recorded_ev']['label'][1],d[p]['label'][1]) for d in decisions
                     if d[p] is not None and d[p]['label'] is not None
                     and d['recorded_ev']['label'] is not None]
            paired[p] = {'common_measured_slots':len(pairs),
                         'baseline_mean_bps':_mean([a for a,_ in pairs]),
                         'variant_mean_bps':_mean([b for _,b in pairs]),
                         'mean_delta_bps':_mean([b-a for a,b in pairs])}
        periods[period] = {'slots':len(group),'days':len({at//86400 for at,_ in group}),
                           'candidates':sum(len(r) for _,r in group),
                           'policies':policies,'paired':paired}
    return {'schema':SCHEMA,'state':'RESEARCH_ONLY','split_utc_epoch':split,
            'hold_seconds':HOLD_SECONDS,'stress_extra_bps':STRESS_BPS,
            'coverage':coverage,'training':training,'periods':periods,
            'order_authority':False,'auto_promotion':False,'activation_ready':False,
            'note':'Fixed 15-minute price paths, one slot at a time; development empirical scores are in-sample. Later history is retrospective, not independent prospective validation.'}
