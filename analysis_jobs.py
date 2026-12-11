"""Single, memory-guarded analysis job with a disk-backed download.

Only report files are temporary; source journals and broker state are read-only.
The browser polls small status responses instead of holding an idle export GET.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, memory_snapshot

READY_SECONDS = 900
MAX_BUILD_SECONDS = 13 * 60  # established short-report budget
LONG_REPORT_LIMIT_SECONDS = 30 * 60
EXTRA_SECONDS_PER_DAY = 45


def report_build_budget(days):
    """One finite, server-selected budget for the entire report, including SHA.
    
    Preserve the proven short-period limit. Longer exports have more source
    rows and encoding work; they must not fail merely for using the short
    report budget. The existing resource checks and single-job lock stay on.
    """
    if type(days) is not int or not 1 <= days <= 30:
        raise ValueError("days_must_be_1_to_30")
    return min(LONG_REPORT_LIMIT_SECONDS,
               MAX_BUILD_SECONDS + EXTRA_SECONDS_PER_DAY * max(0, days - 7))


class AnalysisJobs:
    def __init__(self):
        self.lock = threading.RLock()
        self.job = None

    def _discard(self):
        if self.job:
            for key in ('download_handle','handle'):
                if self.job.get(key):
                    self.job[key].close()
        self.job = None

    def _expire(self):
        if self.job and self.job['phase'] in {'ready', 'error'}:
            if time.monotonic() - self.job.get('finished', time.monotonic()) > READY_SECONDS:
                self._discard()

    def _status(self):
        if not self.job:
            return {'phase': 'idle'}
        job = self.job
        result = {key: job.get(key) for key in (
            'id', 'days', 'phase', 'started_utc', 'filename', 'size_bytes',
            'sha256', 'error', 'memory_before', 'memory_after','stage','rows_processed',
            'build_budget_seconds')}
        end = job.get('finished', time.monotonic())
        result['elapsed_seconds'] = max(0, int(end - job.get('started_monotonic', end)))
        return result

    def status(self, job_id=None):
        with self.lock:
            self._expire()
            if job_id and (not self.job or self.job['id'] != job_id):
                return {'phase': 'expired', 'error': 'report_expired'}
            return self._status()

    def start(self, days, state_dir, version):
        if type(days) is not int or not 1 <= days <= 30:
            return {'phase': 'blocked', 'error': 'days_must_be_1_to_30'}, 400
        with self.lock:
            self._expire()
            if self.job and self.job['phase'] in {'building', 'downloading'}:
                if self.job['days'] != days:
                    return {'phase': 'blocked', 'error': 'another_report_in_progress'}, 429
                return self._status(), 202
            if self.job and self.job['phase'] == 'ready' and self.job['days'] == days:
                return self._status(), 200
            if not HEAVY_WORK_LOCK.acquire(blocking=False):
                return {'phase': 'blocked', 'error': 'heavy_work_in_progress'}, 429
            try:
                memory = export_memory_status()
            except Exception:
                HEAVY_WORK_LOCK.release()
                return {'phase': 'blocked', 'error': 'MEMORY_STATUS_UNAVAILABLE'}, 503
            if not memory['allowed']:
                HEAVY_WORK_LOCK.release()
                return {'phase': 'blocked', 'error': memory['error'], 'memory': memory}, 503
            try:
                if shutil.disk_usage(tempfile.gettempdir()).free < 128 * 1024**2:
                    HEAVY_WORK_LOCK.release()
                    return {'phase': 'blocked', 'error': 'report_temporary_space_low'}, 503
                self._discard()
                stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
                job_id = secrets.token_urlsafe(20)
                budget = report_build_budget(days)
                self.job = {
                    'id': job_id, 'days': days, 'phase': 'building',
                    'started_utc': datetime.now(timezone.utc).isoformat(),
                    'started_monotonic': time.monotonic(),
                    'build_budget_seconds': budget,
                    'filename': f'TradingBot_AI_ANALYSE_{days}d_{stamp}UTC.zip',
                    'memory_before': memory_snapshot(), 'error': '',
                    'stage':'PREPARING','rows_processed':0,
                }
                worker = threading.Thread(target=self._build,
                    args=(job_id, days, state_dir, version, budget), name='analysis-export', daemon=True)
                worker.start()
                return self._status(), 202
            except Exception:
                HEAVY_WORK_LOCK.release()
                self._discard()
                raise

    def _progress(self,job_id,stage,rows):
        with self.lock:
            if not self.job or self.job['id']!=job_id or self.job['phase']!='building':
                return
            changed=self.job.get('stage')!=stage
            self.job.update(stage=stage,rows_processed=rows)
        if changed:
            print('ANALYSIS_EXPORT_PROGRESS '+json.dumps({'stage':stage,'rows_processed':rows}),flush=True)

    def _build(self, job_id, days, state_dir, version, budget):
        handle = None
        started = time.monotonic()
        try:
            print('ANALYSIS_EXPORT_START ' + json.dumps({'days': days, 'build_budget_seconds': budget, 'memory': memory_snapshot()}), flush=True)
            from trade_export import build_ai_analysis_export_file
            from report_streaming import progress_reporting, report_deadline, check_report_deadline
            with report_deadline(started + budget), progress_reporting(lambda stage,rows:self._progress(job_id,stage,rows)):
                handle, manifest = build_ai_analysis_export_file(days, state_dir, version)
                check_report_deadline()
                with self.lock:
                    rows=self.job.get('rows_processed',0) if self.job and self.job['id']==job_id else 0
                self._progress(job_id,'VERIFYING',rows)
                digest = hashlib.sha256()
                size = 0
                while chunk := handle.read(256 * 1024):
                    check_report_deadline()
                    digest.update(chunk)
                    size += len(chunk)
                check_report_deadline()
                handle.seek(0)
            with self.lock:
                if not self.job or self.job['id'] != job_id:
                    handle.close()
                    return
                self.job.update(phase='ready', stage='READY', handle=handle, size_bytes=size,
                    sha256=digest.hexdigest(), schema=manifest.get('export_schema', ''),
                    finished=time.monotonic(), memory_after=memory_snapshot())
                handle = None  # the job owns the descriptor until download/expiry
            print('ANALYSIS_EXPORT_READY ' + json.dumps({'days': days, 'bytes': size,
                'seconds': round(time.monotonic()-started, 3), 'memory': memory_snapshot()}), flush=True)
        except Exception as exc:
            if handle:
                handle.close()
            failure = str(exc).split(':', 1)[0]
            code = failure if failure in {
                'REPORT_MEMORY_PRESSURE', 'REPORT_TEMPORARY_SPACE_LOW',
                'MEMORY_STATUS_UNAVAILABLE', 'REPORT_ROW_TOO_LARGE', 'REPORT_BUILD_TIMEOUT'} else 'report_build_failed'
            with self.lock:
                if self.job and self.job['id'] == job_id:
                    self.job.update(phase='error', error=code, finished=time.monotonic(),
                                    memory_after=memory_snapshot())
            print('ANALYSIS_EXPORT_FAILED ' + json.dumps({'days': days, 'error': code,
                'exception': type(exc).__name__, 'memory': memory_snapshot()}), flush=True)
        finally:
            HEAVY_WORK_LOCK.release()

    def begin_download(self, job_id):
        with self.lock:
            self._expire()
            if not self.job or self.job['id'] != job_id:
                return None, 'report_expired'
            if self.job['phase'] != 'ready':
                return None, 'report_not_ready'
            # The WSGI response owns a duplicate descriptor, not the cached
            # archive. Aborted network/local writes can retry the same ZIP
            # within the original fixed TTL; no new file or concurrent stream.
            fd=None
            try:
                fd=os.dup(self.job['handle'].fileno())
                os.lseek(fd,0,os.SEEK_SET)
                download=os.fdopen(fd,'rb',buffering=0)
                fd=None
            except OSError:
                if fd is not None:
                    os.close(fd)
                return None,'report_download_failed'
            self.job.update(phase='downloading',download_handle=download)
            return {**self.job,'handle':download}, ''

    def finish_download(self, job_id, handle=None):
        with self.lock:
            if self.job and self.job['id']==job_id and self.job['phase']=='downloading':
                current=self.job.get('download_handle')
                if handle is not None and current is not handle:
                    return
                if current is not None:
                    current.close()
                self.job.pop('download_handle',None)
                self.job['phase']='ready'
                self._expire()


ANALYSIS_JOBS = AnalysisJobs()
