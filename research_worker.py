"""Bounded best-effort worker for research telemetry only, never orders.

One worker, one queued task per key, no blocking on database/network work
in submit(). Actual order/position/guard state remains synchronous.
"""
import threading
from collections import OrderedDict

class ResearchWorker:
    def __init__(self, capacity=256, start=True):
        self.capacity = capacity
        self._cv = threading.Condition()
        self._pending = OrderedDict()
        self._closed = False
        self._running = False
        self.completed = self.failed = self.coalesced = self.dropped = 0
        self.last_error = ""
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name="bounded-research", daemon=True)
            self._thread.start()

    def submit(self, key, fn, *args, **kwargs):
        with self._cv:
            if self._closed:
                self.dropped += 1
                return False
            if key in self._pending:
                # Keep the latest evidence, but preserve FIFO fairness.
                self.coalesced += 1
            elif len(self._pending) >= self.capacity:
                self.dropped += 1
                return False
            self._pending[key] = (fn, args, kwargs)
            self._cv.notify()
            return True

    def _run(self):
        while True:
            with self._cv:
                self._cv.wait_for(lambda: self._closed or self._pending)
                if self._closed and not self._pending:
                    return
                _, (fn, args, kwargs) = self._pending.popitem(last=False)
                self._running = True
            try:
                fn(*args, **kwargs)
                with self._cv:
                    self.completed += 1
            except Exception as exc:
                with self._cv:
                    self.failed += 1
                    self.last_error = type(exc).__name__
            finally:
                with self._cv:
                    self._running = False
                    self._cv.notify_all()

    def summary(self):
        with self._cv:
            return dict(pending=len(self._pending), active=self._running, capacity=self.capacity,
                        completed=self.completed, failed=self.failed, coalesced=self.coalesced,
                        dropped=self.dropped, last_error=self.last_error)

    def close(self):
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout=5)
