"""Account-level buy stop: if total account value falls 5 % from its peak, all NEW buys stop.

* Peak is measured from the first observation after the rule is introduced and is
  persisted in drawdown_guard.json (survives restarts).
* Only buys are blocked. Sells, stops and the 15 % kill keep working; nothing is force-sold.
* Once halted, buys stay stopped until the owner resumes via the dashboard (resume()).
* Missing/invalid/stale equity never latches the halt, but buys are refused while the
  state is unknown (fail closed).
* Deposits/withdrawals (cash activities CSD/CSW) since the peak are netted out before
  a drop is accepted; if they cannot be read the drop is "unverified" (buys blocked,
  no latch).
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

THRESHOLD = 0.05
STALE_SEC = 1800
FILE = "drawdown_guard.json"
_LOCK = threading.RLock()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _path(state_dir) -> Path:
    return Path(state_dir) / FILE


def load(state_dir) -> Dict[str, Any]:
    try:
        data = json.loads(_path(state_dir).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(state_dir, st: Dict[str, Any]) -> None:
    p = _path(state_dir)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def observe(state_dir, equity: Any, flows_fn: Optional[Callable[[str], float]] = None,
            now: Optional[float] = None) -> Dict[str, Any]:
    """Feed one account-value reading. flows_fn(since_iso) -> net deposits minus withdrawals (USD)."""
    now = time.time() if now is None else now
    with _LOCK:
        st = load(state_dir)
        try:
            eq = float(equity)
        except (TypeError, ValueError):
            eq = float("nan")
        if not math.isfinite(eq) or eq <= 0:
            st["last_error"] = "EQUITY_INVALID"
            st["last_error_at"] = _iso(now)
            if st:
                _save(state_dir, st)
            return st
        st.pop("last_error", None)
        st["last_equity"], st["last_check"], st["last_check_iso"] = round(eq, 2), now, _iso(now)
        if "peak" not in st:
            st.update(peak=round(eq, 2), peak_at=_iso(now), started_at=_iso(now), halted=False, unverified=False)
        if st.get("halted"):
            _save(state_dir, st)
            return st
        if eq > st["peak"]:
            st.update(peak=round(eq, 2), peak_at=_iso(now), unverified=False)
        elif eq <= st["peak"] * (1 - THRESHOLD):
            try:
                net = float(flows_fn(st["peak_at"])) if flows_fn else 0.0
                if not math.isfinite(net):
                    raise ValueError("flows")
            except Exception:  # noqa: BLE001 - cannot tell a withdrawal from a loss: block, do not latch
                st["unverified"] = True
            else:
                adjusted = st["peak"] + net
                if adjusted > 0 and eq <= adjusted * (1 - THRESHOLD):
                    st.update(halted=True, unverified=False, halted_at=_iso(now), halted_equity=round(eq, 2),
                              halted_peak=round(adjusted, 2), halted_drop_pct=round((eq / adjusted - 1) * 100, 2))
                else:  # the drop was a withdrawal: re-base the peak
                    st.update(peak=round(max(adjusted, eq), 2), peak_at=_iso(now), unverified=False)
        else:
            st["unverified"] = False
        _save(state_dir, st)
        return st


def buy_blocked(state_dir, now: Optional[float] = None) -> Tuple[bool, str]:
    now = time.time() if now is None else now
    st = load(state_dir)
    if not st or "peak" not in st:
        return True, "NO_DATA"
    if st.get("halted"):
        return True, "HALTED"
    if st.get("unverified"):
        return True, "UNVERIFIED"
    if now - float(st.get("last_check") or 0) > STALE_SEC:
        return True, "STALE"
    return False, ""


def resume(state_dir, equity: Any, now: Optional[float] = None) -> Dict[str, Any]:
    """Owner approval: buys may start again; the peak restarts from the current value."""
    now = time.time() if now is None else now
    eq = float(equity)
    if not math.isfinite(eq) or eq <= 0:
        raise ValueError("equity required")
    with _LOCK:
        st = load(state_dir)
        st.update(halted=False, unverified=False, peak=round(eq, 2), peak_at=_iso(now), last_equity=round(eq, 2),
                  last_check=now, last_check_iso=_iso(now), resumed_at=_iso(now))
        for k in ("halted_at", "halted_equity", "halted_peak", "halted_drop_pct"):
            st.pop(k, None)
        _save(state_dir, st)
        return st


def public_status(state_dir, now: Optional[float] = None) -> Dict[str, Any]:
    st = load(state_dir)
    blocked, reason = buy_blocked(state_dir, now)
    keys = ("peak", "peak_at", "last_equity", "last_check_iso", "halted", "halted_at", "halted_equity",
            "halted_peak", "halted_drop_pct", "resumed_at", "started_at", "unverified")
    out = {k: st[k] for k in keys if k in st}
    out.update(threshold_pct=THRESHOLD * 100, buys_blocked=blocked, reason=reason)
    if st.get("last_equity") and st.get("peak"):
        out["drop_from_peak_pct"] = round((st["last_equity"] / st["peak"] - 1) * 100, 2)
    out["message"] = ("STOPP: kontoen har falt 5 % fra toppen. Alle nye kjøp er stoppet til du sier ja."
                      if reason == "HALTED" else
                      "Nye kjøp er midlertidig stoppet fordi kontoverdien ikke er bekreftet." if blocked else "")
    return out
