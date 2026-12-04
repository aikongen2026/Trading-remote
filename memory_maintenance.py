"""Twice-daily in-process, best-effort memory maintenance.

Do not touch orders, active caches, database files, network connections,
kernel limits or process lifecycle. Reuse the optional-work mutex.
"""
from __future__ import annotations

import ctypes
import gc
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memory_runtime import HEAVY_WORK_LOCK, MIB, memory_snapshot

HOURS = (3, 13)
WINDOW_MINUTES = 30
ZONE = 'Europe/Oslo'
STATUS_FILE = 'memory_maintenance_status.json'
METRICS = ('process_rss_bytes', 'cgroup_current_bytes', 'cgroup_working_set_bytes',
           'cgroup_raw_headroom_bytes', 'cgroup_working_set_headroom_bytes',
           'cgroup_limit_bytes', 'oom_events', 'oom_kills', 'memory_limit_events')


def scheduled_slot(now):
    """Two nonoverlapping local windows per day, DST-aware."""
    if now.tzinfo is None:
        return None
    try:
        local = now.astimezone(ZoneInfo(ZONE))
    except (ZoneInfoNotFoundError, ValueError, OverflowError):
        return None
    if local.hour not in HOURS or local.minute >= WINDOW_MINUTES:
        return None
    return local.strftime('%Y-%m-%dT%H:00')


def trim_unused_allocator_pages():
    """Return unused glibc heap pages if supported, not OS-wide cache."""
    if not sys.platform.startswith('linux'):
        return None
    try:
        fn = ctypes.CDLL(None).malloc_trim
        fn.argtypes = [ctypes.c_size_t]
        fn.restype = ctypes.c_int
        return bool(fn(0))
    except (AttributeError, OSError, ValueError):
        return None


def _metrics():
    snapshot = memory_snapshot()
    return {k: v if isinstance(v := snapshot.get(k), int) and not isinstance(v, bool)
            and v >= 0 else None for k in METRICS}


def _delta(before, after, name):
    a, b = before.get(name), after.get(name)
    return a - b if a is not None and b is not None else None


class MemoryMaintenance:
    def __init__(self, state_dir):
        self.path = Path(state_dir) / STATUS_FILE
        self.last_slot = ''
        self.deferred_slot = ''
        try:
            with self.path.open('r', encoding='utf-8') as stream:
                raw = stream.read(4097)
            if len(raw) <= 4096:
                stamp = json.loads(raw).get('slot', '')
                parsed = datetime.strptime(stamp, '%Y-%m-%dT%H:00')
                if parsed.hour in HOURS and stamp <= datetime.now(ZoneInfo(ZONE)).strftime('%Y-%m-%dT%H:00'):
                    self.last_slot = stamp
        except (OSError, ValueError, AttributeError, TypeError, ZoneInfoNotFoundError):
            pass

    def schedule(self):
        return {'timezone': ZONE, 'times': ['03:00', '13:00'],
                'retry_window_minutes': WINDOW_MINUTES, 'last_attempt_slot': self.last_slot or None,
                'mode': 'young_gc_and_allocator_trim_only'}

    def _save(self, result):
        pending = self.path.with_suffix('.tmp')
        try:
            pending.write_text(json.dumps(result, sort_keys=True, allow_nan=False), encoding='utf-8')
            os.replace(pending, self.path)
            return True
        except (OSError, ValueError, TypeError):
            return False
        finally:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass

    def tick(self, now=None):
        now = now or datetime.now(timezone.utc)
        slot = scheduled_slot(now)
        if slot is None or slot <= self.last_slot:
            return None
        if not HEAVY_WORK_LOCK.acquire(blocking=False):
            if self.deferred_slot != slot:
                self.deferred_slot = slot
                return {'slot': slot, 'state': 'deferred', 'reason': 'HEAVY_WORK_IN_PROGRESS',
                        'retry_window_minutes': WINDOW_MINUTES}
            return None
        try:
            # Recheck after acquiring the lock; one attempt per slot.
            if slot <= self.last_slot:
                return None
            self.last_slot = slot
            started = time.monotonic()
            result = {'slot': slot, 'timezone': ZONE, 'utc': now.astimezone(timezone.utc).isoformat(),
                      'state': 'completed', 'gc_generation': 0,
                      'gc_collected': None, 'allocator_trim_released': None,
                      'before': {}, 'after': {}}
            try:
                result['before'] = _metrics()
                result['gc_collected'] = gc.collect(0)
                result['allocator_trim_released'] = trim_unused_allocator_pages()
                result['after'] = _metrics()
            except Exception as exc:
                # Keep monitoring alive; only the exception class is reported.
                result.update(state='error', error=type(exc).__name__)
            result['duration_ms'] = round((time.monotonic() - started) * 1000, 2)
            result['rss_released_bytes'] = _delta(result['before'], result['after'], 'process_rss_bytes')
            result['working_set_released_bytes'] = _delta(result['before'], result['after'], 'cgroup_working_set_bytes')
            headroom = result['after'].get('cgroup_working_set_headroom_bytes')
            result['headroom_state'] = ('unknown' if headroom is None else 'low' if headroom < 64*MIB else 'ok')
            result['status_persisted'] = self._save(result)
            return result
        finally:
            HEAVY_WORK_LOCK.release()
