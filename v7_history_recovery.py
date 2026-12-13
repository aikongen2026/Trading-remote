"""Bounded research-only recovery of preselected, missing V7 minute windows.

Use the original local audit first; only genuine gaps are recoverable.
Keep full provider windows separate, check every overlapping observed bar,
and archive responses (including incomplete windows) before using them.
Never select by payoff, replace conflicting observations or submit orders.
"""
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from paper_research import clean_bars
from research_archive import NAME, append

KIND = 'v7_price_window'
MAX_PER_COHORT = 4
MAX_CALLS = 16
MAX_SECONDS = 20.
MAX_PAYLOAD = 32768


def window_index(rows, at, n, now):
    if not isinstance(rows,list) or len(rows)>2*n:
        raise ValueError('window_rows')
    index={}
    for row in rows:
        if not isinstance(row,dict):
            raise ValueError('window_row')
        cleaned=clean_bars([row],now=now,limit=1)
        if len(cleaned)!=1:
            raise ValueError('window_bar')
        b=cleaned[0]
        t=b['t']
        if not at<=t<at+n*60 or (t-at)%60 or (t in index and index[t]!=b):
            raise ValueError('window_conflict')
        index[t]=b
    return index


def checked_window(index, observed, at, n):
    """Return the same complete-window eligibility plus a bounded reason code."""
    if not index:
        return None,'empty'
    if any(t in index and index[t]!=bar for t,bar in observed.items()):
        return None,'conflict'
    if any(b['v']<=0 for b in index.values()):
        return None,'zero_volume'
    if (len(index)!=n or any(t not in index for t in observed)
            or any(at+i*60 not in index for i in range(n))):
        return None,'gap'
    return [index[at+i*60] for i in range(n)],None


def cached_window_index(db,feed,symbol,at,n,now):
    """Read and authenticate the immutable response; empty is distinct."""
    key=f'{feed}:{symbol}:{at}:{n}'
    cached=db.execute(
        "SELECT digest,substr(payload,1,?) FROM records WHERE kind=? AND record_key=? LIMIT 2",
        (MAX_PAYLOAD+1,KIND,key)).fetchall()
    if not cached:
        return None
    if len(cached)!=1:
        raise ValueError('history_cache_conflict')
    digest,raw=cached[0]
    if len(raw)>MAX_PAYLOAD or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError('history_cache_digest')
    data=json.loads(raw)
    if (data.get('feed'),data.get('symbol'),data.get('start'),data.get('minutes'))!=(feed,symbol,at,n):
        raise ValueError('history_cache_identity')
    return window_index(data.get('bars'),at,n,now)


def compatible(index, observed, at, n):
    """Compare every observed minute before using an entire alternative path."""
    return checked_window(index,observed,at,n)[0]


def fetch_alpaca_window(cfg, feed, symbol, at, n):
    """One exact, nonblocking-budget REST request; no pagination or retries."""
    from trading_bot import AlpacaRest
    from trading_intelligence_v6 import iso
    from market_learning import UNIVERSE
    if (cfg.paper is not True or cfg.trading_base.rstrip('/')!='https://paper-api.alpaca.markets'
            or cfg.data_base.rstrip('/')!='https://data.alpaca.markets'
            or AlpacaRest._api_budget is None or type(n) is not int or not 1<=n<=60
            or type(at) is not int or at%60 or at+n*60>time.time()-120):
        raise ValueError('history_scope')
    params={'symbols':symbol,'timeframe':'1Min','start':iso(at),
            'end':iso(at+n*60-1),'limit':n+1,'sort':'asc'}
    if feed=='iex' and re.fullmatch(r'[A-Z0-9._-]{1,30}',symbol):
        url='https://data.alpaca.markets/v2/stocks/bars'
        params.update(feed='iex',adjustment='raw')
    elif feed=='crypto' and symbol in UNIVERSE:
        url='https://data.alpaca.markets/v1beta3/crypto/us/bars'
    else:
        raise ValueError('history_feed')
    api=AlpacaRest(cfg)
    try:
        data=api._req('GET',url,params=params,timeout=(2,3),budget_reserve=20)
    finally:
        api.s.close()
    if (not isinstance(data,dict) or data.get('next_page_token')
            or not isinstance(data.get('bars'),dict)
            or any(k!=symbol for k in data['bars'])):
        raise ValueError('history_response')
    rows=data['bars'].get(symbol,[])
    if not isinstance(rows,list) or len(rows)>n:
        raise ValueError('history_response_rows')
    return rows


class Recovery:
    def __init__(self,root,now,fetch=None,*,memory_ok=lambda:True):
        self.root=Path(root)
        self.now=now
        self.fetch=fetch
        self.memory_ok=memory_ok
        self.queued=defaultdict(list)
        self.counts=Counter()

    def offer(self,feed,symbol,candidate,observed,deadline):
        """Read known immutable responses and explicit REST crypto archive.

        A genuinely missing minute may be supplemented by an entire same-feed
        window, not by merging fragments. Invalid primary evidence is never
        sent here. No network inside the bounded audit reader.
        """
        from trading_intelligence_v6 import readonly
        _,at,kind,_,g,_,held=candidate
        n=held['minutes'] if held else g['minutes']
        at=int(at)
        if (not 1<=n<=60 or at%60 or len(observed)>=n
                or any(b['v']<=0 for b in observed.values())):
            return None
        key=f'{feed}:{symbol}:{at}:{n}'
        cached_gap=False
        path=self.root/NAME
        if path.is_file():
            try:
                if path.is_symlink() or time.monotonic()>=deadline or not self.memory_ok():
                    return None
                with closing(readonly(path,deadline)) as db:
                    index=cached_window_index(db,feed,symbol,at,n,self.now)
                    if index is not None:
                        bars,reason=checked_window(index,observed,at,n)
                        self.counts['cached_complete' if bars else 'cached_unusable']+=1
                        if reason:
                            self.counts['cached_reject_'+reason]+=1
                        if bars is not None or feed!='crypto' or reason not in ('empty','gap'):
                            return bars
                        # A historical empty/partial response prevents another
                        # network request, but must not hide a later complete
                        # explicitly sourced REST archive. Keep every known
                        # minute for corroboration; do not merge fragments into
                        # a label or replace conflicting/non-traded evidence.
                        cached_gap=True
                        observed={**observed,**index}
                    if feed=='crypto':
                        rows=db.execute(
                            "SELECT t,o,h,l,c,v FROM crypto_bars WHERE source='crypto_rest_backfill' "
                            "AND symbol=? AND t>=? AND t<? ORDER BY t LIMIT ?",
                            (symbol,at,at+n*60,2*n+1)).fetchall()
                        if rows:
                            index=window_index([dict(r) for r in rows],at,n,self.now)
                            # Conflicting or non-traded recorded bars cannot be
                            # replaced by a new provider revision.
                            bars,reason=checked_window(index,observed,at,n)
                            if reason in ('conflict','zero_volume'):
                                self.counts['archive_conflict_or_zero_volume']+=1
                                self.counts['archive_reject_'+reason]+=1
                                return None
                            if bars:
                                self.counts['existing_rest_archive_complete']+=1
                                if cached_gap:
                                    self.counts['cached_gap_rest_archive_complete']+=1
                                return bars
                            # Preserve all known evidence for the corroboration
                            # check, but never concatenate it into a label.
                            observed={**observed,**index}
            except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
                self.counts['archive_unusable']+=1
                return None
        if cached_gap:
            self.counts['cached_gap_rest_archive_incomplete']+=1
            return None
        group=(feed,kind)
        if self.fetch is not None and len(self.queued[group])<MAX_PER_COHORT:
            self.queued[group].append((key,feed,symbol,candidate,dict(observed),at,n))
            self.counts['queued']+=1
        return None

    def reference_window(self,symbol,candidate,observed,deadline):
        """Recover only a corroborated same-feed endpoint window; no network.

        Both endpoints must exist in one source. All known observations must
        agree. Missing interior minutes or zero volume are usable solely as
        indicative endpoint marks, never as a strict plan or execution label.
        """
        from trading_intelligence_v6 import readonly
        from market_learning import UNIVERSE
        _,at,_,_,g,_,held=candidate
        n=held['minutes'] if held else g['minutes']
        if (symbol not in UNIVERSE or type(n) is not int or not 1<=n<=60
                or at%60 or at+n*60>self.now
                or (at in observed and at+(n-1)*60 in observed)):
            return None
        at=int(at)
        path=self.root/NAME
        if not path.is_file() or path.is_symlink():
            return None
        def conflict(index,known):
            return any(t in index and index[t]!=b for t,b in known.items())
        def complete(index,known):
            return (at in index and at+(n-1)*60 in index
                    and all(t in index and index[t]==b for t,b in known.items()))
        try:
            if time.monotonic()>=deadline or not self.memory_ok():
                return None
            with closing(readonly(path,deadline)) as db:
                cached=cached_window_index(db,'crypto',symbol,at,n,self.now)
                if cached is not None:
                    if conflict(cached,observed):
                        self.counts['reference_archive_conflict']+=1
                        return None
                    if complete(cached,observed):
                        self.counts['reference_cached_complete']+=1
                        return cached
                    observed={**observed,**cached}
                if time.monotonic()>=deadline or not self.memory_ok():
                    return None
                rows=db.execute(
                    "SELECT t,o,h,l,c,v FROM crypto_bars WHERE source='crypto_rest_backfill' "
                    "AND symbol=? AND t>=? AND t<? ORDER BY t LIMIT ?",
                    (symbol,at,at+n*60,2*n+1)).fetchall()
                index=window_index([dict(r) for r in rows],at,n,self.now)
                if conflict(index,observed):
                    self.counts['reference_archive_conflict']+=1
                    return None
                if complete(index,observed):
                    self.counts['reference_rest_complete']+=1
                    return index
                self.counts['reference_archive_incomplete']+=1
        except (sqlite3.Error,OSError,ValueError,TypeError,KeyError,AttributeError,OverflowError):
            self.counts['reference_archive_unusable']+=1
        return None

    def apply(self,groups,coverage):
        """Use the existing training admission, separate from audit deadlines."""
        from resource_policy import disk_budget
        from render_usage_guard import read_usage
        from v7_plan_learning import path_label
        deadline=time.monotonic()+MAX_SECONDS
        responses={}
        for offset in range(MAX_PER_COHORT):
            for cohort in sorted(self.queued):
                items=self.queued[cohort]
                if offset>=len(items):
                    continue
                if (time.monotonic()>=deadline or not self.memory_ok()
                        or self.counts['requests']>=MAX_CALLS
                        or not disk_budget(self.root,refresh=True).get('telemetry_allowed')
                        or read_usage(self.root/'render_usage.json').get('policy') not in {'NORMAL','WARN','UNMETERED'}):
                    self.counts['deferred']+=1
                    return dict(self.counts)
                key,feed,symbol,candidate,observed,at,n=items[offset]
                try:
                    if key not in responses:
                        self.counts['requests']+=1
                        index=window_index(self.fetch(feed,symbol,at,n),at,n,self.now)
                        if not self.memory_ok() or not disk_budget(self.root,refresh=True).get('telemetry_allowed'):
                            self.counts['deferred']+=1
                            return dict(self.counts)
                        # Archive the provider's entire response even if it is
                        # incomplete; don't spend repeated requests on the same
                        # market-data gap. The active audit DB stays untouched.
                        append(self.root,KIND,key,{'feed':feed,'symbol':symbol,'start':at,
                            'minutes':n,'bars':list(index.values())},immutable=True,now=self.now)
                        responses[key]=index
                    index=responses[key]
                    bars,reason=checked_window(index,observed,at,n)
                    t,_,kind,x,g,cost,held=candidate
                    result=path_label(bars,at,g,cost,held=held) if bars else None
                    if result is None:
                        self.counts['provider_unusable']+=1
                        self.counts['provider_reject_'+(reason or 'label')]+=1
                        continue
                    market='STOCK' if feed=='iex' else 'CRYPTO'
                    cov=coverage[market]
                    cov[kind+'_missing']-=1
                    cov[kind+'_'+result['outcome']]+=1
                    groups[market][kind].append((t,x,result['net_bps'],result['outcome']))
                    self.counts['provider_complete']+=1
                except Exception as exc:
                    # Includes quota/circuit/auth/network refusal. No retry
                    # or alternate provider; don't log credential-shaped text.
                    self.counts['provider_deferred']+=1
                    return {**dict(self.counts),'error_type':type(exc).__name__}
        return dict(self.counts)
