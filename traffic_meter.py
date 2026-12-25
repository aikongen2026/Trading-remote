"""Read-only network meter: hourly log line TRAFFIC_METER with where the bytes go.

Counts (a) container-level rx/tx from /proc/net/dev (all traffic, truth for what leaves the
box) and (b) Alpaca REST request/response bytes per host and first path parts. Never touches
orders or trading decisions; a failure here is swallowed by the caller.
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, Tuple
from urllib.parse import urlparse

_LOCK = threading.Lock()
_HTTP: Dict[str, list] = {}
_LAST_NET: Tuple[float, int, int] | None = None
_LAST_HTTP: Dict[str, list] = {}


def _key(url: str) -> str:
    p = urlparse(url)
    parts = [s for s in p.path.split("/") if s][:3]
    return (p.netloc + "/" + "/".join(parts))[:80]


def hook(response: Any, *args: Any, **kwargs: Any) -> Any:
    """requests response hook: count approximate bytes sent and received."""
    try:
        req = response.request
        body = req.body
        sent = len(req.url or "") + sum(len(k) + len(v) + 4 for k, v in (req.headers or {}).items())
        sent += len(body) if isinstance(body, (bytes, str)) else 0
        got = len(response.content or b"") + sum(len(k) + len(v) + 4 for k, v in response.headers.items())
        with _LOCK:
            row = _HTTP.setdefault(_key(req.url or ""), [0, 0, 0])
            row[0] += 1
            row[1] += sent
            row[2] += got
    except Exception:
        pass
    return response


def attach(session: Any) -> None:
    try:
        session.hooks.setdefault("response", []).append(hook)
    except Exception:
        pass


def _net_bytes(path: str = "/proc/net/dev") -> Tuple[int, int]:
    rx = tx = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh.read().splitlines()[2:]:
                name, _, rest = line.partition(":")
                if name.strip() in ("lo",) or not rest:
                    continue
                f = rest.split()
                rx += int(f[0])
                tx += int(f[8])
    except (OSError, ValueError, IndexError):
        pass
    return rx, tx


def line(now: float | None = None, net_path: str = "/proc/net/dev") -> str:
    global _LAST_NET, _LAST_HTTP
    now = time.time() if now is None else now
    rx, tx = _net_bytes(net_path)
    with _LOCK:
        cur = {k: list(v) for k, v in _HTTP.items()}
    out: Dict[str, Any] = {}
    if _LAST_NET is not None:
        t0, rx0, tx0 = _LAST_NET
        out["minutes"] = round((now - t0) / 60, 1)
        out["net_rx_mb"] = round((rx - rx0) / 1048576, 2)
        out["net_tx_mb"] = round((tx - tx0) / 1048576, 2)
    rows = {}
    for k, v in cur.items():
        o = _LAST_HTTP.get(k, [0, 0, 0])
        d = [v[0] - o[0], v[1] - o[1], v[2] - o[2]]
        if d[0] > 0:
            rows[k] = {"calls": d[0], "sent_kb": round(d[1] / 1024, 1), "recv_kb": round(d[2] / 1024, 1)}
    out["alpaca_http"] = dict(sorted(rows.items(), key=lambda kv: -kv[1]["recv_kb"])[:8])
    _LAST_NET, _LAST_HTTP = (now, rx, tx), cur
    return "TRAFFIC_METER " + json.dumps(out, sort_keys=True)
