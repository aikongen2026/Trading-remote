"""Bounded local research/telemetry and compact dashboard responses.

Never deletes broker history, credentials, execution state or trade plans.
Physical disk capacity and egress are independent budgets.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import shutil
import time
from pathlib import Path

MIB = 1024 * 1024
_CACHE = {}
EXPANDED_MIN_TOTAL = 9 * 1024 * MIB
EXPANDED_MAX_CAP = 8192 * MIB


def mounted_render_disk(root):
    """Never infer a paid persistent volume from ephemeral filesystem size."""
    if os.getenv('RENDER','').strip().lower() not in {'true','1','yes','on'}:
        return False
    mount = Path('/var/data')
    try:
        resolved = Path(root).resolve()
        if not resolved.is_relative_to(mount.resolve()) or resolved.stat().st_dev != mount.stat().st_dev:
            return False
        if os.path.ismount(mount):
            return True
        # Linux bind mounts can share a device ID with the parent.
        with open('/proc/self/mountinfo',encoding='utf-8') as source:
            return any(len(row.split())>5 and row.split()[4]=='/var/data' for row in source)
    except (OSError,ValueError):
        return False


def configured_cap(name,default,maximum):
    try:
        value=float(os.getenv(name,str(default)))
        if not math.isfinite(value):
            raise ValueError('invalid_budget')
        return min(maximum,max(64*MIB,int(value*MIB)))
    except (ValueError,TypeError,OverflowError):
        return min(maximum,default*MIB)


def disk_budget(state_dir, *, refresh=False):
    root = Path(state_dir)
    key = str(root.resolve())
    cached = _CACHE.get(key)
    if not refresh and cached and time.monotonic() - cached[0] < 15:
        return dict(cached[1])
    # Only a measured existing persistent mount authorizes the larger local
    # write budget. This performs no cloud API calls or billing changes.
    usage = shutil.disk_usage(root)
    expanded = usage.total >= EXPANDED_MIN_TOTAL and mounted_render_disk(root)
    cap = (configured_cap('TRADINGBOT_EXPANDED_STATE_BUDGET_MB',8192,EXPANDED_MAX_CAP)
           if expanded else configured_cap('TRADINGBOT_STATE_BUDGET_MB',850,1024*MIB))
    used = 0
    for p in root.rglob('*'):
        try:
            if p.is_file() and not p.is_symlink():
                used += p.stat().st_size
        except FileNotFoundError:
            continue  # atomic status/snapshot replacement raced the inventory
    free = usage.free
    reserve = (512 if expanded else 96) * MIB
    remaining = max(0, min(cap - used, free - reserve))
    out = {'cap_mb': round(cap / MIB, 1), 'used_mb': round(used / MIB, 1),
           'remaining_mb': round(remaining / MIB, 1), 'reserve_mb': reserve // MIB,
           'capacity_profile':'EXPANDED_VERIFIED' if expanded else 'LEGACY',
           'physical_total_mb': round(usage.total / MIB, 1),
           'physical_free_mb': round(free / MIB, 1),
           'physical_headroom_mb': round(max(0, free - reserve) / MIB, 1),
           'internal_headroom_mb': round(max(0, cap - used) / MIB, 1),
           'small_research_allowed': remaining >= 24 * MIB,
           'telemetry_allowed': remaining > 96 * MIB,
           'telemetry_resume_threshold_mb': 96,
           'new_entries_blocked': remaining < 16 * MIB,
           'scope': 'state_directory_including_sqlite_wal_and_snapshots',
           'measured_at_utc': __import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat(),
           'state_used_bytes':used,'physical_free_bytes':free,'physical_total_bytes':usage.total,
           'internal_cap_bytes':cap,'reserve_bytes':reserve,
           'remaining_bytes':remaining,
           'bytes_to_resume_telemetry':max(0,96*MIB+1-remaining),
           'bytes_to_entry_guard':max(0,remaining-16*MIB)}
    _CACHE[key] = (time.monotonic(), out)
    return dict(out)


def telemetry_allowed(state_dir):
    try:
        return disk_budget(state_dir)['telemetry_allowed']
    except (OSError, ValueError):
        return False


def small_research_allowed(budget):
    """Bounded replace-only research caches; never permit journal growth.
    
    24 MiB admission preserves the existing 16 MiB entry guard plus
    8 MiB for short-lived cache files and concurrent essential writes.
    Legacy 96 MiB reserve and 850 MiB default are unchanged. A verified
    expanded mount instead reserves 512 MiB and caps the state at 8 GiB.
    """
    return budget.get('telemetry_allowed') is True or budget.get('small_research_allowed') is True


def stream_origin_matches(row, *, feed=None, market=None):
    """Unknown origin is not eligible when a caller specifies a source."""
    return ((feed is None or str(row.get('feed') or '').lower() == str(feed).lower())
            and (market is None or str(row.get('market') or '').upper() == str(market).upper()))


def stream_quotes_first(symbols, intelligence, stale_sec, rest_fetch, *,
                        expected_feed=None, expected_market=None):
    """REST is only used for symbols lacking a fresh, valid stream quote."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).timestamp()
    live, missing = {}, []
    lock = getattr(intelligence, 'lock', None)
    if lock is not None:
        with lock:
            live = {s: dict(intelligence.live_quotes.get(s.upper().replace('/', '').replace('-', '')) or {}) for s in symbols}
    out = {}
    for symbol in symbols:
        q = live.get(symbol) or {}
        try:
            if not stream_origin_matches(q, feed=expected_feed, market=expected_market):
                raise ValueError('wrong_stream_origin')
            stamp = datetime.fromisoformat(str(q['ts']).replace('Z', '+00:00')).timestamp()
            bid, ask = float(q['bid']), float(q['ask'])
            if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid and -2 <= now - stamp <= stale_sec):
                raise ValueError('stale_or_invalid')
            out[symbol.upper()] = {'bp': bid, 'ap': ask, 't': q['ts']}
        except (ValueError, KeyError, TypeError, OverflowError):
            missing.append(symbol)
    if missing:
        try:
            out.update(rest_fetch(missing) or {})
        except Exception:
            if not out:
                raise
    return out


def merge_stream_bars(cache, symbols, intelligence, limit=160, *, feed=None, expected_market=None):
    """Drain bounded minute-bar history already received over the existing stream.

    No REST call and no invented timestamps. Forming bars are excluded.
    """
    from datetime import datetime, timezone
    from trade_health import canonical_bar, same_bar_price, stamp
    now = datetime.now(timezone.utc).timestamp()
    lock = getattr(intelligence, 'lock', None)
    if lock is None:
        return
    with lock:
        history = getattr(intelligence, 'stream_bar_history', {})
        rows = {s: list(history.get(s.upper().replace('/', '').replace('-', '')) or []) for s in symbols}
    for symbol, bars in rows.items():
        if not cache.get_closes(symbol):
            continue  # a stream fragment must not suppress the cold backfill
        valid = []
        for b in bars:
            try:
                if not stream_origin_matches(b, feed=feed, market=expected_market):
                    continue
                bar = canonical_bar(b)
                if bar is not None and stamp(bar['t']) + 60 <= now:
                    valid.append(bar)
            except (ValueError, KeyError, TypeError):
                pass
        if valid:
            # merge() timestamps the refresh. Only merge when we actually got
            # a newer/revised bar so a dead stream cannot suppress REST recovery.
            old = cache.get_bars(symbol)
            indexed = {stamp(b.get('t')): b for b in old}
            newest = max(indexed) if indexed else 0
            # Old cached stream fragments cannot repeatedly reset the REST timer.
            # The most recent bar may still receive a legitimate update.
            changed = [b for b in valid if stamp(b['t']) >= newest and not same_bar_price(indexed.get(stamp(b['t'])), b)]
            if changed:
                cache.merge(symbol, changed, limit, timeframe='1Min', feed=feed)
                latest_end = max(stamp(b['t']) + 60 for b in changed)
                if now - latest_end > 120:
                    cache.last_refresh_ts[symbol.upper()] = 0


def register_compact_responses(app):
    from flask import request

    @app.after_request
    def compress_dashboard(response):
        # Never compress credential pairing, login, OAuth or reflected errors.
        if request.method != 'GET' or request.path not in {
                '/', '/api/status', '/api/research', '/api/market-chart', '/api/market-discovery'} or response.status_code != 200:
            return response
        if response.is_streamed or response.direct_passthrough:
            return response
        raw = response.get_data()
        if request.path == '/api/status':
            tag = hashlib.sha256(raw).hexdigest()
            response.set_etag(tag)
            response.headers['Cache-Control'] = 'private, no-cache'
            if request.if_none_match.contains(tag):
                response.status_code = 304
                response.set_data(b'')
                return response
        response.vary.add('Accept-Encoding')
        if len(raw) >= 1024 and request.accept_encodings['gzip'] > 0 and not response.headers.get('Content-Encoding'):
            packed = gzip.compress(raw, compresslevel=3, mtime=0)
            if len(packed) < len(raw):
                response.set_data(packed)
                response.headers['Content-Encoding'] = 'gzip'
        return response


def compact_status(status):
    """Keep every displayed field; omit verbose news payloads on routine polling."""
    out = dict(status)
    intel = dict(out.get('intelligence') or {})
    intel.pop('latest_news', None)
    if 'world' in intel:
        world = dict(intel['world'])
        world.pop('source_register', None)
        # Routine dashboard polling carries the newest source diagnostics once.
        # The complete frozen world snapshot remains in the decision journal.
        if 'source_diagnostics' in intel:
            world.pop('source_diagnostics', None)
        world['events'] = list(world.get('events', []))[:12]
        intel['world'] = world
    out['intelligence'] = intel
    edge = dict(out.get('alpaca_edge_v49') or {})
    edge.pop('session_authority', None)
    out['alpaca_edge_v49'] = edge
    return out
