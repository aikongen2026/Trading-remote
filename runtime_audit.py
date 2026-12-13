"""Local audit evidence and indicator-independent stock risk supervision."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from execution_guard import flatten_orders, open_sell_orders


def epoch(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError):
        return None


def storage_health(state_dir):
    """Do not mistake a directory name or a writable file for a persistent disk."""
    render = str(os.getenv('RENDER', '')).lower() == 'true'
    resolved = Path(state_dir).resolve()
    persistent = not render
    # The blueprint declares /var/data as the disk mount. Render containers
    # may not expose it through ismount; use a strict resolved descendant check.
    disk = Path('/var/data').resolve()
    if render and os.name != 'nt' and disk.is_dir() and resolved.is_relative_to(disk):
        persistent = True
    if render and os.name != 'nt':
        for parent in (resolved, *resolved.parents):
            if str(parent) == '/':
                break
            if os.path.ismount(parent):
                persistent = True
                break
    return {'persistent': persistent, 'state_dir': str(resolved),
            'warning': '' if persistent else 'Render filesystem is ephemeral; audit history is lost on redeploy/restart.'}


class RuntimeAudit:
    def __init__(self, state_dir):
        self.path = str(Path(state_dir) / 'runtime_audit.sqlite')
        self.last_error = ''
        self.last_write = None
        self.last_capture = 0
        self.last_crypto_capture = 0
        try:
            with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE IF NOT EXISTS bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))')
                db.execute('CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)')
                # Preserve earlier payloads only when the current bar is revised.
                db.execute("""CREATE TABLE IF NOT EXISTS bar_revisions(
                    id INTEGER PRIMARY KEY,symbol TEXT,ts TEXT,feed TEXT,payload TEXT,replaced_at TEXT)""")
                db.execute("""CREATE TRIGGER IF NOT EXISTS archive_bar_revision
                    BEFORE UPDATE OF payload ON bars WHEN OLD.payload<>NEW.payload
                    BEGIN
                        INSERT INTO bar_revisions(symbol,ts,feed,payload,replaced_at)
                        VALUES(OLD.symbol,OLD.ts,OLD.feed,OLD.payload,
                               strftime('%Y-%m-%dT%H:%M:%fZ','now'));
                    END""")
                db.execute('CREATE INDEX IF NOT EXISTS idx_audit_events_ts ON events(ts)')
                db.execute('CREATE INDEX IF NOT EXISTS idx_audit_bars_ts ON bars(ts)')
        except Exception as exc:
            self.last_error = type(exc).__name__ + ': ' + str(exc)

    def event(self, kind, symbol, payload):
        try:
            with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                db.execute('INSERT INTO events(ts,kind,symbol,payload) VALUES(?,?,?,?)',
                           (datetime.now(timezone.utc).isoformat(), kind, symbol,
                            json.dumps(payload, ensure_ascii=False, default=str)))
            self.last_write = datetime.now(timezone.utc).isoformat()
            self.last_error = ''
        except Exception as exc:
            self.last_error = type(exc).__name__ + ': ' + str(exc)

    def capture_bars(self, bars_by_symbol, feed):
        capture_now=time.time()
        last=self.last_crypto_capture if feed=='crypto' else self.last_capture
        if capture_now-last<60:
            return 'skipped_interval'
        from resource_policy import telemetry_allowed
        if not telemetry_allowed(Path(self.path).parent):
            return 'skipped_budget'
        try:
            with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                from trade_health import stamp
                rows=[]
                for symbol,bars in bars_by_symbol.items():
                    for bar in bars:
                        if not isinstance(bar,dict):
                            continue
                        raw=bar.get('t') or bar.get('timestamp')
                        t=stamp(raw)
                        if t is None or not math.isfinite(t) or t%60 or t+60>capture_now:
                            continue
                        rows.append((symbol,str(raw),feed,json.dumps(bar)))
                db.executemany("""INSERT INTO bars VALUES(?,?,?,?)
                    ON CONFLICT(symbol,ts,feed) DO UPDATE SET payload=excluded.payload
                    WHERE bars.payload<>excluded.payload""", rows)
                # The time-window reader is separate from physical retention.
            if feed=='crypto': self.last_crypto_capture=time.time()
            else: self.last_capture=time.time()
            self.last_write = datetime.now(timezone.utc).isoformat()
            self.last_error = ''
        except Exception as exc:
            self.last_error = type(exc).__name__ + ': ' + str(exc)

    def summary(self):
        return {'last_write_utc': self.last_write, 'last_error': self.last_error,
                'retention_days': None, 'retention_policy':'PRESERVE_HISTORY', **storage_health(Path(self.path).parent)}


def read_evidence(state_dir, start, end):
    path = Path(state_dir) / 'runtime_audit.sqlite'
    result = {'events': [], 'bars': {}, 'errors': [], **storage_health(state_dir)}
    if not path.exists():
        result['errors'].append('runtime_audit.sqlite missing')
        return result
    lo, hi = epoch(start), epoch(end)
    try:
        if lo is None or hi is None or lo>hi:
            raise ValueError('audit_time_range')
        # Provider and journal timestamps are ISO-8601. Include adjacent UTC
        # dates to allow offsets, then apply the exact epoch check as before.
        first=datetime.fromtimestamp(lo-86400,timezone.utc).date().isoformat()
        last=datetime.fromtimestamp(hi+2*86400,timezone.utc).date().isoformat()
        with closing(sqlite3.connect(str(path), timeout=5)) as db:
            for ts, kind, symbol, raw in db.execute('SELECT ts,kind,symbol,payload FROM events WHERE ts>=? AND ts<? ORDER BY id',(first,last)):
                at = epoch(ts)
                if at is not None and lo <= at <= hi:
                    result['events'].append({'ts': ts, 'kind': kind, 'symbol': symbol, 'data': json.loads(raw)})
            for symbol, ts, feed, raw in db.execute('SELECT symbol,ts,feed,payload FROM bars WHERE ts>=? AND ts<? ORDER BY ts',(first,last)):
                at = epoch(ts)
                if at is not None and lo <= at <= hi:
                    bar = json.loads(raw)
                    bar['audit_feed'] = feed
                    result['bars'].setdefault(symbol, []).append(bar)
    except Exception as exc:
        result['errors'].append(type(exc).__name__ + ': ' + str(exc))
    return result


def recover_stock_entry(symbol, position, orders, plan):
    """Recover surviving bot lots; do not claim ownership of unrelated/manual shares."""
    flat = {str(o.get('id') or o.get('client_order_id')): o for o in flatten_orders(orders)}
    filled = [o for o in flat.values() if str(o.get('symbol', '')).upper() == symbol
              and float(o.get('filled_qty') or 0) > 0 and epoch(o.get('filled_at')) is not None]
    lots = []
    for order in sorted(filled, key=lambda o: epoch(o['filled_at'])):
        qty = float(order['filled_qty'])
        if order.get('side') == 'buy':
            lots.append([qty, order])
        elif order.get('side') == 'sell':
            while qty > 1e-8 and lots:
                take = min(qty, lots[0][0]); qty -= take; lots[0][0] -= take
                if lots[0][0] <= 1e-8:
                    lots.pop(0)
    actual = float(position.get('qty') or 0)
    if lots and abs(sum(q for q, _ in lots)-actual) < 1e-6:
        if all(str(o.get('client_order_id') or '').startswith('tbe-') for _, o in lots):
            order = lots[0][1]
            return epoch(order['filled_at']), order
        return None, None
    # A saved confirmed fill survives a truncated order-history window.
    if plan.get('entry_filled_at') and abs(float(plan.get('confirmed_qty') or 0)-actual) < 1e-6:
        return epoch(plan['entry_filled_at']), None
    return None, None


def manual_stop_coverage(symbol, qty, open_orders):
    """Report only the fresh, complete open-order snapshot, never historical guesses.

    A registered stop does not guarantee execution, price or bot ownership.
    Nonterminal transitional orders can block competing sales without proving
    coverage. This function must remain read-only.
    """
    data = {'qty': qty, 'protection_status': 'STOP_ORDER_UNCERTAIN',
            'open_stop_orders': None, 'open_stop_qty': None}
    if not isinstance(open_orders, list) or len(open_orders) >= 500:
        return data
    if not math.isfinite(qty) or qty <= 0:
        return data
    stops = {}
    uncertain = False
    terminal = {'filled', 'canceled', 'expired', 'rejected', 'replaced'}
    registered = {'new', 'accepted', 'partially_filled'}
    for order in flatten_orders(open_orders):
        if str(order.get('symbol') or '').upper() != symbol:
            continue
        if str(order.get('side') or '').lower() != 'sell':
            continue
        kind = str(order.get('type') or order.get('order_type') or '').lower()
        if kind not in {'stop', 'stop_limit', 'trailing_stop'}:
            continue
        status = str(order.get('status') or '').lower()
        oid = str(order.get('id') or order.get('client_order_id') or '')
        if not oid:
            if status not in terminal:
                uncertain = True
            continue
        signature = (kind, status, str(order.get('qty')), str(order.get('filled_qty') or '0'))
        if oid in stops and stops[oid][0] != signature:
            uncertain = True
        stops[oid] = (signature, order)
    count = 0
    remaining = 0.0
    for (kind, status, _, _filled), order in stops.values():
        if status in terminal:
            continue
        count += 1
        if status not in registered:
            uncertain = True
            continue
        try:
            total = float(order.get('qty'))
            filled = float(order.get('filled_qty') or 0)
            if not all(math.isfinite(v) for v in (total, filled)) or not 0 <= filled < total:
                raise ValueError('invalid remaining stop quantity')
            remaining += total - filled
        except (ValueError, TypeError, OverflowError):
            uncertain = True
    # Conflicting/oversized reservations are not established protection.
    if not math.isfinite(remaining) or remaining > qty + 1e-7:
        uncertain = True
    data['open_stop_orders'] = count
    if uncertain:
        return data
    data['open_stop_qty'] = round(remaining, 8)
    data['protection_status'] = ('NO_STOP_ORDER' if not count else
                                 'STOP_ORDER_PARTIAL' if remaining + 1e-7 < qty else
                                 'STOP_ORDER_PRESENT')
    return data


def supervise_stocks(api, positions, orders, plans, guard, control, clock, audit, now=None, *, open_orders=None, skip=frozenset()):
    """Run before quotes/signals. A pause stops entries, while protection continues."""
    now = time.time() if now is None else now
    result = {'actions': {}, 'unknown_positions': [], 'missing_protection': [], 'unmanaged_positions': {}, 'broker_data_fresh': True}
    # Broker positions and open orders are already fetched by the trading loop.
    # Use those read-only snapshots to report manual/unknown holdings. Never
    # adopt an unknown position or submit a broker request on its behalf.
    regular = bool(clock.get('is_open'))
    close = epoch(clock.get('next_close'))
    flatten = regular and close is not None and 0 <= close-now <= 60*float(control.get('stock_flatten_before_close_min', 5))
    enabled = bool(control.get('armed')) and not control.get('kill') and not control.get('test_mode')
    for pos in positions:
        symbol = str(pos.get('symbol') or '').upper()
        qty = float(pos.get('qty') or 0)
        if qty <= 0 or '/' in symbol or str(pos.get('asset_class', '')).lower() == 'crypto':
            continue
        if symbol in skip:  # owned by the stock/ETF trend engine
            continue
        key = 'STOCK:' + symbol
        plan = plans.get(key) or {}
        started, entry = recover_stock_entry(symbol, pos, orders, plan)
        if started is None:
            result['unknown_positions'].append(symbol)
            result['unmanaged_positions'][symbol] = manual_stop_coverage(symbol, qty, open_orders)
            continue
        if entry:
            plan = dict(plan)
            if plan.get('entry_client_order_id') != entry.get('client_order_id'):
                plan = {}
            plan.update({'entry_filled_at': entry['filled_at'], 'confirmed_qty': qty,
                         'entry_client_order_id': entry.get('client_order_id'), 'order_id': entry.get('id')})
            avg = float(pos.get('avg_entry_price') or 0)
            for leg in entry.get('legs') or []:
                if avg > 0 and leg.get('stop_price'):
                    plan['stop_loss_pct'] = max(0, 1-float(leg['stop_price'])/avg)
                if avg > 0 and leg.get('limit_price'):
                    plan['take_profit_pct'] = max(0, float(leg['limit_price'])/avg-1)
            plans[key] = plan
        sells = open_sell_orders(orders, symbol)
        protected = any(str(o.get('type') or o.get('order_type')).lower() in {'stop', 'stop_limit', 'trailing_stop'} for o in sells)
        if not protected:
            result['missing_protection'].append(symbol)
        age = max(0, now-started)
        reason = ''
        if flatten:
            reason = 'CLOSE_FLATTEN'
        elif float(control.get('max_hold_sec', 1800)) > 0 and age >= float(control.get('max_hold_sec', 1800)):
            reason = 'MAX_HOLD'
        elif not protected and regular and control.get('broker_bracket_enabled', True):
            # An unprotected owned position is closed, rather than depending on indicators.
            reason = 'MISSING_PROTECTION'
        existing = guard.get_exit('STOCK', symbol)
        if enabled and regular and (reason or existing):
            action = guard.advance_exit(api, orders, market='STOCK', symbol=symbol, position_qty=qty,
                                        reason=reason or existing.get('latest_reason') or existing.get('reason'),
                                        regular_market_open=True, extended_session_open=False)
            result['actions'][symbol] = {'action': action, 'reason': reason, 'held_sec': round(age, 1)}
            state = guard.get_exit('STOCK', symbol) or {}
            if isinstance(state, dict):
                result['actions'][symbol].update({'order_id': state.get('order_id'),
                                                  'client_order_id': state.get('client_order_id')})
            if action != 'EXIT_PENDING':
                # Preserve the immutable first intent independently of the
                # current supervision reason. A pending voluntary exit can
                # legitimately have no remaining stop after cancellation.
                # These fields are audit evidence only; no execution change.
                evidence = state if isinstance(state, dict) else {}
                adopted = bool(evidence.get('adopted_existing')) if evidence else None
                first_local = evidence.get('reason')
                # Adoption cannot recover the original cause of an already
                # existing broker order. A later retry retains that uncertainty.
                origin = ('ADOPTED_UNKNOWN' if adopted else
                          'LOCAL_INTENT' if first_local else 'UNKNOWN')
                audit.event('RISK_EXIT', symbol, {
                    **result['actions'][symbol],
                    'entry_filled_at': plan.get('entry_filled_at'),
                    'initial_exit_intent_reason': first_local if origin == 'LOCAL_INTENT' else None,
                    'first_local_exit_intent_reason': first_local,
                    'exit_intent_origin': origin,
                    'latest_exit_intent_reason': evidence.get('latest_reason'),
                    'exit_intent_preexisting': existing is not None,
                    'exit_intent_adopted': adopted,
                })
    return result


class EntryConfirmation:
    """Continuous qualified stock observation, with a bounded reference lifetime.

    Waiting for progress does not restart elapsed eligibility. Invalid data,
    context, strategy changes and interrupted qualification reset the state.
    Repeated polling of the same market quote is not a new observation.
    """

    def __init__(self):
        self.candidates = {}
        self.details = {}

    def reset(self, symbol, reason="RESET"):
        self.candidates.pop(symbol, None)
        self.details[symbol] = {"ready": False, "reason": reason}

    def clear(self):
        self.candidates.clear()
        self.details.clear()

    def retain(self, symbols):
        keep = set(symbols)
        for mapping in (self.candidates, self.details):
            for sym in list(mapping):
                if sym not in keep:
                    mapping.pop(sym, None)

    def ready(self, symbol, strategy, eligible, now, confirm_sec=20, *,
              price=None, min_progress_bps=1.0, micro=0.0, relative=0.0,
              sector_ok=True, quote_time=None, quote_age_limit=20.0):
        import math
        from trade_health import stamp

        if not eligible:
            self.reset(symbol, "NOT_QUALIFIED")
            return False
        try:
            now, px, confirm = float(now), float(price), float(confirm_sec)
            required = 0.0 if str(strategy).lower() == "meanrev" else max(0.0, float(min_progress_bps))
            micro_v, relative_v = float(micro), float(relative)
            age_limit = float(quote_age_limit)
            if not all(math.isfinite(x) for x in (now, px, confirm, required, micro_v, relative_v, age_limit)):
                raise ValueError("nonfinite confirmation input")
            if px <= 0 or confirm < 0 or age_limit <= 0:
                raise ValueError("invalid confirmation input")
        except (TypeError, ValueError, OverflowError):
            self.reset(symbol, "INVALID_INPUT")
            return False
        qt = stamp(quote_time)
        if qt is None or not -2 <= now-qt <= age_limit:
            self.reset(symbol, "QUOTE_NOT_FRESH")
            return False
        if not sector_ok or micro_v < -4.0 or relative_v < -5.0:
            self.reset(symbol, "ADVERSE_CONTEXT")
            return False

        prior = self.candidates.get(symbol)
        max_lifetime = max(180.0, confirm * 3.0)
        reset_reason = None
        if prior is None:
            reset_reason = "NEW_CANDIDATE"
        elif prior["strategy"] != strategy or prior["confirm_sec"] != confirm or prior["required_bps"] != required:
            reset_reason = "STRATEGY_OR_SETTINGS_CHANGED"
        elif not 0 <= now-prior["last_seen"] <= min(age_limit, max_lifetime):
            reset_reason = "OBSERVATION_GAP"
        elif qt < prior["last_quote"]:
            reset_reason = "QUOTE_TIME_REVERSED"
        elif now-prior["first_seen"] >= max_lifetime:
            reset_reason = "REFERENCE_EXPIRED"
        if reset_reason:
            prior = {"strategy": strategy, "first_seen": now, "last_seen": now,
                     "first_price": px, "first_quote": qt, "last_quote": qt,
                     "confirm_sec": confirm, "required_bps": required, "distinct_quotes": 1,
                     "last_reset": reset_reason}
            self.candidates[symbol] = prior
        else:
            prior["last_seen"] = now
            if qt > prior["last_quote"]:
                prior["distinct_quotes"] += 1
                prior["last_quote"] = qt

        age = now-prior["first_seen"]
        progress = (px/prior["first_price"]-1.0)*10000.0
        if age < confirm:
            reason = "WAIT_DURATION"
        elif confirm > 0 and (prior["distinct_quotes"] < 2 or qt <= prior["first_quote"]):
            reason = "WAIT_NEW_QUOTE"
        elif progress + 1e-9 < required:
            # Do not discard already accumulated eligible duration just because
            # the required move occurs between arbitrary timer boundaries.
            reason = "WAIT_PRICE_PROGRESS"
        else:
            reason = "CONFIRMED"
        ready = reason == "CONFIRMED"
        self.details[symbol] = {
            "ready": ready, "reason": reason, "strategy": strategy,
            "age_sec": round(age, 3), "required_sec": confirm,
            "remaining_sec": round(max(0.0, confirm-age), 3),
            "progress_bps": round(progress, 4), "required_bps": required,
            "distinct_quotes": prior["distinct_quotes"],
            "last_reset": prior["last_reset"], "quote_age_sec": round(now-qt, 3),
        }
        return ready
