"""Fail closed if an evidence database contains credential-shaped payloads.

Files remain evidence-only. Scan a consistent snapshot in bounded chunks before
upload; refusing an unsafe archive preserves the original and avoids publishing
secrets. Never print matched content. Conservative false positives are allowed.
"""
import re

PATTERN = re.compile(rb'(?i)(?:["\x27]?(?:api[_-]?key|api[_-]?secret|access_token|refresh_token|client_secret|authorization)["\x27]?\s*[:=]\s*["\x27]?(?!null\b|none\b|false\b|true\b)[A-Za-z0-9_./+\-]{12,}|\bBearer\s+[A-Za-z0-9_./+\-]{12,}|\bsk-(?:proj-)?[A-Za-z0-9_-]{16,})')


def verify_no_credentials(path):
    tail = b''
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            data = tail + chunk
            if PATTERN.search(data):
                raise ValueError('ARCHIVE_CREDENTIAL_PATTERN_BLOCKED')
            tail = data[-1024:]
    return True
