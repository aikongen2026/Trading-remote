"""Bounded, non-blocking, best-effort research work. Never submits orders."""
import sqlite3
import threading
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass

@dataclass
class _Task:
    seq: int
    key: object
    fn: object
    args: tuple
    kwargs: dict
    queued_at: float
    retry_once: bool = False

class ResearchWorker:
    def __init__(self, capacity=256, start=True):
        self.capacity = max(1, int(capacity))
        self._cv = threading.Condition()
        self._pending = OrderedDict()
        self._last_periodic = OrderedDict()
        self._recent = deque(maxlen=32)
        self._reasons = Counter()
        self._closed = False
        self._running = False
        self._seq = 0
        self._active_task = None
        self.completed = self.failed = self.coalesced = self.dropped = 0
        self.deferred = self.skipped = self.retried = 0
        self.max_pending = 0
        self.last_error = ""
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name="bounded-research", daemon=True)
            self._thread.start()

    def _event(self, task, state, reason, *, wait=0.0, duration=0.0, attempts=0):
        self._reasons[reason] += 1
        self._recent.append(dict(id=task.seq, key=str(task.key)[:100], status=state,
                                 reason=reason, utc=time.time(), age_sec=round(max(0.,time.monotonic()-task.queued_at),3),
                                 wait_sec=round(wait,3), run_sec=round(duration,3), attempts=attempts))

    def _enqueue(self, key, fn, args, kwargs, *, interval=0, retry_once=False):
        with self._cv:
            now = time.monotonic()
            if not self._closed and interval > 0 and key in self._last_periodic and now-self._last_periodic[key] < interval:
                # Intentional producer pacing, not lost work. Do not consume a queue slot.
                self.deferred += 1
                return True
            self._seq += 1
            task = _Task(self._seq, key, fn, args, kwargs, now, retry_once)
            if self._closed:
                self.dropped += 1
                self._event(task, "dropped", "worker_closed")
                return False
            if key in self._pending:
                self.coalesced += 1
                self._event(self._pending[key], "superseded", "newer_observation")
            elif len(self._pending) >= self.capacity:
                self.dropped += 1
                self._event(task, "dropped", "capacity_full")
                return False
            self._pending[key] = task
            self.max_pending = max(self.max_pending, len(self._pending))
            if interval > 0:
                self._last_periodic[key] = now
                self._last_periodic.move_to_end(key)
                while len(self._last_periodic) > max(16, self.capacity*4):
                    self._last_periodic.popitem(last=False)
            self._cv.notify()
            return True

    def submit(self, key, fn, *args, **kwargs):
        return self._enqueue(key, fn, args, kwargs)

    def submit_periodic(self, key, interval_sec, fn, *args, retry_once=False, **kwargs):
        """Pace recurring jobs before enqueueing; retry only explicitly idempotent work."""
        return self._enqueue(key, fn, args, kwargs, interval=max(0.,float(interval_sec)), retry_once=retry_once)

    def _run(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._closed or self._pending)
                if self._closed and not self._pending:
                    return
                _, task = self._pending.popitem(last=False)
                self._running = True
                self._active_task = task
            started = time.monotonic()
            wait = max(0., started-task.queued_at)
            attempts = 0
            error = None
            result = None
            while True:
                attempts += 1
                try:
                    result = task.fn(*task.args, **task.kwargs)
                    error = None
                    break
                except Exception as exc:
                    error = exc
                    transient = isinstance(exc, sqlite3.OperationalError) and any(s in str(exc).lower() for s in ("locked", "busy"))
                    if not (task.retry_once and attempts == 1 and transient):
                        break
                    with self._cv:
                        self.retried += 1
                    time.sleep(0.1)
            duration = time.monotonic()-started
            with self._cv:
                if error is not None:
                    self.failed += 1
                    self.last_error = type(error).__name__
                    self._event(task, "failed", "task_exception", wait=wait, duration=duration, attempts=attempts)
                elif isinstance(result, str) and result in ("skipped_interval", "skipped_budget", "skipped_no_data", "skipped_no_signal", "skipped_disabled", "skipped_size"):
                    self.skipped += 1
                    self._event(task, "skipped", result, wait=wait, duration=duration, attempts=attempts)
                else:
                    self.completed += 1
                    self._event(task, "completed", "completed", wait=wait, duration=duration, attempts=attempts)
                self._running = False
                self._active_task = None
                self._cv.notify_all()

    def summary(self):
        with self._cv:
            now = time.monotonic()
            oldest = max((now-task.queued_at for task in self._pending.values()), default=0.)
            return dict(pending=len(self._pending), active=self._running, capacity=self.capacity,
                        completed=self.completed, failed=self.failed, coalesced=self.coalesced,
                        dropped=self.dropped, deferred=self.deferred, skipped=self.skipped,
                        retried=self.retried, max_pending=self.max_pending, oldest_pending_sec=round(oldest,3),
                        reasons=dict(self._reasons), last_error=self.last_error)

    def details(self):
        with self._cv:
            return dict(recent=list(self._recent), active_id=self._active_task.seq if self._active_task else None,
                        restart_policy="Best-effort in-memory research only; pending observations are not durable. Broker state and orders are separate.")

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout=5)
