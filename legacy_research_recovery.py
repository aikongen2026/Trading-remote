"""One-time recovery of original independent-crypto-v1 PAPER log evidence.

Only the current Render service is queried; no broker clients, no secrets in
the journal, no retrospective recomputation of picks, no order authority.
Unpaired, conflicting or invalid events are not eligible for model learning.
"""
import copy
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

from market_learning import VERSION, UNIVERSE, LIVE_POLICIES, PERIOD, GRACE, quote_net
from research_archive import append, save_window, read_file, encoded, connection, window_key
from resource_policy import disk_budget, mounted_render_disk
from memory_runtime import export_memory_status

START = "2026-12-05T00:00:00Z"
END = "2026-12-05T19:27:30Z"
MARKER = "legacy_research_recovery_20261205.json"
PREFIX = "INDEPENDENT_MARKET_WINDOW "
API = "https://api.render.com/v1"
MAX_RESPONSE = 2*1024*1024
MAX_PAGES = 4
MAX_EVENTS = MAX_PAGES*100
EXPECTED_REPO = "https://github.com/aikongen2026/Trading-remote"


def epoch(value):
    t=datetime.fromisoformat(value.replace("Z","+00:00"))
    if t.tzinfo is None:
        raise ValueError("legacy_timezone")
    return t.timestamp()


def finite(x):
    return type(x) in (int,float) and math.isfinite(x)


def check_quote(q, boundary):
    if not isinstance(q,dict) or set(q)!={"t","bid","ask","spread_bps"}:
        raise ValueError("legacy_quote_shape")
    if not all(finite(v) for v in q.values()) or not (
            boundary<=q["t"]<=boundary+GRACE and 0<q["bid"]<=q["ask"]):
        raise ValueError("legacy_quote")
    spread=10000*(q["ask"]-q["bid"])/((q["ask"]+q["bid"])/2)
    if not math.isclose(q["spread_bps"],spread,rel_tol=1e-9,abs_tol=1e-8):
        raise ValueError("legacy_spread")


def validate(log, service):
    """Reject malformed, out-of-range or non-original log evidence."""
    labels={v["name"]:v["value"] for v in log["labels"]}
    if labels.get("resource")!=service or labels.get("type")!="app":
        raise ValueError("legacy_resource")
    at=epoch(log["timestamp"])
    msg=log["message"]
    if not epoch(START)<=at<=epoch(END) or not msg.startswith(PREFIX) or len(msg)>17000:
        raise ValueError("legacy_log_bounds")
    event=json.loads(msg[len(PREFIX):])
    if set(event)!={"event","window"} or event["event"] not in ("FROZEN","SETTLED"):
        raise ValueError("legacy_event")
    phase=event["event"]
    w=event["window"]
    if set(w)!={"slot","observed_at","rows","picks"}:
        raise ValueError("legacy_window_shape")
    slot=w["slot"]
    window_key(VERSION,slot)
    if not epoch(START)<=slot<=at or not finite(w["observed_at"]) or not slot<=w["observed_at"]<=slot+GRACE:
        raise ValueError("legacy_slot")
    if phase=="FROZEN" and not w["observed_at"]<=at<=slot+GRACE+5:
        raise ValueError("legacy_freeze_time")
    if phase=="SETTLED" and at<slot+PERIOD:
        raise ValueError("legacy_settlement_time")
    if not isinstance(w["rows"],list) or [r["symbol"] for r in w["rows"]]!=list(UNIVERSE):
        raise ValueError("legacy_universe")
    picks=w["picks"]
    if set(picks)!=set(LIVE_POLICIES) or picks["cash"] is not None or any(
            p is not None and p not in UNIVERSE for p in picks.values()):
        raise ValueError("legacy_picks")
    for row in w["rows"]:
        fields={"symbol","f","entry_quote","bot_signal","flat","bot_action","bot_ev"}
        if phase=="SETTLED":
            fields.add("net")
            if row.get("net") is not None:
                fields.add("exit_quote")
        if set(row)!=fields or type(row["flat"]) is not bool or not finite(row["bot_signal"]) or (
                row["bot_ev"] is not None and not finite(row["bot_ev"])):
            raise ValueError("legacy_row")
        if not isinstance(row["bot_action"],str) or not re.fullmatch(r"[A-Z0-9_]{1,64}",row["bot_action"]):
            raise ValueError("legacy_action")
        f=row["f"]
        if set(f)!={"r5","r15","r60","active15","vol30","regime","stop_bps","target_bps"} or (
                f["regime"] not in ("ILLIQUID","UP","DOWN","RECOVERY","RANGE","MIXED")
                or not all(finite(v) for k,v in f.items() if k!="regime")):
            raise ValueError("legacy_features")
        check_quote(row["entry_quote"],slot)
        if not 0<=w["observed_at"]-row["entry_quote"]["t"]<=20:
            raise ValueError("legacy_entry_age")
        if phase=="SETTLED":
            if row["net"] is None:
                if at<slot+PERIOD+GRACE:
                    raise ValueError("legacy_missing_too_early")
            else:
                check_quote(row["exit_quote"],slot+PERIOD)
                if row["exit_quote"]["t"]>at or not finite(row["net"]) or not math.isclose(
                        row["net"],quote_net(row["entry_quote"]["ask"],row["exit_quote"]["bid"]),
                        rel_tol=1e-9,abs_tol=1e-8):
                    raise ValueError("legacy_net")
    encoded(w,16*1024)
    return {"event":phase,"window":w,"logged_at":log["timestamp"],"source":"render_app_log",
            "log_id":str(log["id"])[:128],"version":VERSION}


def entry_of(settled):
    frozen=copy.deepcopy(settled)
    for row in frozen["rows"]:
        row.pop("net",None)
        row.pop("exit_quote",None)
    return frozen


def recover(root, logs, service):
    """Append exact original paired windows, preserving orphan log evidence.

    First save provenance; the paired outcome is eligible for learning only
    after its original freeze is present and matches every recorded input.
    An ambiguous slot is never picked by guessing the correct revision.
    """
    if len(logs)>MAX_EVENTS:
        raise ValueError("legacy_event_limit")
    root=Path(root)
    valid={}
    invalid=0
    for log in logs:
        try:
            item=validate(log,service)
        except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
            invalid+=1
            continue
        slot=item["window"]["slot"]
        key=(slot,item["event"])
        digest=hashlib.sha256(encoded(item["window"])).hexdigest()
        valid.setdefault(key,{})[digest]=item
        append(root,"legacy_log",f"{VERSION}:{slot:016d}:{item['event']}",item,now=epoch(item["logged_at"]))
    paired=orphan=conflicts=measured=missing=0
    first=last=None
    for slot in sorted({k[0] for k in valid}):
        freezes=valid.get((slot,"FROZEN"),{})
        settles=valid.get((slot,"SETTLED"),{})
        if len(freezes)>1 or len(settles)>1:
            conflicts+=1
            continue
        if not freezes or not settles:
            orphan+=1
            continue
        f=next(iter(freezes.values()))
        s=next(iter(settles.values()))
        if entry_of(s["window"])!=f["window"] or epoch(s["logged_at"])<epoch(f["logged_at"]):
            conflicts+=1
            continue
        try:
            save_window(root,VERSION,"frozen",f["window"],epoch(f["logged_at"]))
            save_window(root,VERSION,"settled",s["window"],epoch(s["logged_at"]))
        except ValueError as exc:
            if str(exc)!="research_archive_conflict":
                raise
            conflicts+=1
            continue
        paired+=1
        measured+=sum(row["net"] is not None for row in s["window"]["rows"])
        missing+=sum(row["net"] is None for row in s["window"]["rows"])
        first=slot if first is None else first
        last=slot
    return {"state":"COMPLETE" if paired and not invalid and not conflicts else "PARTIAL",
            "source":"render_app_log","version":VERSION,"query_start":START,"query_end":END,
            "log_events":len(logs),"invalid_events":invalid,"paired_windows":paired,
            "unpaired_slots":orphan,"conflicting_slots":conflicts,
            "measured_symbol_outcomes":measured,"missing_symbol_outcomes":missing,
            "first_slot":first,"last_slot":last,"order_authority":False,"auto_promotion":False}


def get_json(session,url,headers,params=None):
    with session.get(url,headers=headers,params=params,timeout=(4,10),
                     stream=True,allow_redirects=False) as response:
        if response.status_code!=200:
            raise ValueError("legacy_http_"+str(response.status_code))
        data=bytearray()
        for chunk in response.iter_content(65536):
            if len(data)+len(chunk)>MAX_RESPONSE:
                raise ValueError("legacy_response_limit")
            data.extend(chunk)
        return json.loads(data)


def fetch_logs(session, service, key):
    headers={"Authorization":"Bearer "+key,"Accept":"application/json"}
    info=get_json(session,API+"/services/"+service,headers)
    if info.get("id")!=service or info.get("repo","").rstrip("/")!=EXPECTED_REPO:
        raise ValueError("legacy_service_mismatch")
    owner=info.get("ownerId")
    if not isinstance(owner,str) or not re.fullmatch(r"(tea|usr)-[a-z0-9]+",owner):
        raise ValueError("legacy_owner")
    start,end=START,END
    logs=[]
    for _ in range(MAX_PAGES):
        page=get_json(session,API+"/logs",headers,{"ownerId":owner,"resource":service,
            "startTime":start,"endTime":end,"direction":"forward","limit":100,
            "type":"app","text":PREFIX})
        part=page.get("logs")
        if not isinstance(part,list) or len(part)>100 or type(page.get("hasMore")) is not bool:
            raise ValueError("legacy_page")
        logs.extend(part)
        if not page["hasMore"]:
            return logs
        ns,ne=page["nextStartTime"],page["nextEndTime"]
        if not epoch(start)<epoch(ns)<=epoch(ne)<=epoch(end):
            raise ValueError("legacy_pagination")
        start,end=ns,ne
    raise ValueError("legacy_page_limit")


def run(root):
    """One-time, bounded worker; never executes in the trading loop."""
    root=Path(root)
    marker=root/MARKER
    existing=read_file(root,MARKER)
    if existing is not None:
        return {"state":"ALREADY_RECORDED","paired_windows":existing.get("paired_windows")}
    if not mounted_render_disk(root) or not disk_budget(root,refresh=True).get("telemetry_allowed"):
        return {"state":"STORAGE_DEFERRED"}
    if not export_memory_status(reserve_mb=128).get("allowed"):
        return {"state":"MEMORY_DEFERRED"}
    service=os.getenv("RENDER_SERVICE_ID","")
    key=os.getenv("RENDER_API_KEY","")
    if not key or not re.fullmatch(r"srv-[a-z0-9]+",service):
        return {"state":"RENDER_ACCESS_UNAVAILABLE"}
    import requests
    with requests.Session() as session:
        logs=fetch_logs(session,service,key)
    if not disk_budget(root,refresh=True).get("telemetry_allowed"):
        return {"state":"STORAGE_DEFERRED"}
    result=recover(root,logs,service)
    if not result["paired_windows"]:
        return result
    result["recovered_at_utc"]=datetime.now(timezone.utc).isoformat()
    append(root,"legacy_recovery",VERSION+":20261205",result)
    tmp=marker.with_suffix(".tmp")
    try:
        with tmp.open("w",encoding="utf-8") as f:
            json.dump(result,f,sort_keys=True,allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,marker)
    finally:
        tmp.unlink(missing_ok=True)
    return result
