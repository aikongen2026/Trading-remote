"""Read-only world-panel context. No execution inputs or order authority."""
from __future__ import annotations
import math
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from global_intelligence import PROXIES

UTC=timezone.utc
CURRENT_MAX_AGE=900
DELAYED_MAX_AGE=2700


def context_symbols():
    return tuple(sorted(set(PROXIES)|{'XLK','XLF','XLI','XLB','XLY'}))


def _time(value):
    try:
        if not isinstance(value,str) or len(value)>80:
            return None
        t=datetime.fromisoformat(value.replace('Z','+00:00'))
        return t.astimezone(UTC) if t.tzinfo is not None else None
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def _number(value):
    if type(value) not in (float,int):
        return None
    return value if math.isfinite(value) else None


def context_cutoff(now):
    at=now-timedelta(minutes=16)
    return at.replace(minute=(at.minute//5)*5,second=0,microsecond=0)


def delayed_rows(bars,cutoff,symbols):
    if not isinstance(bars,dict):
        raise ValueError('CONTEXT_INVALID_RESPONSE')
    result={}
    for sym in symbols:
        rows=bars.get(sym,[])
        if not isinstance(rows,list) or len(rows)>32:
            continue
        valid={}
        conflict=False
        for row in rows:
            if not isinstance(row,dict):
                continue
            at=_time(row.get('t'))
            c=_number(row.get('c'))
            if (at is None or c is None or c<=0 or at.minute%5 or at.second or at.microsecond
                    or not cutoff-timedelta(minutes=90)<=at
                    or at+timedelta(minutes=5)>cutoff):
                continue
            if at in valid and valid[at]!=c:
                conflict=True
                break
            valid[at]=c
        selected=sorted(valid.items())[-13:]
        if conflict or len(selected)<2:
            continue
        first,last=selected[0],selected[-1]
        start=first[0]+timedelta(minutes=5)
        end=last[0]+timedelta(minutes=5)
        value=last[1]/first[1]-1.
        if math.isfinite(value):
            result[sym]={'return':value,'asof':end.isoformat(),
                         'window':{'start':start.isoformat(),'end':end.isoformat(),
                                   'minutes':(end-start).total_seconds()/60,'bars':len(selected)}}
    return result


def display_context(returns,times,windows,delayed,now,feed):
    rows={}
    coverage=dict(current=0,delayed=0,historical=0,missing=0,total=len(context_symbols()))
    for sym in context_symbols():
        options=[]
        at=_time(times.get(sym))
        val=_number(returns.get(sym))
        if at is not None and val is not None and at<=now:
            options.append({'return':val,'asof':at.isoformat(),'window':dict(windows.get(sym) or {}),'feed':feed})
        old=delayed.get(sym) or {}
        at=_time(old.get('asof'))
        val=_number(old.get('return'))
        if at is not None and val is not None and (now-at).total_seconds()>=900:
            options.append({'return':val,'asof':at.isoformat(),'window':dict(old.get('window') or {}),
                            'feed':'sip','delayed_context':True})
        current=[x for x in options if not x.get('delayed_context') and x['feed'] in {'iex','sip'}
                 and (now-_time(x['asof'])).total_seconds()<=CURRENT_MAX_AGE]
        if current:
            row=max(current,key=lambda x:x['asof'])
            state='CURRENT'
        elif options:
            row=max(options,key=lambda x:x['asof'])
            age=(now-_time(row['asof'])).total_seconds()
            state=('SIP_DELAYED' if row.get('delayed_context') and age<=DELAYED_MAX_AGE
                   else 'HISTORICAL')
        else:
            row={'return':None,'asof':None,'window':{},'feed':None}
            state='MISSING'
        rows[sym]={**row,'state':state}
        coverage[{'CURRENT':'current','SIP_DELAYED':'delayed','HISTORICAL':'historical','MISSING':'missing'}[state]]+=1
    return {'asof':now.isoformat(),'rows':rows,'coverage':coverage,
            'purpose':'DISPLAY_ONLY','order_authority':False}


def upcoming_calendar(rows,now):
    """Keep date-only entries as dates, not invented midnight event times."""
    valid=[]
    today=now.astimezone(ZoneInfo('America/New_York')).date().isoformat()
    for row in rows:
        if not isinstance(row,dict) or not isinstance(row.get('at'),str):
            continue
        at=row['at']
        if len(at)==10:
            try:
                datetime.strptime(at,'%Y-%m-%d')
            except ValueError:
                continue
            if at>=today:
                valid.append(row)
        else:
            t=_time(at)
            if t is not None and t>=now-timedelta(hours=1):
                valid.append(row)
    return sorted(valid,key=lambda row:row['at'])[:30]
