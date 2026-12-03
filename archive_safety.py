"""Fail closed if an evidence database contains credential-shaped payloads.

Files remain evidence-only. Scan a consistent snapshot in bounded chunks before
upload; refusing an unsafe archive preserves the original and avoids publishing
secrets. Never print matched content. Conservative false positives are allowed.
"""
import os
import re

PATTERN = re.compile(rb'(?i)(?:["\x27]?(?:api[_-]?key|api[_-]?secret|access_token|refresh_token|client_secret|authorization)["\x27]?\s*[:=]\s*["\x27]?(?!null\b|none\b|false\b|true\b)[A-Za-z0-9_./+\-]{12,}|\bBearer\s+[A-Za-z0-9_./+\-]{12,}|\bsk-(?:proj-)?[A-Za-z0-9_-]{16,})')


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
            if PATTERN.search(data):
                raise ValueError('ARCHIVE_CREDENTIAL_PATTERN_BLOCKED')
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
