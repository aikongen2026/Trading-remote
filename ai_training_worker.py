"""Isolated bounded training on existing local PAPER evidence."""
import json
import time
from pathlib import Path

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, MIB
from resource_policy import disk_budget, small_research_allowed
from trading_intelligence_v6 import MODEL_FILE, VERSION, read_json, train, summary, epoch

def admission():
    guard=export_memory_status(reserve_mb=192)
    raw=guard.get('cgroup_raw_headroom_bytes')
    return guard['allowed'] and (raw is None or raw>=128*MIB)

def tick(state_dir, now=None):
    """Run at most every six hours per completed model report; retry deferrals.

    Called synchronously by the independent scheduler, never the trading loop.
    No network, new API requests, order authority or full journal load.
    """
    from paper_research import SYMBOLS, RESEARCH_BARS, clean_bars, load_candles, load_long_history
    root=Path(state_dir)
    now=time.time() if now is None else now
    old=read_json(root/MODEL_FILE,64*1024)
    age=epoch(old.get('asof'))
    if old.get('version')==VERSION and age is not None and 0<=now-age<21600:
        return {'state':'CURRENT'}
    status=read_json(root/'status.json',2*1024*1024)
    updated=epoch(status.get('last_update'))
    if (status.get('paper') is not True or status.get('auth_ok') is not True
            or updated is None or not -2<=now-updated<=90):
        return {'state':'PAPER_STATUS_UNAVAILABLE'}
    if not small_research_allowed(disk_budget(root,refresh=True)):
        return {'state':'STORAGE_DEFERRED'}
    if not HEAVY_WORK_LOCK.acquire(blocking=False):
        return {'state':'HEAVY_WORK_DEFERRED'}
    try:
        if not admission():
            return {'state':'MEMORY_DEFERRED','stage':'before_history'}
        history=load_long_history(root)
        live=load_candles(root)
        for s in SYMBOLS:
            history[s]=clean_bars(history.get(s,[])+live.get(s,[]),now=now,limit=RESEARCH_BARS)
        del live
        if not admission():
            return {'state':'MEMORY_DEFERRED','stage':'after_history'}
        prior=read_json(root/'paper_research_results.json')
        result=train(root,history,prior.get('symbols') or {},prior,now=now,memory_ok=admission)
        raw=json.dumps(result,sort_keys=True,allow_nan=False,separators=(',',':')).encode()
        if len(raw)>64*1024:
            return {'state':'SIZE_DEFERRED'}
        if not small_research_allowed(disk_budget(root,refresh=True)):
            return {'state':'STORAGE_DEFERRED'}
        # Never erase previous usable models when current evidence is deficient.
        if old.get('trained_models',0)>0 and result['trained_models']==0:
            return {'state':'NO_NEW_USABLE_MODELS','attempt':summary(result)}
        path=root/MODEL_FILE
        pending=path.with_suffix('.tmp')
        try:
            pending.write_bytes(raw)
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)
        return {'state':'COMPLETED','result':summary(result)}
    except Exception as exc:
        return {'state':'DEFERRED','error_type':type(exc).__name__}
    finally:
        HEAVY_WORK_LOCK.release()
