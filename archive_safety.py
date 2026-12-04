"""Fail closed if an evidence database contains credential-shaped payloads.

Files remain evidence-only. Scan a consistent snapshot in bounded chunks before
upload; refusing an unsafe archive preserves the original and avoids publishing
secrets. Never print matched content. Conservative false positives are allowed.
"""
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

PATTERN = re.compile(rb'(?i)(?:["\x27]?(?:api[_-]?key|api[_-]?secret|access_token|refresh_token|client_secret|authorization)["\x27]?\s*[:=]\s*["\x27]?(?!null\b|none\b|false\b|true\b)[A-Za-z0-9_./+\-]{12,}|\bBearer\s+[A-Za-z0-9_./+\-]{12,}|\bsk-(?:proj-)?[A-Za-z0-9_-]{16,})')


# Every alternative in PATTERN starts with one of these ASCII prefixes.
# The optional opening quote is not required by PATTERN. The byte search
# only prefilters candidates; the same compiled regex remains the authority.
_PREFIXES = (b'apikey', b'api_key', b'api-key', b'apisecret', b'api_secret',
             b'api-secret', b'access_token', b'refresh_token', b'client_secret',
             b'authorization', b'bearer', b'sk-')


class CredentialPatternBlocked(ValueError):
    def __init__(self, category, offset):
        super().__init__('ARCHIVE_CREDENTIAL_PATTERN_BLOCKED')
        self.category = category
        self.offset = offset


def candidate_match(data):
    lower = data.lower()
    for prefix in _PREFIXES:
        start = lower.find(prefix)
        while start >= 0:
            if PATTERN.match(data, start) is not None:
                return prefix.decode('ascii'), start
            start = lower.find(prefix, start + 1)
    return None


def credential_location(path, error):
    """Return only a fixed pattern class and allowlisted SQLite table name.
    
    Diagnostic only, never used to waive a block. No row values, IDs,
    filenames outside the allowlist, or exception text are disclosed.
    """
    safe_names = {'decisions', 'world_analysis', 'shadow_signals', 'events',
                  'bars', 'orders', 'activities', 'trade_events', 'news',
                  'overnight_shadow', 'assets', 'observations', 'meta'}
    category = getattr(error, 'category', '')
    if category not in {p.decode('ascii') for p in _PREFIXES}:
        category = 'unknown'
    result = {'pattern_class': category, 'sqlite_object': 'unknown'}
    try:
        offset = getattr(error, 'offset', -1)
        if not isinstance(offset, int) or offset < 0:
            return result
        deadline = time.monotonic() + 2
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('PRAGMA cache_size=-2048')
            db.execute('PRAGMA mmap_size=0')
            page_size = int(db.execute('PRAGMA page_size').fetchone()[0])
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            row = db.execute('SELECT name FROM dbstat WHERE pageno=? LIMIT 1',
                             (offset // page_size + 1,)).fetchone()
            if row and row[0] in safe_names:
                result['sqlite_object'] = row[0]
    except (sqlite3.Error, OSError, ValueError, TypeError):
        pass
    return result


def verify_no_credentials(path, *, on_progress=None):
    """Check complete raw snapshot, including deleted-page remnants.

    Never log or return a matching string. Discard only clean file-cache pages
    that have already been scanned, not live database pages or user data.
    """
    tail = b''
    scanned = 0
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            data = tail + chunk
            hit = candidate_match(data)
            if hit is not None:
                category, offset = hit
                raise CredentialPatternBlocked(category, scanned - len(tail) + offset)
            scanned += len(chunk)
            if on_progress:
                on_progress(scanned)
            tail = data[-1024:]
            try:
                if hasattr(os, 'posix_fadvise') and hasattr(os, 'POSIX_FADV_DONTNEED'):
                    os.posix_fadvise(stream.fileno(), scanned-len(chunk), len(chunk),
                                       os.POSIX_FADV_DONTNEED)
            except (OSError, ValueError):
                pass
    return True
