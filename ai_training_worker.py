"""Isolated bounded training on existing local PAPER evidence."""
import json
import sqlite3
import time
from pathlib import Path

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, MIB
from resource_policy import disk_budget, small_research_allowed
from trading_intelligence_v6 import MODEL_FILE, VERSION, read_json, read_current_model, publish_runtime_model, train, summary, epoch

def admission():
    guard=export_memory_status(reserve_mb=192)
    raw=guard.get('cgroup_raw_headroom_bytes')
    return guard['allowed'] and (raw is None or raw>=128*MIB)

def runtime_training_allowed(budget):
    # Permit read-only training with an in-process 64 KiB result, NOT extra
    # persistent state writes or journal growth. Preserve the 16 MiB entry
    # guard, physical reserve, and all ordinary persistent research gates.
    remaining=budget.get('remaining_bytes')
    return (budget.get('new_entries_blocked') is False and
            type(remaining) is int and remaining>=16*MIB)

def tick(state_dir, now=None):
    """Run at most every six hours per completed model report; retry deferrals.

    Called synchronously by the independent scheduler, never the trading loop.
    No network, new API requests, order authority or full journal load.
    """
    from paper_research import SYMBOLS, RESEARCH_BARS, clean_bars, load_candles, load_long_history
    root=Path(state_dir)
    now=time.time() if now is None else now
    old=read_current_model(root)
    age=epoch(old.get('asof'))
    current=old.get('version')==VERSION and age is not None and 0<=now-age<21600
    status=read_json(root/'status.json',2*1024*1024)
    updated=epoch(status.get('last_update'))
    if (status.get('paper') is not True or status.get('auth_ok') is not True
            or updated is None or not -2<=now-updated<=90):
        return {'state':'PAPER_STATUS_UNAVAILABLE'}
    budget=disk_budget(root,refresh=True)
    if current:
        if budget.get('telemetry_allowed') is True:
            try:
                from research_archive import archive_json
                added=archive_json(root,'model',MODEL_FILE)
                if added:
                    print('RESEARCH_ARCHIVE_MODEL '+json.dumps({'new_versions':added}),flush=True)
            except (OSError,ValueError,TypeError,sqlite3.Error) as exc:
                return {'state':'ARCHIVE_DEFERRED','error_type':type(exc).__name__}
        return {'state':'CURRENT'}
    if not (small_research_allowed(budget) or runtime_training_allowed(budget)):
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
        # No persistent writes under disk pressure. The model is shared with
        # the engine in RAM and is retrained after restart if not persisted.
        budget=disk_budget(root,refresh=True)
        if not admission():
            return {'state':'MEMORY_DEFERRED','stage':'before_publish'}
        if not (small_research_allowed(budget) or runtime_training_allowed(budget)):
            return {'state':'STORAGE_DEFERRED'}
        # Never overwrite the previous usable on-disk model with an empty fit.
        if old.get('trained_models',0)>0 and result['trained_models']==0:
            return {'state':'NO_NEW_USABLE_MODELS','attempt':summary(result)}
        path=root/MODEL_FILE
        if not small_research_allowed(budget) or (path.exists() and budget.get('telemetry_allowed') is not True):
            # Never replace the previous persistent fit if history cannot grow.
            publish_runtime_model(root,raw)
            return {'state':'COMPLETED_RAM_ONLY','result':summary(result)}
        if budget.get('telemetry_allowed') is True:
            from research_archive import archive_json
            added=archive_json(root,'model',MODEL_FILE,result)
            if added:
                print('RESEARCH_ARCHIVE_MODEL '+json.dumps({'new_versions':added}),flush=True)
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
