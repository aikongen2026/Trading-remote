"""Read-only watchdog: fetch the public /api/kontroll and fail (exit 1) when trading looks stopped.
Used by .github/workflows/watch-kontroll.yml so GitHub e-mails the owner on failure.
No secrets, no orders, one small GET per try."""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from datetime import datetime, timezone

URL = 'https://trading-remote.onrender.com/api/kontroll'
STALE_SEC = 20 * 60


def _ts(text):
    try:
        return datetime.fromisoformat(str(text).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError):
        return None


def problems(data, now=None):
    """Return a list of Norwegian problem texts; empty list means all is well."""
    now = time.time() if now is None else now
    out = []
    if data.get('alpaca_ok') is not True:
        out.append('Mistet kontakt med Alpaca (alpaca_ok er ikke true).')
    guard = data.get('drawdown_guard') or {}
    if guard.get('halted') or guard.get('buys_blocked'):
        out.append(f"5 %-stoppen er utløst: nye kjøp er stoppet. {guard.get('message') or ''}".strip())
    last = _ts(guard.get('last_check_iso'))
    if last is None:
        out.append('Motoren har ikke meldt fra (ingen siste sjekk).')
    elif now - last > STALE_SEC:
        out.append(f'Motoren virker stoppet: siste sjekk for {int((now - last) // 60)} min siden.')
    made = _ts(data.get('generated_at'))
    if made is not None and abs(now - made) > STALE_SEC:
        out.append('Kontrollsvaret er foreldet.')
    for item in data.get('dashboard_avvik') or []:
        out.append(str(item))
    return out


def fetch(url=URL, timeout=60):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def main(tries=4, wait=120):
    """Retry so a deploy/restart or cold start does not raise a false alarm."""
    last = []
    for attempt in range(tries):
        try:
            last = problems(fetch())
        except Exception as exc:  # unreachable, timeout, bad JSON
            last = [f'Tjenesten svarer ikke: {type(exc).__name__}.']
        if not last:
            print('OK: handelen går som den skal.')
            return 0
        print(f'Forsøk {attempt + 1}/{tries}: ' + ' | '.join(last))
        if attempt < tries - 1:
            time.sleep(wait)
    print('VARSEL: ' + ' | '.join(last))
    return 1


if __name__ == '__main__':
    sys.exit(main())
