"""Move old learning snapshots from Render to the owner's OneDrive.

Owner decision 14 Dec 2026: history and learning data live in OneDrive, so
the Render disk is free for running the bot. No new Microsoft approval: the
existing GitHub OIDC relay and the OneDrive upload link are reused.

1. During quiet hours, periodic SNAPSHOT rows in learning_v3.sqlite older
   than KEEP_DAYS are exported up to DAYS_PER_CHUNK UTC days at a time into a small SQLite
   file, which is integrity-checked, counted and gzip-compressed.
2. The overnight GitHub workflow downloads the chunk encrypted to the
   owner's recovery key (like the evidence archive), uploads it to the
   OneDrive link and posts a receipt with the ciphertext SHA-256 and size.
3. Rows are removed from Render only when REMOVAL_MODE allows it:
   - 'PC_VERIFIED': after the file that arrived in the owner's synced
     OneDrive folder has been hashed and matched the receipt, confirmed by
     a manual run of the same workflow (owner decision 14 Dec 2026).
   - 'UPLOAD_RECEIPT': after OneDrive confirmed the exact name and size.
   - 'COPY_ONLY': never; the day is only copied.
   Removal deletes exactly the exported rows, only if still unchanged.

Entries, exits and all other event types stay on Render. Nothing is sent
during the US equity session. No trading, order or risk logic is touched.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

DB_NAME = 'learning_v3.sqlite'
STATE_FILE = 'learning_offload.json'
WORK_NAME = '.tradingbot-offload'
KEEP_DAYS = 14
EVENT = 'SNAPSHOT'
PREPARE_EVERY_SEC = 3600
DELETE_BATCH = 2000
RECEIPT_LIMIT = 400
ENVELOPE_OVERHEAD = 454  # RSA-3072 header plus GCM tag, as the evidence archive
MAX_CHUNK_BYTES = 400 * 1024 * 1024
DAYS_PER_CHUNK = 4  # one PC check a night must outpace one new day a day
REMOVAL_MODES = ('PC_VERIFIED', 'UPLOAD_RECEIPT', 'COPY_ONLY')
REMOVAL_MODE = 'PC_VERIFIED'  # owner decision 14 Dec 2026
CONFIRMED = ('UPLOAD_UI_CONFIRMED', 'UPLOAD_RESPONSE_CONFIRMED')
UPLOAD_STATES = CONFIRMED + ('UPLOAD_UI_UNCERTAIN',)
NAME = re.compile(r'Tradingbot_Laering_(\d{4}-\d{2}-\d{2})_([a-f0-9]{12})\.trbk')


def _now_iso():
    return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def read_state(root):
    try:
        data = json.loads((Path(root) / STATE_FILE).read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(root, state):
    path = Path(root) / STATE_FILE
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(state, sort_keys=True, separators=(',', ':')), encoding='utf-8')
    os.replace(tmp, path)


def work_dir(root):
    path = Path(root).resolve().parent / WORK_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def _next_day(day):
    return (datetime.strptime(day, '%Y-%m-%d') + timedelta(days=1)).strftime('%Y-%m-%d')


def oldest_day(db_path, now, after=None):
    """Oldest UTC day with SNAPSHOT rows older than the keep window."""
    cutoff = _cutoff(now)
    lo = _next_day(after) if after else ''
    uri = 'file:' + Path(db_path).resolve().as_posix() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        row = db.execute('SELECT min(ts) FROM decisions WHERE event_type=? AND ts>=? AND ts<?',
                         (EVENT, lo, cutoff)).fetchone()
    first = row[0] if row else None
    return first[:10] if isinstance(first, str) and len(first) >= 10 else None


def _cutoff(now):
    return (datetime.fromtimestamp(now, UTC) - timedelta(days=KEEP_DAYS)).strftime('%Y-%m-%d')


def _until(day, now, days=DAYS_PER_CHUNK):
    """Exclusive end of a chunk that starts at day, never inside the keep window."""
    end = day
    for _ in range(max(1, days)):
        end = _next_day(end)
    return min(end, _cutoff(now))


def export_day(db_path, day, out_dir, until=None):
    """Copy SNAPSHOT rows from day up to until (exclusive) into a checked gzip SQLite file."""
    lo, hi = day, until or _next_day(day)
    target = Path(out_dir) / f'decisions_{day}.sqlite'
    target.unlink(missing_ok=True)
    uri = 'file:' + Path(db_path).resolve().as_posix() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as src, \
            closing(sqlite3.connect(str(target))) as dst:
        schema = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()[0]
        dst.execute(schema)
        cols = [r[1] for r in src.execute('PRAGMA table_info(decisions)')]
        names, marks = ','.join(cols), ','.join('?' for _ in cols)
        count, min_id, max_id = 0, None, None
        cur = src.execute(f'SELECT {names} FROM decisions WHERE event_type=? AND ts>=? AND ts<? ORDER BY id',
                          (EVENT, lo, hi))
        while True:
            rows = cur.fetchmany(1000)
            if not rows:
                break
            dst.executemany(f'INSERT INTO decisions({names}) VALUES({marks})', rows)
            count += len(rows)
            min_id = rows[0][0] if min_id is None else min_id
            max_id = rows[-1][0]
        dst.commit()
        if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('EXPORT_INTEGRITY')
        if dst.execute('SELECT count(*) FROM decisions').fetchone()[0] != count:
            raise ValueError('EXPORT_COUNT')
    packed = target.with_name(target.name + '.gz')
    with target.open('rb') as raw, gzip.open(packed, 'wb', compresslevel=6) as out:
        shutil.copyfileobj(raw, out, 1024 * 1024)
    target.unlink()
    digest = hashlib.sha256()
    with packed.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    last = (datetime.strptime(hi, '%Y-%m-%d') - timedelta(days=1)).strftime('%Y-%m-%d')
    return {'day': day, 'until': hi, 'last_day': last, 'rows': count, 'min_id': min_id, 'max_id': max_id,
            'plain_bytes': packed.stat().st_size, 'plain_sha256': digest.hexdigest(),
            'file': str(packed)}


def delete_exported(db_path, meta, *, sleep=time.sleep):
    """Remove exactly the exported rows, only if they are unchanged."""
    where = 'event_type=? AND ts>=? AND ts<? AND id BETWEEN ? AND ?'
    args = (EVENT, meta['day'], meta.get('until') or _next_day(meta['day']), meta['min_id'], meta['max_id'])
    with closing(sqlite3.connect(str(db_path), timeout=30)) as db:
        if db.execute(f'SELECT count(*) FROM decisions WHERE {where}', args).fetchone()[0] != meta['rows']:
            raise ValueError('ROWS_CHANGED_SINCE_EXPORT')
        removed = 0
        while True:
            with db:
                ids = [r[0] for r in db.execute(f'SELECT id FROM decisions WHERE {where} LIMIT ?',
                                                (*args, DELETE_BATCH))]
                if not ids:
                    break
                db.execute(f'DELETE FROM decisions WHERE id IN ({",".join("?" for _ in ids)})', ids)
            removed += len(ids)
            sleep(0.05)  # let the trading loop's journal writes through
    return removed


def prepare(root, now=None, *, session_blocked=None, out_dir=None):
    """Export the next eligible day when nothing is pending. Quiet hours only."""
    now = time.time() if now is None else now
    root = Path(root)
    state = read_state(root)
    if state.get('pending'):
        return {'state': 'PENDING', 'day': state['pending'].get('day')}
    if now - float(state.get('last_prepare', 0) or 0) < PREPARE_EVERY_SEC:
        return {'state': 'NOT_DUE'}
    if session_blocked is None:
        from evidence_backup_jobs import _backup_conflicts_with_us_stock_session
        session_blocked = _backup_conflicts_with_us_stock_session
    if session_blocked():
        return {'state': 'DEFERRED_EQUITY_SESSION'}
    db_path = root / DB_NAME
    if not db_path.is_file():
        return {'state': 'NO_DATABASE'}
    from memory_runtime import HEAVY_WORK_LOCK, export_memory_status
    if not HEAVY_WORK_LOCK.acquire(blocking=False):
        return {'state': 'DEFERRED_HEAVY_WORK'}
    try:
        if not export_memory_status(reserve_mb=192)['allowed']:
            return {'state': 'DEFERRED_MEMORY'}
        state['last_prepare'] = now
        write_state(root, state)
        day = oldest_day(db_path, now, state.get('done_through'))
        if not day:
            return {'state': 'NOTHING_TO_MOVE'}
        meta = export_day(db_path, day, out_dir or work_dir(root), _until(day, now))
        if meta['plain_bytes'] > MAX_CHUNK_BYTES:
            Path(meta['file']).unlink(missing_ok=True)
            state['last_error'] = 'CHUNK_TOO_LARGE'
            write_state(root, state)
            return {'state': 'ERROR', 'error': 'CHUNK_TOO_LARGE', 'day': day}
        state['pending'] = dict(meta, status='READY', prepared_at=_now_iso())
        state['last_error'] = ''
        write_state(root, state)
        return {'state': 'PREPARED', 'day': day, 'rows': meta['rows'], 'bytes': meta['plain_bytes']}
    except (OSError, sqlite3.Error, ValueError) as exc:
        state['last_error'] = str(exc)[:60] if isinstance(exc, ValueError) else type(exc).__name__
        write_state(root, state)
        return {'state': 'ERROR', 'error': state['last_error']}
    finally:
        HEAVY_WORK_LOCK.release()


RETRY_UNCERTAIN_SEC = 36 * 3600


def next_chunk(root, now=None):
    """The chunk the relay may upload: prepared, or an uncertain upload not yet found.

    The OneDrive page often reports uncertain although the file arrived, so an
    uncertain upload waits for the PC check before it is sent again.
    """
    now = time.time() if now is None else now
    pending = read_state(root).get('pending') or {}
    if not Path(pending.get('file', '')).is_file():
        return None
    if pending.get('status') == 'READY':
        return pending
    if pending.get('status') == 'UPLOAD_UNCERTAIN':
        try:
            sent = datetime.strptime(pending.get('uploaded_at', ''), '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC).timestamp()
        except ValueError:
            return pending
        if now - sent >= RETRY_UNCERTAIN_SEC:
            return pending
    return None


def _finalize(root, state, *, remove, sleep):
    pending = state['pending']
    removed = 0
    if remove and pending['rows']:
        removed = delete_exported(Path(root) / DB_NAME, pending, sleep=sleep)
    receipt = {k: pending.get(k) for k in ('day', 'last_day', 'rows', 'min_id', 'max_id', 'plain_sha256',
                                           'remote_name', 'cipher_sha256', 'cipher_bytes',
                                           'upload_state', 'verified_by')}
    receipt.update(removed_rows=removed, finished_at=_now_iso())
    state['receipts'] = (state.get('receipts') or [])[-(RECEIPT_LIMIT - 1):] + [receipt]
    state['moved_rows_total'] = int(state.get('moved_rows_total', 0) or 0) + removed
    state['done_through'] = pending.get('last_day') or pending['day']
    Path(pending['file']).unlink(missing_ok=True)
    state['pending'] = None
    write_state(root, state)
    return receipt


def record_upload(root, name, sha256, size, upload_state, *, mode=None, sleep=time.sleep):
    """Receipt from the relay after the OneDrive upload."""
    mode = mode or REMOVAL_MODE
    state = read_state(root)
    pending = state.get('pending') or {}
    m = NAME.fullmatch(name or '')
    if (not m or m.group(1) != pending.get('day') or not isinstance(sha256, str)
            or not re.fullmatch(r'[a-f0-9]{64}', sha256) or m.group(2) != sha256[:12]
            or size != pending.get('plain_bytes', -1) + ENVELOPE_OVERHEAD
            or upload_state not in UPLOAD_STATES or pending.get('status') not in ('READY', 'UPLOAD_UNCERTAIN')):
        return {'state': 'RECEIPT_REJECTED'}
    # Every attempt encrypts the same chunk afresh, so any attempt that did
    # land in OneDrive is a valid copy. Remember them all for the PC check.
    attempts = (pending.get('attempts') or [])[-19:]
    attempts.append({'name': name, 'sha256': sha256, 'state': upload_state})
    pending.update(attempts=attempts, remote_name=name, cipher_sha256=sha256, cipher_bytes=size, upload_state=upload_state,
                   uploaded_at=_now_iso(),
                   status='UPLOADED' if upload_state in CONFIRMED else 'UPLOAD_UNCERTAIN')
    state['pending'] = pending
    write_state(root, state)
    if pending['status'] != 'UPLOADED':
        return {'state': 'UPLOAD_UNCERTAIN'}
    if mode == 'UPLOAD_RECEIPT':
        pending['verified_by'] = 'UPLOAD_RECEIPT'
        return {'state': 'MOVED', **_finalize(root, state, remove=True, sleep=sleep)}
    if mode == 'COPY_ONLY':
        pending['verified_by'] = 'COPY_ONLY'
        return {'state': 'COPIED', **_finalize(root, state, remove=False, sleep=sleep)}
    return {'state': 'AWAITING_PC_CHECK', 'name': name}


def confirm_verified(root, name, sha256, *, mode=None, sleep=time.sleep):
    """Owner-side check matched the OneDrive copy: remove the rows from Render."""
    mode = mode or REMOVAL_MODE
    state = read_state(root)
    pending = state.get('pending') or {}
    if mode != 'PC_VERIFIED':
        return {'state': 'MODE_NOT_PC_VERIFIED'}
    attempts = pending.get('attempts') or [{'name': pending.get('remote_name'), 'sha256': pending.get('cipher_sha256')}]
    if (pending.get('status') not in ('UPLOADED', 'UPLOAD_UNCERTAIN')
            or not any(a.get('name') == name and a.get('sha256') == sha256 for a in attempts)):
        return {'state': 'VERIFY_REJECTED'}
    # The PC hash of the file in OneDrive is the proof; an uncertain upload
    # page does not matter once the exact file is found there.
    pending.update(remote_name=name, cipher_sha256=sha256)
    pending['verified_by'] = 'PC_ONEDRIVE_SHA256'
    return {'state': 'MOVED', **_finalize(root, state, remove=True, sleep=sleep)}


def summary(root):
    state = read_state(root)
    pending = state.get('pending') or {}
    return {'mode': REMOVAL_MODE, 'done_through': state.get('done_through'),
            'moved_rows_total': state.get('moved_rows_total', 0),
            'pending_day': pending.get('day'), 'pending_last_day': pending.get('last_day'), 'pending_status': pending.get('status'),
            'pending_name': pending.get('remote_name'), 'pending_sha256': pending.get('cipher_sha256'),
            'last_error': state.get('last_error', '')}
