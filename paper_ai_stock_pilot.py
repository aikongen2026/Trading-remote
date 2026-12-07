"""Owner-authorized, restrictive Alpaca PAPER stock pilot.
No broker client, no order submission, no change to risk or ownership gates.
Use predeclared technical-only entry model, never the flat-entry model for exits.
"""
import math
import re
from pathlib import Path
from trading_intelligence_v6 import VERSION,MODEL_FILE,TECHNICAL_FEATURES,num,epoch,read_current_model,predict
from ai_payoff_research import outside_support

PAPER_BASE='https://paper-api.alpaca.markets'
FIELDS=('technical_score','mtf_score','relative_strength','spread_bps','estimated_rt_cost_bps')
MAX_AGE=24*3600
MIN_SELECTED=30
MIN_DAYS=5
ENTRY_MODES=('guarded','legacy_strict','legacy_paper_research')
MANUAL_ENTRY_MODES=('legacy_strict','legacy_paper_research')

def enabled(requested,paper,base):
    if requested and (paper is not True or str(base).rstrip('/')!=PAPER_BASE):
        raise RuntimeError('AI_PILOT_PAPER_ONLY')
    return bool(requested)

def stock_entry_mode(requested,active,paper,base):
    """Manual policy selection, never an automatic fallback on a failed fit."""
    mode=str(requested or 'guarded').strip().lower()
    if mode not in ENTRY_MODES:
        raise RuntimeError('UNKNOWN_STOCK_ENTRY_MODE')
    if mode in MANUAL_ENTRY_MODES and (active is not True or paper is not True
                                        or str(base).rstrip('/')!=PAPER_BASE):
        raise RuntimeError('MANUAL_STOCK_ENTRY_PAPER_ONLY')
    return mode


def entry_admission(candidate,regular_market_open,plan,*,entry_mode='guarded'):
    """Explicit strategy selection; preserve regular session and existing plan gates."""
    if (entry_mode not in ENTRY_MODES or candidate.get('allowed') is not True
            or regular_market_open is not True or plan is None or plan.allowed is not True):
        return False
    if plan.strict_allowed is True and plan.entry_policy=='strict':
        return True
    # Only the explicitly selected original bounded PAPER research policy.
    # Its full ProfitEngine checks and downstream order controls still apply.
    # Never use an unvalidated AI prediction to grant this permission.
    qty=getattr(plan,'qty',None)
    return (entry_mode=='legacy_paper_research'
            and candidate.get('state')=='LEGACY_PAPER_RESEARCH_CANDIDATE'
            and plan.strict_allowed is False and plan.entry_policy=='paper_stock_exploration'
            and getattr(plan,'market',None)=='STOCK'
            and type(qty) in (float,int) and math.isfinite(qty) and qty==1)


def wait(reason,p=None):
    return {'allowed':False,'state':'WAIT_AI_'+reason,'p':p}

def ready(data,kind,now):
    if not isinstance(data,dict) or data.get('mode')!='PAPER_SHADOW_ONLY' or data.get('order_authority') is not False:
        return None,'MODEL_UNAVAILABLE'
    if data.get('version')!=VERSION: return None,'MODEL_VERSION'
    t=epoch(data.get('asof'))
    if t is None or not 0<=now-t<=MAX_AGE: return None,'MODEL_STALE'
    if not re.fullmatch('[a-f0-9]{16}',str(data.get('model_id') or '')): return None,'MODEL_ID'
    models=data.get('models') or {}
    if not isinstance(models,dict): return None,'MODEL_SCHEMA'
    if kind=='ENTRY':
        entry=models.get('pilot_stock')
        target='net_mark'
    else:
        entry=models.get('exit_stock')
        target='exit_mark'
    source=(data.get('sources') or {}).get('decisions') or {}
    if source.get('partial') is not False or source.get('state')!='SAMPLED':
        return None,'INCOMPLETE_SOURCE'
    if kind=='EXIT' and (source.get('broker_held_coverage') or {}).get('partial') is True:
        return None,'INCOMPLETE_EXIT_SOURCE'
    if not isinstance(entry,dict) or entry.get('state')!='TRAINED_SHADOW' or entry.get('target')!=target:
        return None,'INSUFFICIENT_EVIDENCE'
    if entry.get('features')!=list(TECHNICAL_FEATURES): return None,'MODEL_SCHEMA'
    model=entry.get('model')
    if not isinstance(model,dict): return None,'MODEL_SCHEMA'
    for k in ('means','scales','weights'):
        a=model.get(k)
        if not isinstance(a,list) or len(a)!=len(FIELDS) or any(type(v) not in (int,float) or num(v) is None for v in a):
            return None,'MODEL_SCHEMA'
    if any(v<=0 for v in model['scales']) or type(model.get('bias')) not in (int,float) or num(model.get('bias')) is None:
        return None,'MODEL_SCHEMA'
    # Later chronological observations and conservative stress, never a
    # high probability alone. This is limited experimental admission, not
    # proof of superior execution or authorization for live trading.
    v=entry.get('payoff_validation') or {}
    policy=v.get('development_policy') or {}
    supported=(v.get('policies') or {}).get('payoff_supported') or {}
    threshold=num(policy.get('probability_threshold'))
    brier=num(entry.get('brier')); baseline=num(entry.get('baseline_brier'))
    n=num(supported.get('selected')); days=num(supported.get('days'))
    net=num(supported.get('mean_net_mark_bps')); stress=num(supported.get('mean_per_opportunity_extra_25bp'))
    if (threshold is None or not .6<=threshold<=1 or n is None or n<MIN_SELECTED or
            days is None or days<MIN_DAYS or net is None or net<=25 or stress is None or stress<=0 or
            brier is None or baseline is None or not 0<=brier<baseline<=1):
        return None,'INSUFFICIENT_VALIDATION'
    return (model,threshold),'READY'

def validation_detail(data,kind):
    """Report why an opted-in pilot is waiting, without relaxing any gate."""
    models=data.get('models') or {}
    m=models.get('pilot_stock' if kind=='ENTRY' else 'exit_stock') or {}
    v=m.get('payoff_validation') or {}
    supported=(v.get('policies') or {}).get('payoff_supported') or {}
    return {'samples':m.get('samples'),'development':m.get('development'),'holdout':m.get('holdout'),
            'selected':supported.get('selected'),'required_selected':MIN_SELECTED,
            'days':supported.get('days'),'required_days':MIN_DAYS,
            'mean_net_mark_bps':supported.get('mean_net_mark_bps'),'required_net_bps_exclusive':25,
            'stress_per_opportunity_bps':supported.get('mean_per_opportunity_extra_25bp'),
            'brier':m.get('brier'),'baseline_brier':m.get('baseline_brier'),
            'probability_threshold':(v.get('development_policy') or {}).get('probability_threshold')}

class PaperStockPilot:
    def __init__(self,root,active,*,entry_mode='guarded'):
        if entry_mode not in ENTRY_MODES or (entry_mode in MANUAL_ENTRY_MODES and active is not True):
            raise RuntimeError('INVALID_STOCK_ENTRY_MODE')
        self.root=Path(root);self.active=active;self.entry_mode=entry_mode
        self.data={};self.last_read=-math.inf

    def refresh(self,now):
        if self.active and (now<self.last_read or now-self.last_read>=15):
            self.data=read_current_model(self.root)
            self.last_read=now

    def status(self,now):
        if not self.active: return {'mode':'LEGACY','requested':False}
        self.refresh(now)
        manual=self.entry_mode in MANUAL_ENTRY_MODES
        modes={'legacy_strict':'LEGACY_STRICT_PAPER','legacy_paper_research':'LEGACY_PAPER_RESEARCH','guarded':'AI_PAPER_GUARDED'}
        readiness={'legacy_strict':'LEGACY_STRICT_SELECTED','legacy_paper_research':'LEGACY_PAPER_RESEARCH_SELECTED'}
        return {'mode':modes[self.entry_mode],
                'requested':True,'entry_mode':self.entry_mode,
                'entry_readiness':readiness[self.entry_mode] if manual else ready(self.data,'ENTRY',now)[1],
                'research_entry_readiness':ready(self.data,'ENTRY',now)[1],
                'exit_readiness':ready(self.data,'EXIT',now)[1],
                'fitted_version':self.data.get('version'),'model_id':self.data.get('model_id'),
                'model_storage':self.data.get('storage_mode'),'entry_validation':validation_detail(self.data,'ENTRY'),
                'exit_validation':validation_detail(self.data,'EXIT'),
                'max_shares_per_new_entry':1,'legacy_protection':True,'no_legacy_entry_fallback':True}

    def decide(self,kind,row,now):
        if not self.active: return {'allowed':True,'state':'LEGACY','p':None}
        if kind not in ('ENTRY','EXIT'):
            return wait('INPUT')
        if kind=='ENTRY' and self.entry_mode in MANUAL_ENTRY_MODES:
            qty=num(row.get('pos_qty')); sig=num(row.get('signal')); qt=epoch(row.get('quote_time'))
            dbg=row.get('debug') or {}; age=num(dbg.get('quote_age_sec'))
            if (qty is None or abs(qty)>1e-9 or sig is None or sig<=0 or qt is None
                    or not -2<=now-qt<=20 or age is None or not 0<=age<=20):
                return wait('INPUT')
            # Explicit original strategy candidate, not a model approval or order.
            state=('LEGACY_PAPER_RESEARCH_CANDIDATE' if self.entry_mode=='legacy_paper_research'
                   else 'LEGACY_STRICT_CANDIDATE')
            return {'allowed':True,'state':state,'p':None}
        self.refresh(now)
        prepared,reason=ready(self.data,kind,now)
        if prepared is None: return wait(reason)
        qty=num(row.get('pos_qty')); sig=num(row.get('signal')); qt=epoch(row.get('quote_time'))
        dbg=row.get('debug') or {};age=num(dbg.get('quote_age_sec'))
        if (qty is None or sig is None or qt is None or not -2<=now-qt<=20 or age is None or not 0<=age<=20
                or (kind=='ENTRY' and (abs(qty)>1e-9 or sig<=0)) or (kind=='EXIT' and qty<=0)):
            return wait('INPUT')
        x=[num(dbg.get(k)) for k in FIELDS]
        if any(v is None or abs(v)>1e5 for v in x) or not 0<=x[-1]<=2000 or x[-2]<0:
            return wait('INPUT')
        model,threshold=prepared
        if outside_support(model,x): return wait('OUTSIDE_SUPPORT')
        prob=predict(model,x)
        if prob<threshold: return wait('PAYOFF',round(prob,6))
        return {'allowed':True,'state':'AI_'+kind+'_CANDIDATE','p':round(prob,6),'model_id':self.data['model_id']}

def owned_pilot_position(symbol,pos,plan,orders,open_orders):
    """Only a currently reconciled full lot from this pilot, not inferred ownership."""
    from runtime_audit import recover_stock_entry
    from execution_guard import flatten_orders,OPEN_STATUSES
    try:
        marker=plan.get('ai_stock_pilot') or {}
        if marker.get('mode')!='AI_PAPER_GUARDED': return False
        started,entry=recover_stock_entry(symbol,pos,orders,plan)
        if started is None or not entry: return False
        cid=str(entry.get('client_order_id') or '')
        oid=str(entry.get('id') or '')
        if not cid.startswith('tbe-') or cid!=plan.get('entry_client_order_id') or not oid or oid!=str(plan.get('order_id') or ''):
            return False
        qty=num(pos.get('qty'));fill=num(entry.get('filled_qty'))
        if qty is None or fill is None or qty<=0 or abs(qty-fill)>1e-8: return False
        # Refuse an AI exit if any independent open order is present. Bracket
        # leg IDs from the reconciled entry are the only allowed sell orders.
        legs={str(o.get('id') or '') for o in flatten_orders(entry.get('legs') or [])}
        legs.discard('')
        for o in flatten_orders(list(orders or [])+list(open_orders or [])):
            if str(o.get('symbol') or '').upper()!=symbol or str(o.get('status') or '').lower() not in OPEN_STATUSES: continue
            if str(o.get('id') or '') not in legs or str(o.get('side') or '').lower()!='sell':
                return False
        return True
    except (TypeError,ValueError,KeyError,AttributeError,OverflowError):
        return False
