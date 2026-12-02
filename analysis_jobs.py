"""Single, memory-guarded analysis job with a disk-backed download.

Only report files are temporary; source journals and broker state are read-only.
The browser polls small status responses instead of holding an idle export GET.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone

from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, memory_snapshot

READY_SECONDS = 900


class AnalysisJobs:
    def __init__(self):
        self.lock = threading.RLock()
        self.job = None

    def _discard(self):
        if self.job and self.job.get('handle'):
            self.job['handle'].close()
        self.job = None

    def _expire(self):
        if self.job and self.job['phase'] in {'ready', 'error'}:
            if time.monotonic() - self.job.get('finished', time.monotonic()) > READY_SECONDS:
                self._discard()

    def _status(self):
        if not self.job:
            return {'phase': 'idle'}
        job = self.job
        return {key: job.get(key) for key in (
            'id', 'days', 'phase', 'started_utc', 'filename', 'size_bytes',
            'sha256', 'error', 'memory_before', 'memory_after')}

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
                self.job = {
                    'id': job_id, 'days': days, 'phase': 'building',
                    'started_utc': datetime.now(timezone.utc).isoformat(),
                    'filename': f'TradingBot_AI_ANALYSE_{days}d_{stamp}UTC.zip',
                    'memory_before': memory_snapshot(), 'error': '',
                }
                worker = threading.Thread(target=self._build,
                    args=(job_id, days, state_dir, version), name='analysis-export', daemon=True)
                worker.start()
                return self._status(), 202
            except Exception:
                HEAVY_WORK_LOCK.release()
                self._discard()
                raise

    def _build(self, job_id, days, state_dir, version):
        handle = None
        started = time.monotonic()
        try:
            print('ANALYSIS_EXPORT_START ' + json.dumps({'days': days, 'memory': memory_snapshot()}), flush=True)
            from trade_export import build_ai_analysis_export_file
            handle, manifest = build_ai_analysis_export_file(days, state_dir, version)
            digest = hashlib.sha256()
            size = 0
            while chunk := handle.read(256 * 1024):
                digest.update(chunk)
                size += len(chunk)
            handle.seek(0)
            with self.lock:
                if not self.job or self.job['id'] != job_id:
                    handle.close()
                    return
                self.job.update(phase='ready', handle=handle, size_bytes=size,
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
                'MEMORY_STATUS_UNAVAILABLE', 'REPORT_ROW_TOO_LARGE'} else 'report_build_failed'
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
            self.job['phase'] = 'downloading'
            self.job['handle'].seek(0)
            return dict(self.job), ''

    def finish_download(self, job_id):
        with self.lock:
            if self.job and self.job['id'] == job_id:
                self._discard()


ANALYSIS_JOBS = AnalysisJobs()
