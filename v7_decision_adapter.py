"""Match the four V7 fitted payoff models to actual engine decisions.

This bridge consumes the existing model artifact and current decision status.
It has no order client and does not replace independent validation or transfer
authority. The selected existing strategy and all execution gates remain
independent. No new research scheduler, network calls or model file.
"""
import math
import re
from collections import Counter
from trading_intelligence_v6 import VERSION, epoch, predict
from ai_payoff_research import outside_support
from v7_plan_learning import (
    SCHEMA, STOCK_FEATURES, CRYPTO_FEATURES, PLAN_FEATURES, EXIT_FEATURES,
    number, geometry, limits, entry_eligible, stock_session_path,
)

MAX_AGE=86400
STOCK_FIELDS=('technical_score','mtf_score','relative_strength',
              'spread_bps','estimated_rt_cost_bps')
CRYPTO_FIELDS=('technical_score','mtf_score','spread_bps','estimated_rt_cost_bps')
MARKETS=('STOCK','CRYPTO')
KINDS=('ENTRY','EXIT')


def _dict(value):
    return value if isinstance(value,dict) else {}


def _prepare(data,market,kind,now,policy,paper):
    if paper is not True:
        return None,'PAPER_REQUIRED'
    if (data.get('version')!=VERSION or data.get('mode')!='PAPER_SHADOW_ONLY'
            or data.get('order_authority') is not False or data.get('auto_promotion') is not False
            or not re.fullmatch('[a-f0-9]{16}',str(data.get('model_id') or ''))):
        return None,'MODEL_UNAVAILABLE'
    t=epoch(data.get('asof'))
    if t is None or not 0<=now-t<=MAX_AGE:
        return None,'MODEL_STALE'
    source=_dict(_dict(data.get('sources')).get('v7_plan_learning'))
    if (source.get('schema')!=SCHEMA or source.get('state')!='SAMPLED'
            or source.get('partial') is not False or source.get('order_authority') is not False
            or source.get('auto_promotion') is not False):
        return None,'INCOMPLETE_SOURCE'
    if not policy or source.get('policy')!=policy:
        return None,'POLICY_CHANGED'
    fit=_dict(_dict(data.get('models')).get('v7_'+kind.lower()+'_'+market.lower()))
    if fit.get('state')!='TRAINED_SHADOW':
        return None,'INSUFFICIENT_EVIDENCE'
    base=STOCK_FEATURES if market=='STOCK' else CRYPTO_FEATURES
    fs=base+PLAN_FEATURES+(EXIT_FEATURES if kind=='EXIT' else ())
    if (fit.get('cohort')!=SCHEMA or fit.get('features')!=list(fs)
            or fit.get('target')!=('plan_net' if kind=='ENTRY' else 'exit_advantage')
            or fit.get('order_authority') is not False or fit.get('auto_promotion') is not False):
        return None,'INVALID_MODEL'
    model=_dict(fit.get('model'))
    for key in ('means','scales','weights'):
        a=model.get(key)
        if (not isinstance(a,list) or len(a)!=len(fs)
                or any(type(v) not in (int,float) or number(v) is None for v in a)):
            return None,'INVALID_MODEL'
    if any(v<=0 for v in model['scales']) or number(model.get('bias')) is None or type(model.get('bias')) not in (int,float):
        return None,'INVALID_MODEL'
    return (model,fit),'VALIDATION_REQUIRED'


def _features(row,market,kind,now,policy):
    d=_dict(row.get('debug'))
    qty=number(row.get('pos_qty'));sig=number(row.get('signal'))
    price=number(row.get('price'));quote=epoch(row.get('quote_time'))
    age=number(d.get('quote_age_sec'))
    if (qty is None or price is None or price<=0 or sig is None
            or (kind=='ENTRY' and (abs(qty)>1e-9 or sig<=0))
            or (kind=='EXIT' and qty<=1e-9)):
        return None,'INPUT'
    # Match the journal's 20 second research limit for both markets.
    if quote is None or age is None or not -2<=now-quote<=20 or not 0<=age<=20:
        return None,'STALE_QUOTE'
    fields=STOCK_FIELDS if market=='STOCK' else CRYPTO_FIELDS
    x=[number(d.get(key)) for key in fields]
    if any(v is None or abs(v)>1e5 for v in x) or x[-2]<0 or not 0<=x[-1]<=2000:
        return None,'INPUT'
    if kind=='ENTRY' and not entry_eligible(market,price,x[-2],policy):
        return None,'SPREAD_BLOCKED'
    context={'quote_feed':d.get('research_quote_feed'),
             'bar_feed':d.get('research_bar_feed'),
             'bar_timeframe':d.get('research_bar_timeframe'),
             'configured_hold_limit_sec':d.get('configured_hold_limit_sec'),
             'trail_activate_pct':d.get('research_trail_activate_pct'),
             'trail_stop_pct':d.get('research_trail_stop_pct')}
    prefix='dynamic_' if kind=='ENTRY' else 'active_'
    g=geometry(market,context,d.get(prefix+'tp_pct'),d.get(prefix+'sl_pct'))
    expected_source='planned_entry' if kind=='ENTRY' else 'saved_entry'
    if g is None or d.get('research_plan_source')!=expected_source:
        return None,'INCOMPATIBLE_GEOMETRY'
    f=[*x,g['tp']*10000,g['sl']*10000,g['trail_activate']*10000,
       g['trail_stop']*10000,float(g['minutes'])]
    start=int(now//60)*60+60
    remaining=g['minutes']
    if kind=='EXIT':
        entry=number(row.get('avg_entry'));peak=number(d.get('peak_price'));held=number(d.get('held_sec'))
        if entry is None or entry<=0 or peak is None or peak<entry or held is None or held<0:
            return None,'INCOMPATIBLE_GEOMETRY'
        remaining=int((g['minutes']*60-held-(start-now))//60)
        if not 1<=remaining<=g['minutes']:
            return None,'NO_REMAINING_PATH'
        f.extend(((price/entry-1)*10000,(price/peak-1)*10000,float(remaining)))
    if market=='STOCK' and not stock_session_path(now,start,remaining):
        return None,'OUTSIDE_SESSION'
    if any(not math.isfinite(v) for v in f):
        return None,'INPUT'
    return f,'OK'


def _assess(prepared,state,row,market,kind,now,policy):
    out={'market':market,'kind':kind,'state':state,'order_authority':False}
    if prepared is None:
        return out
    x,why=_features(row,market,kind,now,policy)
    if x is None:
        return {**out,'state':why}
    model,fit=prepared
    if outside_support(model,x):
        return {**out,'state':'OUTSIDE_SUPPORT'}
    p=number(predict(model,x))
    if p is None or not 0<=p<=1:
        return {**out,'state':'INVALID_MODEL'}
    # Probability of net-positive path is not a TP-before-SL probability,
    # and the historical conditional payoff is not an executable EV quote.
    out['probability_positive']=round(p,6)
    v=_dict(fit.get('payoff_validation'))
    dev=_dict(v.get('development_policy'))
    gain=number(dev.get('gain_bps'));loss=number(dev.get('loss_bps'))
    if gain is not None and loss is not None and gain>=0 and loss>=0:
        estimate=number(p*gain-(1-p)*loss)
        if estimate is not None:
            out['reference_net_bps']=round(estimate,4)
    return out


def assess(data,row,now,control,*,paper=True):
    data=_dict(data);row=_dict(row)
    market=str(row.get('market') or '').upper()
    qty=number(row.get('pos_qty'))
    kind='EXIT' if qty is not None and qty>1e-9 else 'ENTRY'
    if market not in MARKETS:
        return {'market':market,'kind':kind,'state':'INPUT','order_authority':False}
    policy=limits(_dict(control))
    prepared,state=_prepare(data,market,kind,now,policy,paper)
    return _assess(prepared,state,row,market,kind,now,policy)


def summarize(data,rows,now,control,*,paper):
    """Assess actual engine candidates on the existing periodic status cycle."""
    data=_dict(data);policy=limits(_dict(control));prepared={};states={}
    for market in MARKETS:
        for kind in KINDS:
            key=market+'_'+kind
            prepared[key],states[key]=_prepare(data,market,kind,now,policy,paper)
    counts={k:Counter() for k in states}
    for row in rows.values():
        row=_dict(row)
        market=str(row.get('market') or '').upper()
        qty=number(row.get('pos_qty'));sig=number(row.get('signal'))
        if market not in MARKETS or qty is None:
            continue
        if qty>1e-9:
            kind='EXIT'
        elif abs(qty)<=1e-9 and sig is not None and sig>0:
            kind='ENTRY'
        else:
            continue
        key=market+'_'+kind
        result=_assess(prepared[key],states[key],row,market,kind,now,policy)
        counts[key][result['state']]+=1
    return {'state':'CONNECTED_VALIDATION_REQUIRED','schema':SCHEMA,
            'model_id':data.get('model_id'),'models':states,
            'decisions':{k:dict(v) for k,v in counts.items()},
            'order_authority':False,'activation_ready':False,'auto_promotion':False,
            'note':'Live decision inputs assessed; existing strategy retains authority. No independent validation or executed order claim.'}


def read_live_decisions(root,rows,now,control,*,paper):
    """Read the bounded existing model slot independently of stock pilot opt-in."""
    from trading_intelligence_v6 import read_current_model
    return summarize(read_current_model(root),rows,now,control,paper=paper)
