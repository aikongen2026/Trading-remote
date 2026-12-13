"""Bounded supplementary PAPER activity reads; never invent a fee or fill.

Original account activities remain archived unchanged. The type-specific
endpoint may supply fields missing from an all-activities response. A match
requires the exact activity ID/type and agreement of every shared accounting
field. Missing basis remains missing if the broker cannot supply it.
"""
from collections import Counter,defaultdict
from datetime import datetime,timedelta,timezone
import time
from symbol_pnl import canonical_symbol,_date,_number,cash_crypto_fee,SHORT_SIDES

PAPER_BASE='https://paper-api.alpaca.markets'
FIELDS=('symbol','side','transaction_time','date','created_at','qty','price',
        'net_amount','order_id','asset_class','currency','price_currency',
        'activity_sub_type','status','type','event','execution_type','group_id')
NUMERIC={'qty','price','net_amount'}
TIMES={'transaction_time','created_at'}


def present(value):
    return value is not None and value!=''


def kind(row):
    return str(row.get('activity_type') or '').upper()


def fill_issues(row):
    issues=[]
    if not row.get('id'):issues.append('MISSING_ID')
    if not canonical_symbol(row.get('symbol')):issues.append('MISSING_OR_INVALID_SYMBOL')
    if _date(row.get('transaction_time')) is None:issues.append('MISSING_OR_INVALID_EXECUTION_TIME')
    side=str(row.get('side') or '').lower()
    if side not in ({'buy','sell'}|SHORT_SIDES):
        issues.append('MISSING_OR_UNSUPPORTED_SIDE')
    for k in ('qty','price'):
        value=_number(row.get(k))
        if value is None or value<=0:issues.append('INVALID_'+k.upper())
    return issues


def missing_fields(row):
    if kind(row)=='CFEE' and not canonical_symbol(row.get('symbol')):
        return not cash_crypto_fee(row)
    return kind(row)=='FILL' and bool(fill_issues(row))


def comparable(field,value):
    if field in NUMERIC:return _number(value)
    if field in TIMES:return _date(value)
    if field=='symbol':return canonical_symbol(value)
    if field in ('side','asset_class','currency','price_currency','status','type','event','execution_type','activity_sub_type'):
        return str(value).casefold()
    return value


def merge_same_activity(original,extra):
    """Enrich only absent values; reject conflicting/revised evidence."""
    if not isinstance(extra,dict) or not original.get('id') or original.get('id')!=extra.get('id') or kind(original)!=kind(extra):
        return None
    merged=dict(original)
    for field in FIELDS:
        left,right=original.get(field),extra.get(field)
        if present(left) and present(right):
            a,b=comparable(field,left),comparable(field,right)
            if a is None or b is None or a!=b:return None
        elif not present(left) and present(right):
            merged[field]=right
    return merged


def input_diagnostics(rows):
    """Counts only; never emit raw activities, identifiers or provider text."""
    invalid=defaultdict(Counter);fees=Counter();short_sides=0
    for row in rows:
        if not isinstance(row,dict):continue
        if kind(row)=='FILL':
            short_sides+=int(str(row.get('side') or '').lower() in SHORT_SIDES)
            issues=fill_issues(row)
            if issues:
                symbol=canonical_symbol(row.get('symbol')) or 'UNSCOPED'
                if symbol in invalid or len(invalid)<32:invalid[symbol].update(issues)
        elif kind(row)=='CFEE':
            fees['count']+=1
            fees['cash_only_usd']+=int(cash_crypto_fee(row))
            for k in ('symbol','qty','price','net_amount','currency','order_id','group_id','transaction_time','date'):
                fees['with_'+k]+=int(present(row.get(k)))
            q=_number(row.get('qty'))
            fees['negative_qty']+=int(q is not None and q<0)
    return {'invalid_fills':{s:dict(v) for s,v in invalid.items()},
            'documented_short_side_rows':short_sides,'crypto_fee_field_coverage':dict(fees)}


class ActivityRecovery:
    def __init__(self):
        self.next_read=0.
        self.candidates={}
        self.last_state='NOT_NEEDED'

    def enrich(self,api,rows,cutoff,*,clock=time.monotonic):
        targets=[r for r in rows if isinstance(r,dict) and r.get('id') and missing_fields(r)]
        diag={'target_rows':len(targets),'requests':0,'enriched_rows':0,'conflicts':0,'state':'NOT_NEEDED'}
        if not targets:return rows,diag
        cfg=getattr(api,'cfg',None)
        if getattr(cfg,'paper',None) is not True or getattr(cfg,'trading_base',None)!=PAPER_BASE:
            diag['state']='PAPER_ENDPOINT_UNVERIFIED';return rows,diag
        now=clock()
        if now>=self.next_read:
            self.next_read=now+6*3600
            self.candidates={}
            self.last_state='READ_ATTEMPTED'
            for activity_type in ('CFEE','FILL'):
                selected=[r for r in targets if kind(r)==activity_type][:100]
                if not selected:continue
                params={'direction':'desc','page_size':100,
                        'after':(cutoff-timedelta(days=35)).isoformat(),
                        'until':cutoff.isoformat()}
                # For an older invalid execution a narrow date window helps
                # locate the exact row without extra pagination.
                if activity_type=='FILL':
                    stamps=[_date(r.get('transaction_time') or r.get('created_at')) for r in selected]
                    stamps=[t for t in stamps if t is not None]
                    if stamps:
                        stamp=max(stamps)
                        params['after']=max(cutoff-timedelta(days=35),stamp-timedelta(days=1)).isoformat()
                        params['until']=min(cutoff,stamp+timedelta(days=1)).isoformat()
                wanted={r['id'] for r in selected}
                diag['requests']+=1
                try:
                    page=api._req('GET',PAPER_BASE+'/v2/account/activities/'+activity_type,params=params)
                    if not isinstance(page,list) or len(page)>100:raise ValueError('response_budget')
                    for row in page:
                        if not isinstance(row,dict) or row.get('id') not in wanted or kind(row)!=activity_type:continue
                        safe={k:row[k] for k in ('id','activity_type',*FIELDS) if k in row}
                        identity=row['id']
                        if identity in self.candidates and self.candidates[identity]!=safe:
                            self.candidates[identity]=None
                        else:self.candidates[identity]=safe
                except Exception:
                    self.last_state='READ_DEGRADED'
        result=[]
        for row in rows:
            if not isinstance(row,dict) or not missing_fields(row) or row.get('id') not in self.candidates:
                result.append(row);continue
            merged=merge_same_activity(row,self.candidates[row['id']])
            if merged is None:
                diag['conflicts']+=1;result.append(row)
            else:
                diag['enriched_rows']+=int(merged!=row);result.append(merged)
        diag['state']=self.last_state
        return result,diag
