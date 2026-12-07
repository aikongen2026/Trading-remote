"""Bounded REST fallback reuse for flat candidates; never an execution gate.

The existing streaming cache is consulted first on every loop. Only the
fallback network requests for verified flat symbols may be reused for three
seconds. Held/pending/uncertain symbols keep their existing request cadence.
"""
from __future__ import annotations

import math
import threading
import time

from execution_guard import symbol_key
from trade_health import quote_health

RETRY_SECONDS = 3.
MAX_SYMBOLS = 512
MAX_ORDER_NODES = 2048


def priority_symbols(market, symbols, *, broker_fresh, positions, open_orders, plans, guard):
    """Conservative bypass set; unknown broker exposure disables reuse."""
    all_symbols = set(symbols)
    if (broker_fresh is not True or not isinstance(positions, list)
            or not isinstance(open_orders, list) or len(open_orders) >= 500
            or not isinstance(plans, dict) or guard is None):
        return all_symbols
    protected = set()
    try:
        for row in positions:
            if not isinstance(row, dict) or not symbol_key(row.get('symbol')):
                return all_symbols
            protected.add(symbol_key(row['symbol']))
        stack = list(open_orders)
        count = 0
        while stack:
            row = stack.pop()
            count += 1
            if count > MAX_ORDER_NODES or not isinstance(row, dict) or not symbol_key(row.get('symbol')):
                return all_symbols
            protected.add(symbol_key(row['symbol']))
            legs = row.get('legs')
            if legs is not None:
                if not isinstance(legs, list) or count + len(stack) + len(legs) > MAX_ORDER_NODES:
                    return all_symbols
                stack.extend(legs)
        return {s for s in all_symbols if symbol_key(s) in protected
                or (str(market).upper()+':'+str(s).upper()) in plans
                or guard.entry_blocked(market,s) or guard.get_exit(market,s)}
    except Exception:
        return all_symbols


class FlatQuoteFallback:
    """In-process, per-feed/session, bounded cache; no new network or scheduler."""
    def __init__(self, *, clock=time.monotonic, wall=time.time):
        self.clock = clock
        self.wall = wall
        self._lock = threading.Lock()
        self._scope = None
        self._generation = 0
        self._flat = set()
        self._entries = {}
        self._stale_sec = 0
        self._counts = dict(rest_calls=0,rest_symbols=0,
                            reused_fresh_symbols=0,cooled_missing_symbols=0)

    def prepare(self, scope, symbols, priority, stale_sec):
        with self._lock:
            self._generation += 1
            try:
                age = float(stale_sec)
                allowed = (set(symbols)-set(priority)) if len(symbols)<=MAX_SYMBOLS and math.isfinite(age) and age>0 else set()
            except (TypeError, ValueError, OverflowError):
                age, allowed = 0, set()
            key = (scope,age)
            if key != self._scope:
                self._entries.clear()
                self._scope = key
            self._flat = allowed
            self._stale_sec = age
            self._entries = {s:v for s,v in self._entries.items() if s in allowed}

    @staticmethod
    def _fresh(row, now, stale_sec):
        if not isinstance(row, dict):
            return None
        at = row.get('t') or row.get('timestamp')
        # Cache only the consumed quote fields and a real, bounded event timestamp.
        if not isinstance(at,str) or len(at)>80:
            return None
        if not quote_health(row.get('bp'),row.get('ap'),at,now,stale_sec)['fresh']:
            return None
        return {'bp':float(row['bp']),'ap':float(row['ap']),'t':at}

    def fetch(self, symbols, rest_fetch):
        symbols = list(dict.fromkeys(symbols))
        if not symbols:
            return {}
        now, wall = self.clock(), self.wall()
        result, missing = {}, []
        with self._lock:
            generation, stale_sec = self._generation, self._stale_sec
            flat = self._flat
            for s in symbols:
                entry = self._entries.get(s) if s in flat else None
                if entry is not None:
                    seen, observed, quote = entry
                    if 0<=now-seen<RETRY_SECONDS and 0<=wall-observed<RETRY_SECONDS+1:
                        if quote is None:
                            self._counts['cooled_missing_symbols'] += 1
                            continue
                        valid = self._fresh(quote,wall,stale_sec)
                        if valid is not None:
                            result[s.upper()] = valid
                            self._counts['reused_fresh_symbols'] += 1
                            continue
                missing.append(s)
            if missing:
                self._counts['rest_calls'] += 1
                self._counts['rest_symbols'] += len(missing)
        if not missing:
            return result
        # Never hold the lock across I/O. Exceptions do not seed the cache.
        response = rest_fetch(missing)
        if response is None:
            response = {}
        if not isinstance(response,dict):
            raise ValueError('invalid_quote_response')
        result.update(response)
        seen, observed = self.clock(), self.wall()
        with self._lock:
            if generation == self._generation:
                for s in missing:
                    if s in self._flat:
                        row=response.get(s.upper())
                        self._entries[s]=(seen,observed,self._fresh(row,observed,stale_sec))
        return result

    def summary(self):
        with self._lock:
            return {**self._counts,'cached_entries':len(self._entries),
                    'reuse_seconds':RETRY_SECONDS,'flat_symbols':len(self._flat)}
