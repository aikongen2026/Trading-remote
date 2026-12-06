"""Fixed-calendar V7 research on the existing immutable USD crypto archive.

Reuse the integrated regime learner. No network, order client, runtime model
replacement, risk change or promotion. An independent test is not visible
until its predeclared period has ended.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import time

from crypto_universe_research import (
    VERSION as SOURCE_VERSION, MAX_RECORD, MAX_SYMBOLS, PERIOD, EXIT_GRACE,
    STABLECOINS, SYMBOL, decode, fresh_quote,
)
from market_learning import FIXED, STRESS, learn, select, compare, quote_net, number
from research_archive import NAME, connection, append

VERSION = "adaptive-v7-regime-20261207"
START = int(datetime(2026,12,7,tzinfo=timezone.utc).timestamp())
TRAIN_END = START+7*86400
VALIDATION_END = TRAIN_END+7*86400
TEST_END = VALIDATION_END+7*86400
OBS_START = START-86400
MODEL_KIND = "adaptive_v7_model"
# One explicitly authorized four-hour pretrial pilot. Never restart it
# automatically on a later date or repeat it when the service restarts.
SHADOW_ID = "adaptive-v7-shadow-20261206"
SHADOW_START = int(datetime(2026,12,6,2,20,tzinfo=timezone.utc).timestamp())
SHADOW_LAST_START = int(datetime(2026,12,6,4,0,tzinfo=timezone.utc).timestamp())
SHADOW_DURATION = 4*3600
SHADOW_POLICIES = ("v7_shadow","shadow_core_reference","shadow_wide_reference","shadow_cash")
MAX_WINDOWS = 1100
REGIMES = frozenset({"ILLIQUID","UP","DOWN","RECOVERY","RANGE","MIXED"})
POLICIES = ("cash","btc_reference","learned","core_learned",*FIXED,
            *("core_"+p for p in FIXED))


def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()


def archive_key(t):
    return f"{SOURCE_VERSION}:{int(t//PERIOD)*PERIOD:016d}"


def valid_quote(raw, at):
    if raw is None:
        return None
    if not isinstance(raw,dict):
        raise ValueError("quote_shape")
    q=fresh_quote({"t":iso(raw["t"]),"bp":raw["bid"],"ap":raw["ask"],
                   "bs":raw.get("bid_size"),"as":raw.get("ask_size")},at)
    spread=number(raw.get("spread_bps"))
    if q is None or spread is None or abs(q["spread_bps"]-spread)>.001:
        raise ValueError("quote_integrity")
    return q


def checked_pair(frozen, settled, frozen_at, settled_at, now):
    """Verify original decision, quote provenance and later fee-adjusted mark."""
    observed=number(frozen.get("observed_at"))
    due=number(frozen.get("due_at"))
    boundary=number(frozen.get("bar_boundary"))
    if (frozen.get("version")!=SOURCE_VERSION or frozen.get("order_authority") is not False
            or frozen.get("auto_promotion") is not False or frozen.get("feed")!="alpaca_crypto_us"
            or observed is None or due is None or boundary is None
            or not 0<=frozen_at-observed<=1 or not observed<=frozen_at<=now
            or due!=observed+PERIOD or int(observed//PERIOD)*PERIOD!=frozen["slot"]
            or boundary%60 or not 0<=observed-boundary<=120):
        raise ValueError("frozen_time_integrity")
    rows=frozen.get("rows")
    count=frozen.get("catalog_count")
    core_count=frozen.get("configured_count")
    if (not isinstance(rows,list) or not 0<len(rows)<=MAX_SYMBOLS
            or type(count) is not int or count<len(rows)
            or type(core_count) is not int or not 0<=core_count<=MAX_SYMBOLS):
        raise ValueError("window_shape")
    if settled is not None:
        measured_at=number(settled.get("settled_at"))
        if (settled_at is None or measured_at is None
                or not due<=measured_at<=settled_at<=now or settled_at-measured_at>1
                or {k:v for k,v in settled.items() if k not in ("rows","settled_at")}
                   !={k:v for k,v in frozen.items() if k!="rows"}
                or not isinstance(settled.get("rows"),list)
                or len(settled["rows"])!=len(rows)):
            raise ValueError("settled_integrity")
    else:
        measured_at=None
    out=[]
    seen=set()
    for i,r in enumerate(rows):
        symbol=r["symbol"]
        if (not isinstance(symbol,str) or not SYMBOL.fullmatch(symbol) or symbol in seen
                or type(r.get("configured")) is not bool or type(r.get("eligible")) is not bool
                or "net" in r or "exit_quote" in r):
            raise ValueError("candidate_identity")
        seen.add(symbol)
        q=valid_quote(r.get("quote"),observed)
        f=r.get("f")
        if f is not None:
            if (not isinstance(f,dict) or f.get("regime") not in REGIMES
                    or type(f.get("active15")) is not int or not 0<=f["active15"]<=15
                    or any(number(f.get(k)) is None or abs(f[k])>100000
                           for k in ("r5","r15","r60","vol30","stop_bps","target_bps"))):
                raise ValueError("feature_integrity")
            f={k:f[k] for k in ("regime","active15","r5","r15","r60")}
        eligible=r["eligible"]
        if eligible:
            trades=number(r.get("trades_60m"))
            turnover=number(r.get("turnover_usd_60m"))
            if (symbol in STABLECOINS or q is None or f is None or f["active15"]<8
                    or f["regime"]=="ILLIQUID" or q["spread_bps"]>15
                    or trades is None or trades<f["active15"] or turnover is None or turnover<=0):
                raise ValueError("eligibility_integrity")
        net=None
        if settled is not None:
            s=settled["rows"][i]
            if {k:v for k,v in s.items() if k not in ("net","exit_quote")}!=r:
                raise ValueError("frozen_inputs_revised")
            exitq=valid_quote(s.get("exit_quote"),measured_at)
            if exitq is not None and not due<=exitq["t"]<=measured_at<=due+EXIT_GRACE:
                raise ValueError("exit_time_integrity")
            if s.get("net") is not None:
                net=number(s["net"])
                if (net is None or q is None or exitq is None
                        or abs(net-quote_net(q["ask"],exitq["bid"]))>.0001):
                    raise ValueError("net_integrity")
        out.append({"symbol":symbol,"configured":r["configured"],"eligible":eligible,
                    "input_complete":q is not None and f is not None,"f":f,"net":net})
    return {"slot":frozen["slot"],"observed_at":observed,"due_at":due,
            "settled_at":measured_at,"catalog_count":count,"configured_count":core_count,
            "rows":out}


def period_name(at):
    return "pretrial" if at<START else "train" if at<TRAIN_END else "validation" if at<VALIDATION_END else "test"


def read_evidence(root,now,*,until=TEST_END,memory_ok=lambda:True,time_budget=10.):
    """Read only the released calendar, including matured unpaired inputs."""
    if until not in (TRAIN_END,VALIDATION_END,TEST_END):
        raise ValueError("evidence_cutoff")
    result={"windows":[],"unsettled":0,"pending":0,"invalid":0,
            "invalid_by_period":{},"record_count":0}
    if not (Path(root)/NAME).exists():
        return result
    deadline=time.monotonic()+time_budget
    with connection(root,timeout=.15,read_only=True) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA mmap_size=0")
        db.set_progress_handler(lambda:int(time.monotonic()>=deadline),1000)
        cursor=db.execute("""SELECT f.record_key,f.digest,substr(f.payload,1,?),f.observed_at,
                    s.record_key,s.digest,substr(s.payload,1,?),s.observed_at
                FROM records f LEFT JOIN records s ON s.kind='crypto_universe_settled'
                    AND s.record_key=f.record_key
                WHERE f.kind='crypto_universe_frozen' AND f.record_key>=? AND f.record_key<?
                ORDER BY f.record_key LIMIT ?""",
                (MAX_RECORD+1,MAX_RECORD+1,archive_key(OBS_START),archive_key(until),MAX_WINDOWS+1))
        seen=set()
        for record in cursor:
            result["record_count"]+=1
            if result["record_count"]>MAX_WINDOWS or time.monotonic()>=deadline:
                raise RuntimeError("archive_read_budget")
            if result["record_count"]%8==1 and not memory_ok():
                raise RuntimeError("archive_memory_budget")
            fk,fd,fp,ft,sk,sd,sp,st=record
            if fk in seen:
                raise ValueError("duplicate_archive_window")
            seen.add(fk)
            try:
                a=decode((fk,fd,fp))
                if not isinstance(a,dict) or not OBS_START<=a["observed_at"]<until:
                    raise ValueError("archive_calendar")
                if a["observed_at"]>now or ft>now:
                    continue
                b=decode((sk,sd,sp)) if sk is not None and st<=now else None
                if b is None and now<a["due_at"]+EXIT_GRACE:
                    result["pending"]+=1
                    continue
                w=checked_pair(a,b,ft,st if b is not None else None,now)
                w["source_digest"]=fd
                w["outcome_digest"]=sd if b is not None else None
                result["windows"].append(w)
                result["unsettled"]+=int(b is None)
            except (ValueError,TypeError,KeyError,OverflowError,ArithmeticError,AttributeError):
                result["invalid"]+=1
                phase=period_name(int(fk.rsplit(":",1)[1])) if isinstance(fk,str) and fk.rsplit(":",1)[-1].isdigit() else "unknown"
                counts=result["invalid_by_period"]
                counts[phase]=counts.get(phase,0)+1
    return result


def estimate_regimes(windows, include, *, allow_support):
    """Existing empirical learner, with explicit cohort and support policy."""
    inputs=[];counts=Counter();measured=Counter()
    for w in windows:
        rows=[r for r in w["rows"] if include(r)]
        inputs.append({"slot":w["slot"],"rows":rows})
        for r in rows:
            regime=r["f"]["regime"]
            counts[regime]+=1
            measured[regime]+=int(r["net"] is not None)
    model=learn(inputs)
    for regime,total in sorted(counts.items()):
        g=model.setdefault(regime,{"slots":0,"days":0,"mean_net_bps":None,
                                  "stress_mean_bps":None,"supported":False})
        coverage=100*measured[regime]/total
        g.update(opportunities=total,measured=measured[regime],coverage_pct=round(coverage,2))
        g["supported"]=bool(allow_support and g["supported"] and coverage>=80.)
    return model


def fit_regimes(windows):
    """Formal train-only fit; identical eligibility and support requirements."""
    return estimate_regimes(windows,lambda r:r["eligible"],allow_support=True)


def preliminary_fit(windows,now,invalid=0):
    """Exploratory fit on already matured pretrial and training observations.

    Never used by the fixed-calendar model, validation, test or execution.
    Rejected observations with real quote/feature evidence are a separate
    descriptive cohort, not candidates that passed the eligibility checks.
    """
    if now>=TRAIN_END:
        raise ValueError("preliminary_period_closed")
    # An immutable settled mark is final at its actual settlement time.
    # Only a still-unpaired observation must wait through the grace period.
    mature=[w for w in windows if OBS_START<=w["observed_at"]<TRAIN_END
            and ((w["settled_at"] is not None and w["due_at"]<=w["settled_at"]<=now)
                 or (w["settled_at"] is None and w["due_at"]+EXIT_GRACE<=now))]
    eligible=estimate_regimes(mature,lambda r:r["eligible"],allow_support=False)
    rejected=estimate_regimes(mature,lambda r:not r["eligible"] and r["input_complete"]
                              and r["symbol"] not in STABLECOINS,allow_support=False)
    def totals(groups):
        return sum(g["measured"] for g in groups.values())
    em,rm=totals(eligible),totals(rejected)
    state=("PARTIAL_EVIDENCE" if invalid else
           "PRELIMINARY_FIT" if em+rm else "NO_MEASURABLE_OUTCOMES")
    return {"state":state,"asof":iso(now),"windows":len(mature),
            "pretrial_windows":sum(w["observed_at"]<START for w in mature),
            "eligible_measured":em,"rejected_measured":rm,
            "eligible_regimes":eligible,"rejected_regimes":rejected,
            "invalid_records":invalid,"order_authority":False,"auto_promotion":False,
            "note":"Exploratory net quote mark estimates; both cohorts unsupported for promotion. "
                   "Pretrial observations are not included in the independent frozen model."}


def load_shadow_trial(root):
    if not (Path(root)/NAME).exists():
        return None
    with connection(root,timeout=.15,read_only=True) as db:
        rows=db.execute("SELECT digest,substr(payload,1,16385),observed_at FROM records WHERE kind=? AND record_key=? LIMIT 2",
                        (MODEL_KIND,SHADOW_ID)).fetchall()
    if not rows:
        return None
    if len(rows)!=1:
        raise ValueError("shadow_duplicate")
    digest,raw,at=rows[0]
    if len(raw)>16384 or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError("shadow_integrity")
    t=json.loads(raw)
    if (t.get("id")!=SHADOW_ID or t.get("started_at")!=at
            or not SHADOW_START<=at<=SHADOW_LAST_START
            or t.get("ends_at")!=at+SHADOW_DURATION
            or t.get("order_authority") is not False or t.get("auto_promotion") is not False
            or not isinstance(t.get("regimes"),dict)):
        raise ValueError("shadow_protocol")
    return t


def open_shadow_trial(root,now,memory_ok=lambda:True):
    """Freeze the exploratory candidate once, BEFORE any trial observation.

    Called under the existing resource admission and heavy-work lock.
    Uses only matured, validated quote-archive inputs from before this pilot;
    the formal calendar model never loads this distinct record key.
    """
    existing=load_shadow_trial(root)
    if existing is not None:
        if existing["started_at"]>now:
            raise ValueError("shadow_clock")
        return existing
    if not SHADOW_START<=now<=SHADOW_LAST_START:
        return None
    data=read_evidence(root,now,until=TRAIN_END,memory_ok=memory_ok)
    old=[w for w in data["windows"] if w["observed_at"]<now and
         ((w["settled_at"] is not None and w["settled_at"]<=now) or
          (w["settled_at"] is None and w["due_at"]+EXIT_GRACE<=now))]
    digest=hashlib.sha256(json.dumps([[w["source_digest"],w["outcome_digest"]] for w in old],
                                      separators=(",",":")).encode()).hexdigest()
    t={"id":SHADOW_ID,"started_at":now,"ends_at":now+SHADOW_DURATION,
       "regimes":fit_regimes(old) if not data["invalid"] else {},
       "fit_windows":len(old),"fit_eligible_measured":sum(r["eligible"] and r["net"] is not None
           for w in old for r in w["rows"]),"invalid_records":data["invalid"],"input_sha256":digest,
       "order_authority":False,"auto_promotion":False}
    if not memory_ok():
        raise RuntimeError("shadow_memory_deferred")
    append(root,MODEL_KIND,SHADOW_ID,t,immutable=True,timeout=.15,now=now)
    return t


def add_shadow_picks(window,trial):
    """One equal-notional 30m scenario per policy; no order or sizing calls."""
    if trial is None:
        return
    now=window["observed_at"]
    if not (trial["started_at"]<=now and window["due_at"]+EXIT_GRACE<=trial["ends_at"]):
        return
    if trial.get("order_authority") is not False or trial.get("auto_promotion") is not False:
        raise ValueError("shadow_authority")
    # Validate the frozen source before computing the research choices.
    checked_pair(window,None,now,None,now)
    inputs=[r for r in window["rows"] if r["f"] is not None and r["quote"] is not None]
    core=[r for r in inputs if r["configured"]]
    state="PARTIAL_INPUT"
    if (len(window["rows"])==window["catalog_count"] and len(inputs)>=.8*window["catalog_count"]
            and len(core)==window["configured_count"] and core
            and any(r["symbol"]=="BTC/USD" for r in inputs)):
        candidates=[r for r in inputs if r["eligible"]]
        core_candidates=[r for r in core if r["eligible"]]
        pick=select(candidates,"learned",trial["regimes"])
        window["picks"].update(v7_shadow=pick,shadow_core_reference=select(core_candidates,"multihorizon",{}),
                               shadow_wide_reference=select(candidates,"multihorizon",{}),shadow_cash=None)
        state="SELECTED" if pick is not None else "NO_SUPPORTED_REGIME" if candidates else "NO_ELIGIBLE_INPUT"
    window["shadow_trial"]={"id":SHADOW_ID,"state":state,"started_at":trial["started_at"],
                             "ends_at":trial["ends_at"],"order_authority":False,"auto_promotion":False}


def shadow_summary(history,pending,trial,now):
    if trial is None:
        return None
    def belongs(w):
        s=w.get("shadow_trial") or {}
        return (s.get("id")==SHADOW_ID and s.get("started_at")==trial["started_at"]
                and s.get("ends_at")==trial["ends_at"] and s.get("order_authority") is False
                and s.get("auto_promotion") is False)
    closed=[w for w in history if belongs(w)]
    open_window=pending if pending is not None and belongs(pending) else None
    common=[w for w in closed if all(p in w["picks"] for p in SHADOW_POLICIES)]
    states=Counter(w["shadow_trial"]["state"] for w in closed)
    return {"id":SHADOW_ID,"state":"FINISHED" if now>=trial["ends_at"] and open_window is None
            else "SETTLING" if now>=trial["ends_at"] else "RUNNING",
            "started_at":iso(trial["started_at"]),"ends_at":iso(trial["ends_at"]),
            "asof":iso(now),"fit_windows":trial["fit_windows"],
            "fit_eligible_measured":trial["fit_eligible_measured"],
            "fit_supported_regimes":sum(bool(g.get("supported")) for g in trial["regimes"].values()),
            "invalid_records":trial["invalid_records"],"completed_windows":len(closed),
            "paired_windows":len(common),"partial_windows":len(closed)-len(common),
            "decision_states":dict(states),"pending":open_window is not None,
            "pending_state":open_window["shadow_trial"]["state"] if open_window else None,
            "pending_v7_pick":open_window["picks"].get("v7_shadow") if open_window else None,
            "results":compare(common,SHADOW_POLICIES),"order_authority":False,"auto_promotion":False,
            "note":"Equal-notional 30m bid/ask marks, not fills. Core and expanded multihorizon are fixed policy references, not the actual V6.8 portfolio. Insufficient samples do not establish superiority."}


def evaluate(windows,model,start,end,frozen_at):
    """Use only frozen features for picks; compare the same observable slots."""
    paired=[];observed=pre=embargo=partial=0
    selected_days={p:set() for p in POLICIES}
    for w in windows:
        at=w["observed_at"]
        if not start<=at<end:
            continue
        if at<frozen_at:
            pre+=1;continue
        if w["due_at"]+EXIT_GRACE>end:
            embargo+=1;continue
        observed+=1
        inputs=[r for r in w["rows"] if r["input_complete"]]
        core=[r for r in inputs if r["configured"]]
        if (len(w["rows"])!=w["catalog_count"] or len(inputs)<.8*w["catalog_count"]
                or len(core)!=w["configured_count"] or not core
                or not any(r["symbol"]=="BTC/USD" for r in inputs)):
            partial+=1;continue
        wide=[r for r in inputs if r["eligible"]]
        core_eligible=[r for r in core if r["eligible"]]
        picks={"cash":None,"btc_reference":"BTC/USD"}
        for p in ("learned",*FIXED):
            picks[p]=select(wide,p,model)
            picks["core_"+p]=select(core_eligible,p,model)
        paired.append({"slot":w["slot"],"picks":picks,"rows":w["rows"]})
        for p,s in picks.items():
            if s is not None:
                selected_days[p].add(w["slot"]//86400)
    results=compare(paired,POLICIES)
    for p in POLICIES:
        results[p]["selected_days"]=len(selected_days[p])
    # The absolute slot denominator is the predeclared calendar, not the
    # subset for which labels happened to be present. Embargo the last slot.
    expected=max(0,int((end-start)//PERIOD)-1)
    return {"observed_windows":observed,"paired_windows":len(paired),
            "excluded_pre_freeze":pre,"excluded_embargo":embargo,"partial_inputs":partial,
            "calendar_slots":expected,"calendar_coverage_pct":round(100*len(paired)/expected,2) if expected else None,
            "results":results}


def passes(e):
    m=e["results"]["learned"]
    reference=e["results"]["core_multihorizon"]
    btc=e["results"]["btc_reference"]
    return bool(e["calendar_coverage_pct"] is not None and e["calendar_coverage_pct"]>=80.
                and m["measured"]>=30 and m["selected_days"]>=5 and not m["missing"]
                and m["stress_bps_sum"] is not None and m["stress_bps_sum"]>0
                and reference["stress_bps_sum"] is not None and btc["stress_bps_sum"] is not None
                and m["stress_bps_sum"]>max(reference["stress_bps_sum"],btc["stress_bps_sum"]))


def load_model(root):
    if not (Path(root)/NAME).exists():
        return None
    with connection(root,timeout=.15,read_only=True) as db:
        rows=db.execute("SELECT digest,substr(payload,1,65537),observed_at FROM records WHERE kind=? AND record_key=? LIMIT 2",
                        (MODEL_KIND,VERSION)).fetchall()
    if not rows:
        return None
    if len(rows)!=1:
        raise ValueError("duplicate_frozen_model")
    digest,raw,at=rows[0]
    if len(raw)>65536 or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError("frozen_model_integrity")
    m=json.loads(raw)
    if (m.get("version")!=VERSION or m.get("frozen_at")!=at
            or not TRAIN_END<=at<VALIDATION_END or m.get("order_authority") is not False
            or m.get("auto_promotion") is not False or not isinstance(m.get("regimes"),dict)):
        raise ValueError("frozen_model_protocol")
    return m


def report(root,now,*,may_archive,memory_ok=lambda:True):
    result={"version":VERSION,"state":"COLLECTING_TRAIN","order_authority":False,
            "auto_promotion":False,"activation_ready":False,
            "periods_utc":{"train":[iso(START),iso(TRAIN_END)],
                           "validation":[iso(TRAIN_END),iso(VALIDATION_END)],
                           "test":[iso(VALIDATION_END),iso(TEST_END)]},
            "model":None,"validation":None,"test":None,"preliminary":None,
            "note":"Empirical 30m bid/ask scenarios, not fills or target/stop probabilities. Existing fees/slippage and extra 25bp stress. No operational model change."}
    try:
        if not memory_ok():
            return {**result,"state":"MEMORY_DEFERRED"}
        # Do not even read validation outcomes until validation closes,
        # or test outcomes until test closes. No later label can affect a fit.
        until=TRAIN_END if now<VALIDATION_END else VALIDATION_END if now<TEST_END else TEST_END
        data=read_evidence(root,now,until=until,memory_ok=memory_ok)
        windows=data["windows"]
        bad=data["invalid_by_period"]
        # The training view may never consume a label collected after cutoff.
        train=[w for w in windows if START<=w["observed_at"]<TRAIN_END
               and w["due_at"]+EXIT_GRACE<=TRAIN_END]
        for w in train:
            if w["settled_at"] is None or w["settled_at"]>TRAIN_END:
                w["rows"]=[{**r,"net":None} for r in w["rows"]]
                w["outcome_digest"]=None
        result["evidence"]={k:v for k,v in data.items() if k!="windows"}
        result["evidence"].update(pretrial_windows=sum(w["observed_at"]<START for w in windows),
                                  train_windows=len(train),train_candidates=sum(len(w["rows"]) for w in train),
                                  train_eligible=sum(r["eligible"] for w in train for r in w["rows"]),
                                  train_measured=sum(r["eligible"] and r["net"] is not None for w in train for r in w["rows"]))
        if now<TRAIN_END:
            if not memory_ok():
                return {**result,"state":"MEMORY_DEFERRED"}
            result["preliminary"]=preliminary_fit(windows,now,data["invalid"])
            return result
        evidence_ids=[[w["source_digest"],w["outcome_digest"]] for w in train]
        train_hash=hashlib.sha256(json.dumps(evidence_ids,separators=(",",":")).encode()).hexdigest()
        model=load_model(root)
        if model is None:
            if now>=VALIDATION_END:
                return {**result,"state":"MISSED_MODEL_FREEZE"}
            if not may_archive or not memory_ok() or bad.get("train") or bad.get("unknown"):
                return {**result,"state":"MODEL_FREEZE_DEFERRED"}
            # The caller holds the shared heavy-work lock, including the
            # quote collector. No new observation can occur during this fit.
            model={"version":VERSION,"frozen_at":now,"regimes":fit_regimes(train),
                   "train_windows":len(train),"train_sha256":train_hash,
                   "order_authority":False,"auto_promotion":False}
            append(root,MODEL_KIND,VERSION,model,immutable=True,timeout=.15,now=now)
        if model["frozen_at"]>now:
            return {**result,"state":"MODEL_TIME_INVALID"}
        result["model"]=model
        if model["train_sha256"]!=train_hash or bad.get("train") or bad.get("unknown"):
            return {**result,"state":"TRAIN_EVIDENCE_CHANGED"}
        if now<VALIDATION_END:
            # No rolling validation outcomes are used for tuning.
            return {**result,"state":"FROZEN_VALIDATION_RUNNING"}
        val=evaluate(windows,model["regimes"],TRAIN_END,VALIDATION_END,model["frozen_at"])
        result["validation"]=val
        result["validation_passed"]=passes(val) and not bad.get("validation",0)
        if now<TEST_END:
            return {**result,"state":"FROZEN_TEST_RUNNING"}
        test=evaluate(windows,model["regimes"],VALIDATION_END,TEST_END,model["frozen_at"])
        result["test"]=test
        result["test_passed"]=passes(test) and not bad.get("test",0)
        result["state"]="FINAL_REVIEW_REQUIRED" if result["validation_passed"] and result["test_passed"] else "INSUFFICIENT_VALIDATION"
        return result
    except Exception as exc:
        return {**result,"state":"EVIDENCE_DEFERRED","error_type":type(exc).__name__}
