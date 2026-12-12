"""Bounded, read-only USD spot universe research for the existing PAPER AI.

Use the current PAPER catalog and Alpaca US feed. Freeze observations and
fixed-policy choices before their later bid/ask mark; never send orders.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import time

from market_learning import FIXED, FEE, SLIPPAGE_BPS, STRESS, features, select, quote_net, compare, number
from paper_research import clean_bars, timestamp
from memory_runtime import HEAVY_WORK_LOCK

VERSION = "crypto-usd-universe-v1"
PERIOD = 1800
EXIT_GRACE = 120
MAX_SYMBOLS = 64
BATCH_SIZE = 16
CAPACITY = 336
MAX_RECORD = 64 * 1024
MAX_RESPONSE = 512 * 1024
MAX_SCAN_BYTES = 2 * 1024 * 1024
CATALOG_INTERVAL = 6 * 3600
CATALOG_URL = "https://paper-api.alpaca.markets/v2/assets"
BARS_URL = "https://data.alpaca.markets/v1beta3/crypto/us/bars"
QUOTES_URL = "https://data.alpaca.markets/v1beta3/crypto/us/latest/quotes"
SYMBOL = re.compile(r"[A-Z0-9]{1,20}/USD\Z")
SPOT_SYMBOL = re.compile(r"[A-Z0-9]{1,20}/[A-Z0-9]{1,20}\Z")
MAX_CATALOG = 256
CATALOG_CONTEXT_VERSION = "crypto-catalog-context-v1"
STABLECOINS = frozenset({"USDC/USD", "USDT/USD", "USDG/USD", "DAI/USD", "PYUSD/USD", "USDP/USD", "TUSD/USD", "FDUSD/USD"})
POLICIES = ("cash", "btc_reference", *FIXED)
CORE_POLICIES = tuple("core_"+p for p in FIXED)


class ResearchDeferred(RuntimeError):
    def __init__(self, reason, retry=60):
        super().__init__(reason)
        self.reason = reason
        self.retry = min(3600, max(60, int(retry)))


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def catalog_symbols(raw, *, all_pairs=False):
    if not isinstance(raw, list) or len(raw)>2048 or not all(isinstance(x,dict) for x in raw):
        raise ResearchDeferred("CATALOG_INVALID")
    symbols=sorted({r["symbol"] for r in raw
                    if isinstance(r.get("symbol"),str) and (SPOT_SYMBOL if all_pairs else SYMBOL).fullmatch(r["symbol"])
                    and r.get("class",r.get("asset_class"))=="crypto"
                    and r.get("status")=="active" and r.get("tradable") is True})
    if not symbols:
        raise ResearchDeferred("CATALOG_EMPTY")
    if all_pairs and len(symbols)>MAX_CATALOG:
        raise ResearchDeferred("CATALOG_CAPACITY")
    return symbols


def choose_symbols(catalog, configured, rotation):
    core=sorted(set(catalog).intersection(configured))[:MAX_SYMBOLS]
    if "BTC/USD" in catalog and "BTC/USD" not in core and len(core)<MAX_SYMBOLS:
        core.append("BTC/USD")
    extra=sorted(set(catalog)-set(core))
    n=min(len(extra),MAX_SYMBOLS-len(core))
    start=int(rotation)*n % len(extra) if extra else 0
    return sorted(core+(extra+extra)[start:start+n])


def fresh_quote(raw, now):
    if not isinstance(raw,dict):
        return None
    try:
        t=timestamp(raw.get("t"))
        bid,ask=number(raw.get("bp")),number(raw.get("ap"))
        if not math.isfinite(t) or not 0<=now-t<=20 or bid is None or ask is None or not 0<bid<=ask:
            return None
        midpoint=bid+(ask-bid)/2
        spread=10000*(ask-bid)/midpoint
        if not math.isfinite(spread):
            return None
        return {"t":t,"bid":bid,"ask":ask,"spread_bps":round(spread,4),
                "bid_size":number(raw.get("bs")),"ask_size":number(raw.get("as"))}
    except (ValueError,TypeError,OverflowError,OSError):
        return None


def market_row(symbol, raw_bars, raw_quote, boundary, now, configured):
    q=fresh_quote(raw_quote,now)
    row={"symbol":symbol,"configured":bool(configured),"quote":q,"f":None,
         "trades_60m":None,"turnover_usd_60m":None,"roundtrip_cost_bps":None,
         "eligible":False,"state":"MISSING_BARS"}
    # Accept only a full completed 61-close window. Conflicting duplicate bars
    # are unknown, not a retrospectively chosen winner.
    raw_by_time={}
    conflict=False
    for raw in raw_bars if isinstance(raw_bars,list) else []:
        try:
            t=timestamp(raw.get("t"))
            if not boundary-61*60<=t<boundary:
                continue
            if t in raw_by_time and raw_by_time[t]!=raw:
                conflict=True
            raw_by_time[t]=raw
        except (ValueError,TypeError,AttributeError,OverflowError):
            continue
    bars=clean_bars(list(raw_by_time.values()),now=boundary,limit=61)
    try:
        f=features(bars,boundary) if not conflict else None
    except (ValueError,ArithmeticError,TypeError):
        f=None
    if f is not None:
        row["f"]=f
        trades=[]; turnover=[]
        for bar in bars[-60:]:
            raw=raw_by_time[bar["t"]]
            n=number(raw.get("n"))
            vw=number(raw.get("vw"))
            trades.append(int(n) if n is not None and n>=0 and n==int(n) else None)
            value=0. if bar["v"]==0 else bar["v"]*vw if vw is not None and vw>0 else None
            turnover.append(value if value is not None and math.isfinite(value) else None)
        row["trades_60m"]=sum(trades) if all(x is not None for x in trades) else None
        if all(x is not None for x in turnover) and math.isfinite(sum(turnover)):
            row["turnover_usd_60m"]=round(sum(turnover),2)
    if q is not None:
        row["roundtrip_cost_bps"]=round(q["spread_bps"]+2*FEE*10000+SLIPPAGE_BPS,3)
    if symbol in STABLECOINS:
        row["state"]="STABLECOIN_CONTEXT"
    elif q is None:
        row["state"]="MISSING_QUOTE"
    elif f is None:
        row["state"]="MISSING_BARS"
    elif f["active15"]<8:
        row["state"]="LOW_TRADE_ACTIVITY"
    elif row["trades_60m"] is None or row["turnover_usd_60m"] is None or row["trades_60m"]<f["active15"]:
        row["state"]="TRADE_EVIDENCE_UNKNOWN"
    elif q["spread_bps"]>15:
        row["state"]="WIDE_SPREAD"
    else:
        row["state"]="RESEARCH_ELIGIBLE"
        row["eligible"]=True
    return row


def catalog_context(catalog, usd_rows, cross_bars, cross_quotes, boundary, observed,
                    context_at, quote_attempted, bar_attempted, context_state):
    """Native quote units only; never include cross pairs in USD policy picks."""
    by_symbol={r["symbol"]:r for r in usd_rows}
    rows=[]
    for symbol in catalog:
        currency=symbol.split("/",1)[1]
        raw=by_symbol.get(symbol)
        quote_at=observed
        if raw is None and currency!="USD":
            # Reuse completed-window and actual-volume checks, but discard USD
            # cost and eligibility assumptions. No cross-currency comparisons.
            raw=market_row(symbol,cross_bars.get(symbol,[]),cross_quotes.get(symbol),
                           boundary,context_at,False)
            quote_at=context_at
        raw=raw or {}
        q=raw.get("quote")
        rows.append({"symbol":symbol,"quote_currency":currency,
                     "configured":bool(raw.get("configured")),
                     "quote":q,"quote_observed_at":quote_at if q else None,
                     "return_15m_bps":(raw.get("f") or {}).get("r15"),
                     "bar_boundary":boundary if raw.get("f") is not None else None,
                     "trades_60m":raw.get("trades_60m"),
                     "turnover_quote_60m":raw.get("turnover_usd_60m"),
                     "order_authority":False})
    return {"version":CATALOG_CONTEXT_VERSION,"state":context_state,
            "asof":iso(context_at),"catalog_count":len(catalog),
            "usd_count":sum(s.endswith("/USD") for s in catalog),
            "cross_count":sum(not s.endswith("/USD") for s in catalog),
            "quote_attempted_count":quote_attempted,"bar_attempted_count":bar_attempted,
            "fresh_quotes":sum(r["quote"] is not None for r in rows),
            "complete_bars":sum(r["bar_boundary"] is not None for r in rows),
            "order_authority":False,"auto_promotion":False,"rows":rows}


def freeze(rows, now, boundary, catalog_count, configured_count):
    # All strategies use the same observed candidate set, not future outcomes.
    # A partial universe is labelled, never claimed to cover missing symbols.
    inputs=[r for r in rows if r.get("f") is not None and r.get("quote") is not None]
    reference=next((r for r in inputs if r["symbol"]=="BTC/USD"),None)
    candidates=[r for r in inputs if r["eligible"]]
    coverage_complete=len(rows)==catalog_count and len(inputs)==len(rows)
    picks={}
    if reference is not None and (candidates or coverage_complete):
        picks={"cash":None,"btc_reference":"BTC/USD",
               **{p:select(candidates,p,{}) for p in FIXED}}
        # Compare the same fixed policies with and without extra candidates.
        # Do not count a missing configured input as a core strategy skip.
        core=[r for r in inputs if r["configured"]]
        if configured_count>0 and len(core)==configured_count:
            core_candidates=[r for r in core if r["eligible"]]
            picks.update({"core_"+p:select(core_candidates,p,{}) for p in FIXED})
    return {"version":VERSION,"slot":int(now//PERIOD)*PERIOD,"observed_at":now,
            "due_at":now+PERIOD,"bar_boundary":boundary,"catalog_count":catalog_count,
            "configured_count":configured_count,"rows":rows,"picks":picks,
            "coverage_complete":coverage_complete,"order_authority":False,
            "auto_promotion":False,"feed":"alpaca_crypto_us"}


def settle(window, quotes, now):
    due=window["due_at"]
    if now<due:
        raise ResearchDeferred("EXIT_NOT_DUE")
    rows=[]
    for row in window["rows"]:
        q=fresh_quote(quotes.get(row["symbol"]),now) if now<=due+EXIT_GRACE else None
        if q is not None and q["t"]<due:
            q=None
        entry=row.get("quote")
        try:
            net=quote_net(entry["ask"],q["bid"]) if entry and q else None
        except (ValueError,ArithmeticError,TypeError):
            net=None
        if net is not None and not math.isfinite(net):
            net=None
        rows.append({**row,"exit_quote":q,"net":round(net,4) if net is not None else None})
    return {**window,"rows":rows,"settled_at":now}


def key(window):
    return f"{VERSION}:{window['slot']:016d}"


def archive_window(root, phase, window, now):
    from research_archive import append, encoded
    if phase not in ("frozen","settled") or window.get("version")!=VERSION:
        raise ValueError("universe_archive_phase")
    encoded(window,MAX_RECORD)
    return append(root,"crypto_universe_"+phase,key(window),window,immutable=True,timeout=.08,now=now)


def compact(window):
    return {"slot":window["slot"],"observed_at":window["observed_at"],
            "coverage_complete":window["coverage_complete"],"picks":window["picks"],
            "shadow_trial":window.get("shadow_trial"),
            "rows":[{"symbol":r["symbol"],"eligible":r["eligible"],"net":r.get("net")} for r in window["rows"]]}


def decode(record):
    k,digest,raw=record
    if not raw or len(raw)>MAX_RECORD or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError("universe_archive_integrity")
    w=json.loads(raw)
    if w.get("version")!=VERSION or key(w)!=k or len(w["rows"])>MAX_SYMBOLS or w.get("order_authority") is not False:
        raise ValueError("universe_archive_integrity")
    return w


def load_history(root):
    from research_archive import connection, NAME
    if not (Path(root)/NAME).exists():
        return [],None
    fields="record_key,digest,substr(payload,1,?)"
    with connection(root,timeout=.08,read_only=True) as db:
        args=(MAX_RECORD+1,"crypto_universe_settled",VERSION+":%")
        history=[compact(decode(r)) for r in db.execute(
            "SELECT "+fields+" FROM records WHERE kind=? AND record_key LIKE ? ORDER BY record_key DESC LIMIT ?",
            (*args,CAPACITY))]
        last=history[0]["slot"] if history else -1
        r=db.execute("SELECT "+fields+" FROM records WHERE kind=? AND record_key LIKE ? ORDER BY record_key DESC LIMIT 1",
                     (MAX_RECORD+1,"crypto_universe_frozen",VERSION+":%")).fetchone()
        pending=decode(r) if r else None
        if pending is not None and pending["slot"]<=last:
            pending=None
    return list(reversed(history)),pending


def load_catalog_context(root, now):
    """Recover one bounded historical display snapshot; never restore trading inputs."""
    from research_archive import connection, NAME, MAX_JSON
    if not (Path(root)/NAME).exists():
        return None
    prefix=CATALOG_CONTEXT_VERSION+":"
    lower=prefix+"0"*16
    upper=prefix+f"{int(now//PERIOD)*PERIOD:016d}"
    with connection(root,timeout=.08,read_only=True) as db:
        record=db.execute(
            "SELECT record_key,digest,observed_at,substr(payload,1,?) FROM records "
            "WHERE kind=? AND record_key>=? AND record_key<=? ORDER BY record_key DESC LIMIT 1",
            (MAX_JSON+1,"crypto_catalog_observed",lower,upper)).fetchone()
    if record is None:
        return None
    key,digest,archived_at,raw=record
    if (not raw or len(raw)>MAX_JSON or hashlib.sha256(raw).hexdigest()!=digest
            or not re.fullmatch(re.escape(prefix)+r"[0-9]{16}",key)):
        raise ValueError("catalog_archive_integrity")
    report=json.loads(raw)
    if (not isinstance(report,dict) or report.get("version")!=CATALOG_CONTEXT_VERSION
            or report.get("order_authority") is not False or report.get("auto_promotion") is not False
            or not isinstance(report.get("state"),str) or len(report["state"])>128
            or not isinstance(report.get("asof"),str)):
        raise ValueError("catalog_archive_shape")
    at=timestamp(report["asof"])
    if (not math.isfinite(at) or not math.isfinite(archived_at) or at>now
            or abs(at-archived_at)>.01 or at<int(key[-16:])):
        raise ValueError("catalog_archive_time")
    rows=report.get("rows")
    if not isinstance(rows,list) or not 0<len(rows)<=MAX_CATALOG:
        raise ValueError("catalog_archive_rows")
    symbols=set()
    for row in rows:
        symbol=row.get("symbol") if isinstance(row,dict) else None
        if (not isinstance(symbol,str) or not SPOT_SYMBOL.fullmatch(symbol) or symbol in symbols
                or row.get("order_authority") is not False
                or row.get("quote_currency")!=symbol.split("/",1)[1]):
            raise ValueError("catalog_archive_symbol")
        symbols.add(symbol)
    expected={"catalog_count":len(rows),
              "usd_count":sum(s.endswith("/USD") for s in symbols),
              "cross_count":sum(not s.endswith("/USD") for s in symbols),
              "fresh_quotes":sum(r.get("quote") is not None for r in rows),
              "complete_bars":sum(r.get("bar_boundary") is not None for r in rows)}
    if any(type(report.get(k)) is not int or report[k]!=v for k,v in expected.items()):
        raise ValueError("catalog_archive_counts")
    for attempted,complete in (("quote_attempted_count","fresh_quotes"),
                               ("bar_attempted_count","complete_bars")):
        if type(report.get(attempted)) is not int or not report[complete]<=report[attempted]<=len(rows):
            raise ValueError("catalog_archive_counts")
    return {**report,"restored_from_archive":True}


def resource_allowed(root):
    from resource_policy import disk_budget
    from memory_runtime import export_memory_status
    if not export_memory_status(reserve_mb=64).get("allowed") or not disk_budget(root).get("telemetry_allowed"):
        return False
    path=Path(root)/"render_usage.json"
    if path.exists():
        with path.open("rb") as f:
            raw=f.read(65537)
        if len(raw)>65536:
            return False
        policy=str(json.loads(raw).get("policy") or "").upper()
        if policy not in ("NORMAL","UNMETERED"):
            return False
    return True


class AlpacaReadSource:
    """Only three fixed GET endpoints; one shared-budget reservation per call."""
    def __init__(self,cfg,budget):
        if getattr(cfg,"paper",None) is not True or str(getattr(cfg,"trading_base","")).rstrip("/")!="https://paper-api.alpaca.markets":
            raise ResearchDeferred("PAPER_REQUIRED",300)
        import requests
        self.budget=budget
        self.session=requests.Session()
        self.session.headers.update({"APCA-API-KEY-ID":cfg.key,"APCA-API-SECRET-KEY":cfg.secret})
        self.bytes=0

    def __enter__(self):
        return self

    def __exit__(self,*args):
        self.session.close()

    def get(self,url,params):
        if url not in (CATALOG_URL,BARS_URL,QUOTES_URL):
            raise ResearchDeferred("READ_ONLY_ENDPOINT")
        if self.bytes>=MAX_SCAN_BYTES:
            raise ResearchDeferred("SCAN_BYTE_BUDGET",300)
        if not self.budget.try_before(url,reserve=20):
            raise ResearchDeferred("API_BUDGET_RESERVED",300)
        with self.session.get(url,params=params,stream=True,timeout=(3,8),allow_redirects=False) as r:
            if r.status_code==429:
                from corporate_backoff import retry_seconds
                self.budget.note_429(url)
                raise ResearchDeferred("PROVIDER_429",max(60,retry_seconds(r.headers.get("Retry-After"))))
            if r.status_code!=200:
                raise ResearchDeferred("HTTP_"+str(r.status_code),300)
            raw=bytearray()
            deadline=time.monotonic()+15
            for chunk in r.iter_content(32768):
                self.bytes+=len(chunk)
                if len(raw)+len(chunk)>MAX_RESPONSE or self.bytes>MAX_SCAN_BYTES or time.monotonic()>deadline:
                    raise ResearchDeferred("RESPONSE_BUDGET",1800)
                raw.extend(chunk)
            return json.loads(raw)

    def catalog(self):
        return catalog_symbols(self.get(CATALOG_URL,{"asset_class":"crypto","status":"active"}),all_pairs=True)

    def bars(self,symbols,boundary):
        out={}
        for i in range(0,len(symbols),BATCH_SIZE):
            batch=symbols[i:i+BATCH_SIZE]
            params={"symbols":",".join(batch),"timeframe":"1Min","start":iso(boundary-61*60),
                    "end":iso(boundary-1),"limit":len(batch)*61,"sort":"asc"}
            seen=set()
            for _ in range(2):
                data=self.get(BARS_URL,params)
                if not isinstance(data,dict) or not isinstance(data.get("bars"),dict):
                    raise ResearchDeferred("BAR_RESPONSE_INVALID")
                for s,rows in data["bars"].items():
                    if s in batch and isinstance(rows,list):
                        out.setdefault(s,[]).extend(rows)
                        if len(out[s])>122:
                            raise ResearchDeferred("BAR_ROW_BUDGET",1800)
                token=data.get("next_page_token")
                if not token:
                    break
                if not isinstance(token,str) or len(token)>1024 or token in seen:
                    raise ResearchDeferred("BAR_PAGINATION_INVALID")
                seen.add(token)
                params["page_token"]=token
            # Exact per-symbol completeness is checked by market_row even
            # when pagination is capped; no partial window is called complete.
        return out

    def quotes(self,symbols):
        out={}
        for i in range(0,len(symbols),MAX_SYMBOLS):
            batch=symbols[i:i+MAX_SYMBOLS]
            data=self.get(QUOTES_URL,{"symbols":",".join(batch)})
            if not isinstance(data,dict) or not isinstance(data.get("quotes"),dict):
                raise ResearchDeferred("QUOTE_RESPONSE_INVALID")
            out.update({s:q for s,q in data["quotes"].items() if s in batch and isinstance(q,dict)})
        return out


class CryptoUniverseResearch:
    """One optional worker on the existing intelligence scheduler."""
    def __init__(self,root,source_factory,*,admit=None,clock=time.time,stopped=lambda:False):
        self.root=root
        self.source_factory=source_factory
        self.admit=admit or (lambda:resource_allowed(root))
        self.clock=clock
        self.stopped=stopped
        self.catalog=[]
        self.catalog_at=0
        self.full_catalog=None
        self.next_attempt=0
        self.restored=False
        self.pending=None
        self.shadow_trial=None
        self.history=deque(maxlen=CAPACITY)
        self._report={"version":VERSION,"state":"WAITING","order_authority":False,"auto_promotion":False,
                      "interval_sec":PERIOD,"catalog_count":None,"rows":[]}

    def report(self):
        return {**self._report,"full_catalog":self.full_catalog} if self.full_catalog is not None else self._report

    def should_run(self,now):
        return not self.stopped() and now>=self.next_attempt

    def publish(self,window,state="OBSERVING"):
        measured=defaultdict(list)
        missing=defaultdict(int)
        for w in self.history:
            for r in w["rows"]:
                if r.get("eligible"):
                    if r.get("net") is None:
                        missing[r["symbol"]]+=1
                    else:
                        measured[r["symbol"]].append((w["slot"],r["net"]))
        rows=[]
        for r in window["rows"]:
            samples=measured[r["symbol"]]
            days=len({t//86400 for t,_ in samples})
            mean=statistics.mean(v for _,v in samples) if samples else None
            # Keep full inputs in the immutable archive, not in each status poll.
            public={k:r[k] for k in ("symbol","configured","state","eligible","trades_60m",
                    "turnover_usd_60m","roundtrip_cost_bps")}
            public["quote"]={"spread_bps":r["quote"]["spread_bps"]} if r["quote"] else None
            public["active15"]=(r["f"] or {}).get("active15")
            public["return_15m_bps"]=(r["f"] or {}).get("r15")
            rows.append({**public,"measured":len(samples),"missing_outcomes":missing[r["symbol"]],
                         "sample_days":days,"mean_net_mark_bps":round(mean,3) if mean is not None else None,
                         "stress_mean_bps":round(mean-STRESS,3) if mean is not None else None,
                         "sample_floor_met":len(samples)>=30 and days>=5 and not missing[r["symbol"]]})
        rows.sort(key=lambda r:(not r["eligible"],not r["sample_floor_met"],
                               -(r["stress_mean_bps"] if r["sample_floor_met"] and r["stress_mean_bps"] is not None else -1e6),
                               -(r["turnover_usd_60m"] or 0),
                               r["roundtrip_cost_bps"] if r["roundtrip_cost_bps"] is not None else 1e6,r["symbol"]))
        paired=[w for w in self.history if all(p in w["picks"] for p in CORE_POLICIES)]
        self._report={"version":VERSION,"state":state,"asof":iso(window["observed_at"]),
            "interval_sec":PERIOD,"order_authority":False,"auto_promotion":False,
            "catalog_count":window["catalog_count"],"configured_count":window["configured_count"],
            "scanned_count":len(rows),"fresh_quotes":sum(r["quote"] is not None for r in rows),
            "complete_bars":sum(r["f"] is not None for r in window["rows"]),
            "eligible_count":sum(r["eligible"] for r in rows),
            "extra_eligible_count":sum(r["eligible"] and not r["configured"] for r in rows),
            "completed_windows":len(self.history),
            "partial_input_windows":sum(not w["coverage_complete"] for w in self.history),
            "results":compare(self.history,POLICIES),
            "paired_windows":len(paired),"paired_results":compare(paired,(*FIXED,*CORE_POLICIES)),
            "rows":rows,
            "note":"Observed 30m bid/ask marks, two 25bp taker fees, 4bp slippage scenario, extra 25bp stress. "
                   "Matched available inputs; not fills or validated expected returns. No automatic promotion."}
        self.publish_shadow()

    def publish_shadow(self):
        if self.shadow_trial is None:
            return
        try:
            from adaptive_v7 import shadow_summary
            summary=shadow_summary(self.history,self.pending,self.shadow_trial,self.clock())
            self._report={**self._report,"v7_shadow":summary}
            print("TRADING_V7_SHADOW "+json.dumps(summary,sort_keys=True,allow_nan=False),flush=True)
        except Exception as exc:
            print("TRADING_V7_SHADOW_DEFERRED "+type(exc).__name__,flush=True)

    def update_catalog_context(self,source,window):
        """Optional context runs only after the immutable USD window is saved."""
        cross=sorted(s for s in self.catalog if not s.endswith("/USD"))
        if not cross:
            return
        # A single extra batch of minute bars; no new sockets or worker.
        start=(window["slot"]//PERIOD*BATCH_SIZE)%len(cross)
        selected=(cross+cross)[start:start+min(BATCH_SIZE,len(cross))]
        bars={};quotes={};state="OBSERVING"
        quote_attempted=bar_attempted=len(window["rows"])
        try:
            if self.stopped() or not self.admit():
                raise ResearchDeferred("RESOURCE_DEFERRED")
            bar_attempted+=len(selected)
            bars=source.bars(selected,window["bar_boundary"])
            if self.stopped() or not self.admit():
                raise ResearchDeferred("RESOURCE_DEFERRED")
            quote_attempted+=len(cross)
            quotes=source.quotes(cross)
        except ResearchDeferred as exc:
            state=exc.reason
        except Exception as exc:
            state="DEFERRED:"+type(exc).__name__
        # An incomplete optional scan must not alter the frozen USD research.
        if state!="OBSERVING":
            bars={}
        at=self.clock()
        report=catalog_context(self.catalog,window["rows"],bars,quotes,
                window["bar_boundary"],window["observed_at"],at,
                quote_attempted,bar_attempted,state)
        if self.stopped():
            return
        try:
            if not self.admit():
                raise ResearchDeferred("RESOURCE_DEFERRED")
            from research_archive import append
            append(self.root,"crypto_catalog_observed",
                   f"{CATALOG_CONTEXT_VERSION}:{window['slot']:016d}",report,
                   immutable=True,timeout=.08,now=at)
        except ResearchDeferred as exc:
            report={**report,"state":exc.reason}
        except Exception as exc:
            report={**report,"state":"ARCHIVE_DEFERRED:"+type(exc).__name__}
        self.full_catalog=report
        print("CRYPTO_FULL_CATALOG "+json.dumps({k:v for k,v in report.items() if k!="rows"},
              sort_keys=True,allow_nan=False),flush=True)

    def run(self,configured):
        now=self.clock()
        if not self.should_run(now):
            return
        self.next_attempt=now+60
        acquired=False
        try:
            if not HEAVY_WORK_LOCK.acquire(blocking=False):
                raise ResearchDeferred("RESOURCE_DEFERRED")
            acquired=True
            if not self.admit() or self.stopped():
                raise ResearchDeferred("RESOURCE_DEFERRED")
            if not self.restored:
                hist,self.pending=load_history(self.root)
                self.history.extend(hist)
                self.restored=True
                # A full-catalog record is historical context only. It must not
                # delay a pending USD settlement or seed current quote inputs.
                try:
                    self.full_catalog=load_catalog_context(self.root,now)
                except Exception as exc:
                    print("CRYPTO_FULL_CATALOG_RESTORE_DEFERRED "+type(exc).__name__,flush=True)
                # Restore an already frozen trial on restart; never reopen it.
                try:
                    from adaptive_v7 import load_shadow_trial
                    self.shadow_trial=load_shadow_trial(self.root)
                except Exception as exc:
                    print("TRADING_V7_SHADOW_DEFERRED "+type(exc).__name__,flush=True)
                if self.pending:
                    self.publish(self.pending,"RESTORED")
            if self.pending and now<self.pending["due_at"]:
                self.next_attempt=self.pending["due_at"]
                return
            configured=sorted({str(s).upper() for s in configured if SYMBOL.fullmatch(str(s).upper())})
            # Resolve an earlier frozen opportunity before optional catalog
            # or bar reads. A failed new scan must not erase a due exit mark.
            if self.pending:
                due=self.pending["due_at"]
                exit_quotes={}
                if self.clock()<=due+EXIT_GRACE:
                    pending_symbols=[r["symbol"] for r in self.pending["rows"]]
                    with self.source_factory() as source:
                        exit_quotes=source.quotes(pending_symbols)
                marked=self.clock()
                if self.stopped():
                    return
                if not self.admit():
                    raise ResearchDeferred("RESOURCE_DEFERRED")
                done=settle(self.pending,exit_quotes,marked)
                archive_window(self.root,"settled",done,marked)
                self.history.append(compact(done))
                self.pending=None
                self.publish(done,"SETTLED")
            # The pilot uses only the already admitted shared worker, with no
            # extra market requests. An optional pilot failure cannot disable
            # the underlying market research or the operative trading engine.
            if self.shadow_trial is None:
                try:
                    from adaptive_v7 import open_shadow_trial, SHADOW_START, SHADOW_LAST_START
                    at=self.clock()
                    if SHADOW_START<=at<=SHADOW_LAST_START:
                        self.shadow_trial=open_shadow_trial(self.root,at,memory_ok=self.admit)
                except Exception as exc:
                    print("TRADING_V7_SHADOW_DEFERRED "+type(exc).__name__,flush=True)
            with self.source_factory() as source:
                if not self.catalog or now-self.catalog_at>=CATALOG_INTERVAL:
                    self.catalog=source.catalog()
                    self.catalog_at=self.clock()
                boundary=int(self.clock()//60)*60
                usd_catalog=[s for s in self.catalog if SYMBOL.fullmatch(s)]
                if not usd_catalog:
                    raise ResearchDeferred("CATALOG_NO_USD")
                symbols=choose_symbols(usd_catalog,configured,int(boundary//PERIOD))
                bars=source.bars(symbols,boundary)
                quotes=source.quotes(symbols)
                observed=self.clock()
                if self.stopped():
                    return
                if not self.admit():
                    raise ResearchDeferred("RESOURCE_DEFERRED")
                rows=[market_row(s,bars.get(s,[]),quotes.get(s),boundary,observed,s in configured) for s in symbols]
                w=freeze(rows,observed,boundary,len(usd_catalog),len(configured))
                if self.history and w["slot"]<=self.history[-1]["slot"]:
                    self.next_attempt=(self.history[-1]["slot"]+PERIOD)
                    return
                if self.shadow_trial is not None:
                    try:
                        from adaptive_v7 import add_shadow_picks
                        add_shadow_picks(w,self.shadow_trial)
                    except Exception as exc:
                        print("TRADING_V7_SHADOW_DEFERRED "+type(exc).__name__,flush=True)
                archive_window(self.root,"frozen",w,observed)
                self.pending=w
                self.next_attempt=w["due_at"]
                self.publish(w)
                print("CRYPTO_USD_RESEARCH "+json.dumps({k:v for k,v in self._report.items() if k not in ("rows","results","note","v7_shadow")},sort_keys=True),flush=True)
                self.update_catalog_context(source,w)
                # Optional evidence reuse after freezing and publishing the
                # prospective scan. Archive errors never erase its due mark.
                try:
                    if not self.stopped() and self.admit():
                        from research_archive import archive_crypto_scan
                        added=archive_crypto_scan(self.root,bars,boundary,self.clock())
                        print("CRYPTO_SCAN_ARCHIVE "+json.dumps({
                            "new_revisions":added,"boundary":boundary,
                            "source":"crypto_rest_backfill"},sort_keys=True),flush=True)
                except Exception as exc:
                    print("CRYPTO_SCAN_ARCHIVE_DEFERRED "+type(exc).__name__,flush=True)
        except ResearchDeferred as exc:
            self.next_attempt=self.clock()+exc.retry
            self._report={**self._report,"state":exc.reason}
            print("CRYPTO_USD_RESEARCH_DEFERRED "+exc.reason,flush=True)
        except Exception as exc:
            self.next_attempt=self.clock()+120
            self._report={**self._report,"state":"DEFERRED:"+type(exc).__name__}
            print("CRYPTO_USD_RESEARCH_DEFERRED "+type(exc).__name__,flush=True)
        finally:
            if acquired:
                HEAVY_WORK_LOCK.release()
