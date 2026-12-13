"""Isolated bounded training on existing local PAPER evidence."""
import json
import os
import sqlite3
import stat
import time
from pathlib import Path

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, MIB
from resource_policy import disk_budget, small_research_allowed
from trading_intelligence_v6 import MODEL_FILE, MODEL_LIMIT, VERSION, read_json, read_current_model, publish_runtime_model, train, summary, epoch

WORKING_RESERVE_MIB = 192
RAW_RESERVE_BYTES = 128*MIB
CACHE_KEEP_BYTES = 16*MIB
CACHE_ADVICE_ATTEMPTS = 2
CACHE_ADVICE_MAX_ATTEMPTS = 8
CACHE_ADVICE_EXTENSION_INTERVAL_SEC = 5.0
CACHE_ADVICE_EXTENSION_MIN_GAIN_BYTES = 32*MIB
# Explicitly scoped history files, never a glob, WAL, SHM or broker state.
HISTORY_CACHE_FILES = ('learning_v3.sqlite','runtime_audit.sqlite','research_archive.sqlite')


def admission(guard=None):
    guard=export_memory_status(reserve_mb=WORKING_RESERVE_MIB) if guard is None else guard
    raw=guard.get('cgroup_raw_headroom_bytes')
    return guard['allowed'] and (raw is None or raw>=RAW_RESERVE_BYTES)


def release_history_cache(root):
    """Best-effort Linux page-cache advice, not a database write or deletion.

    Preserve both ends of each file; request only the older middle region.
    No global cache drop, fsync, VACUUM, WAL checkpoint or kernel-limit change.
    The return value counts advice calls, never claimed bytes reclaimed.
    """
    if not all(hasattr(os,k) for k in ('posix_fadvise','POSIX_FADV_DONTNEED','O_NOFOLLOW')):
        return 0
    try:
        page=os.sysconf('SC_PAGESIZE')
        if page<=0:
            return 0
    except (OSError,ValueError,AttributeError):
        return 0
    start=((CACHE_KEEP_BYTES+page-1)//page)*page
    count=0
    for name in HISTORY_CACHE_FILES:
        fd=None
        try:
            fd=os.open(Path(root)/name,os.O_RDONLY|os.O_NOFOLLOW|
                       getattr(os,'O_NONBLOCK',0)|getattr(os,'O_CLOEXEC',0))
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                continue
            end=((info.st_size-CACHE_KEEP_BYTES)//page)*page
            if end<=start:
                continue
            os.posix_fadvise(fd,start,end-start,os.POSIX_FADV_DONTNEED)
            count+=1
        except OSError:
            pass
        finally:
            if fd is not None:
                os.close(fd)
    return count


class TrainingAdmission:
    """One training attempt under HEAVY_WORK_LOCK; retain both memory gates.

    Only request named-file advice under measurable cache pressure. The
    original two opportunities remain; extensions require a substantial
    measured successful previous recovery, a cooldown and a hard total cap.
    No advice or extension can substitute for fresh passing memory counters.
    """
    def __init__(self,root):
        self.root=Path(root)
        self.attempts=0
        self.last_recovery_ok=False
        self.last_recovery_end=None
        self.defer_reported=False

    def _defer(self,reason,guard):
        if not self.defer_reported:
            self.defer_reported=True
            fields=('cgroup_raw_headroom_bytes','cgroup_working_set_headroom_bytes',
                    'cgroup_inactive_file_bytes','oom_events','oom_kills')
            print('AI_TRAINING_MEMORY_DEFER '+json.dumps({
                'reason':reason,'advice_attempts':self.attempts,
                'memory':{k:guard.get(k) for k in fields}},sort_keys=True),flush=True)
        return False

    def __call__(self):
        before=export_memory_status(reserve_mb=WORKING_RESERVE_MIB)
        if admission(before):
            return True
        raw=before.get('cgroup_raw_headroom_bytes')
        inactive=before.get('cgroup_inactive_file_bytes')
        if (not before.get('allowed') or not before.get('available')
                or type(raw) is not int or type(inactive) is not int
                or not 0<=raw<RAW_RESERVE_BYTES
                or inactive<RAW_RESERVE_BYTES-raw):
            return self._defer('INSUFFICIENT_MEASURED_HEADROOM_OR_CACHE',before)
        if self.attempts>=CACHE_ADVICE_MAX_ATTEMPTS:
            return self._defer('CACHE_ADVICE_TOTAL_LIMIT',before)
        if self.attempts>=CACHE_ADVICE_ATTEMPTS:
            if not self.last_recovery_ok or self.last_recovery_end is None:
                return self._defer('CACHE_ADVICE_INSUFFICIENT_PREVIOUS_GAIN',before)
            if time.monotonic()-self.last_recovery_end<CACHE_ADVICE_EXTENSION_INTERVAL_SEC:
                return self._defer('CACHE_ADVICE_EXTENSION_COOLDOWN',before)
        self.attempts+=1
        started=time.monotonic()
        advised=release_history_cache(self.root)
        after=export_memory_status(reserve_mb=WORKING_RESERVE_MIB)
        self.last_recovery_end=time.monotonic()
        allowed=admission(after)
        new_raw=after.get('cgroup_raw_headroom_bytes')
        gain=new_raw-raw if type(new_raw) is int else None
        self.last_recovery_ok=bool(advised>0 and allowed and after.get('available')
            and gain is not None and gain>=CACHE_ADVICE_EXTENSION_MIN_GAIN_BYTES
            and all(before.get(k)==after.get(k) for k in ('oom_events','oom_kills')))
        fields=('cgroup_raw_headroom_bytes','cgroup_working_set_bytes',
                'cgroup_inactive_file_bytes','oom_events','oom_kills')
        print('AI_TRAINING_CACHE_ADVICE '+json.dumps({
            'attempt':self.attempts,'advised_files':advised,'allowed':allowed,
            'duration_ms':round((self.last_recovery_end-started)*1000,2),
            'measured_raw_headroom_gain_bytes':gain,
            'extension_eligible':self.last_recovery_ok,
            'before':{k:before.get(k) for k in fields},
            'after':{k:after.get(k) for k in fields}},sort_keys=True),flush=True)
        return allowed or self._defer('CACHE_ADVICE_DID_NOT_RESTORE_RESERVES',after)


def runtime_training_allowed(budget):
    # Permit read-only training with a bounded in-process model result, NOT extra
    # persistent state writes or journal growth. Preserve the 16 MiB entry
    # guard, physical reserve, and all ordinary persistent research gates.
    remaining=budget.get('remaining_bytes')
    return (budget.get('new_entries_blocked') is False and
            type(remaining) is int and remaining>=16*MIB)

def private_report_step(root, now, budget):
    """Fit staged private historical evidence in the existing worker once."""
    parent = root / "private_v7_research"
    if not parent.exists() and not parent.is_symlink():
        return None
    from private_v7_report import evaluate, state, MAX_RESULT_BYTES

    def storage_ok(value):
        remaining = value.get("remaining_bytes")
        return (small_research_allowed(value) and value.get("new_entries_blocked") is not True
                and type(remaining) is int and remaining >= 24*MIB + MAX_RESULT_BYTES)

    if not storage_ok(budget):
        return state("STORAGE_DEFERRED")
    if not HEAVY_WORK_LOCK.acquire(blocking=False):
        return state("HEAVY_WORK_DEFERRED")
    try:
        memory_ok = TrainingAdmission(root)
        if not memory_ok():
            return state("MEMORY_DEFERRED")
        return evaluate(parent, now, memory_ok=memory_ok,
                        storage_ok=lambda: storage_ok(disk_budget(root, refresh=True)))
    finally:
        HEAVY_WORK_LOCK.release()


def tick(state_dir, now=None, *, history_fetch=None):
    """Run at most every six hours per completed model report; retry deferrals.

    Called synchronously by the independent scheduler, never the trading loop.
    Optional exact-window research data reads use existing resource/API gates.
    No order authority or full journal load.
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
    from stock_learning_universe import PLAN,JOURNAL_READER,universe
    symbols,universe_meta=universe(root,now,status=status)
    # A new training input schema requires one new fit immediately; later
    # discovery rotations must not trigger an expensive fit every five minutes.
    plan_changed=bool(symbols and (old.get('sources') or {}).get('stock',{}).get('sampling_plan')!=PLAN)
    from v7_plan_learning import SCHEMA, PATH_READER, SAMPLING_PLAN
    old_v7=(old.get('sources') or {}).get('v7_plan_learning') or {}
    v7_path_changed=old_v7.get('schema')==SCHEMA and old_v7.get('path_reader')!=PATH_READER
    v7_sampling_changed=old_v7.get('schema')==SCHEMA and old_v7.get('sampling_plan')!=SAMPLING_PLAN
    from v7_historical_replay import REPLAY_SCHEMA,REPLAY_COVERAGE_PLAN
    replay_changed=(old_v7.get('schema')==SCHEMA and
        ((old.get('sources') or {}).get('v7_replay') or {}).get('schema')!=REPLAY_SCHEMA)
    from v7_signal_intelligence import SIGNAL_SCHEMA
    old_replay=((old.get('sources') or {}).get('v7_replay') or {})
    signal_changed=(old_replay.get('schema')==REPLAY_SCHEMA and
                    (old_replay.get('signal_research') or {}).get('schema')!=SIGNAL_SCHEMA)
    replay_coverage_changed=(old_replay.get('schema')==REPLAY_SCHEMA and
                             old_replay.get('coverage_plan')!=REPLAY_COVERAGE_PLAN)
    old_journal=(((old.get('sources') or {}).get('decisions') or {}).get('stock_coverage') or {})
    journal_reader_changed=bool(old_journal and old_journal.get('journal_reader')!=JOURNAL_READER)
    from trading_intelligence_v6 import CRYPTO_SAMPLER_TRAVERSAL
    old_crypto=(((old.get('sources') or {}).get('decisions') or {}).get('crypto_coverage') or {})
    crypto_sampler_changed=bool(old_crypto and old_crypto.get('traversal')!=CRYPTO_SAMPLER_TRAVERSAL)
    from v7_multistrategy import SCHEMA as MULTISTRATEGY_SCHEMA
    multistrategy_changed=(old_v7.get('schema')==SCHEMA and
        ((old.get('sources') or {}).get('v7_multistrategy') or {}).get('schema')!=MULTISTRATEGY_SCHEMA)
    current=current and not plan_changed and not v7_path_changed and not v7_sampling_changed and not replay_changed and not signal_changed and not replay_coverage_changed and not journal_reader_changed and not crypto_sampler_changed and not multistrategy_changed
    budget=disk_budget(root,refresh=True)
    private = private_report_step(root, now, budget)
    if private and private["state"] == "FITTED":
        # One bounded historical fit in this scheduler turn; ordinary live
        # research resumes on the next normal tick. Never change active model.
        return {"state":"PRIVATE_REPORT_FITTED", "private_report_learning":private}
    if current:
        if budget.get('telemetry_allowed') is True:
            try:
                from research_archive import archive_json
                added=archive_json(root,'model',MODEL_FILE)
                if added:
                    print('RESEARCH_ARCHIVE_MODEL '+json.dumps({'new_versions':added}),flush=True)
            except (OSError,ValueError,TypeError,sqlite3.Error) as exc:
                return {'state':'ARCHIVE_DEFERRED','error_type':type(exc).__name__}
        return {'state':'CURRENT','asof':old.get('asof'),'next_due_epoch':age+21600,
                'model_id':old.get('model_id'),'stock_universe_count':universe_meta['universe_count'],
                **({'private_report_learning':private} if private is not None else {})}
    if not (small_research_allowed(budget) or runtime_training_allowed(budget)):
        return {'state':'STORAGE_DEFERRED'}
    if not HEAVY_WORK_LOCK.acquire(blocking=False):
        return {'state':'HEAVY_WORK_DEFERRED'}
    try:
        memory_ok=TrainingAdmission(root)
        if not memory_ok():
            return {'state':'MEMORY_DEFERRED','stage':'before_history',
                    'stock_plan_changed':plan_changed,'v7_path_changed':v7_path_changed,
                    'v7_sampling_changed':v7_sampling_changed,'v7_replay_changed':replay_changed,
                    'v7_signal_changed':signal_changed,'v7_replay_coverage_changed':replay_coverage_changed,
                    'journal_reader_changed':journal_reader_changed,
                    'crypto_sampler_changed':crypto_sampler_changed,
                    'v7_multistrategy_changed':multistrategy_changed}
        history=load_long_history(root)
        live=load_candles(root)
        for s in SYMBOLS:
            history[s]=clean_bars(history.get(s,[])+live.get(s,[]),now=now,limit=RESEARCH_BARS)
        del live
        if not memory_ok():
            return {'state':'MEMORY_DEFERRED','stage':'after_history'}
        prior=read_json(root/'paper_research_results.json')
        result=train(root,history,prior.get('symbols') or {},prior,now=now,memory_ok=memory_ok,
                     stock_selection=(symbols,universe_meta) if symbols else None,
                     **({'history_fetch':history_fetch} if history_fetch is not None else {}))
        raw=json.dumps(result,sort_keys=True,allow_nan=False,separators=(',',':')).encode()
        if len(raw)>MODEL_LIMIT:
            return {'state':'SIZE_DEFERRED','model_bytes':len(raw),'limit_bytes':MODEL_LIMIT}
        # No persistent writes under disk pressure. The model is shared with
        # the engine in RAM and is retrained after restart if not persisted.
        budget=disk_budget(root,refresh=True)
        if not memory_ok():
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
        if isinstance(exc,RuntimeError) and str(exc)=='ai_memory_deferred':
            return {'state':'MEMORY_DEFERRED','stage':'fit'}
        return {'state':'DEFERRED','error_type':type(exc).__name__}
    finally:
        HEAVY_WORK_LOCK.release()
