"""Read-only on/off flags for data-only background parts (control.json, default ON).

Never touches trading: the trend engines, stops and the 5 % drawdown guard do not read these
flags. A missing, unreadable or non-boolean value means ON (nothing changes by accident).
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Dict

DATA_FLAGS = ("ai_training_enabled", "v7_shadow_enabled", "research_worker_enabled", "ai_pilot_trial_enabled")
# Owner-approved 3-day pause (card 23.12.2026): data-only parts, resumes by itself at the end time.
# Revert this block (or let it expire) to switch back on. Trading code never reads this.
PAUSED_UNTIL = {
    "ai_training_enabled": "2026-12-26T08:30:00Z",
    "v7_shadow_enabled": "2026-12-26T08:30:00Z",
    "ai_pilot_trial_enabled": "2026-12-26T08:30:00Z",
}


def _epoch(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def enabled(control_path: Any, name: str, now: Any = None) -> bool:
    until = PAUSED_UNTIL.get(name)
    if until and (time.time() if now is None else now) < _epoch(until):
        return False
    try:
        with open(control_path, encoding="utf-8") as fh:
            data: Dict[str, Any] = json.load(fh)
    except (OSError, ValueError):
        return True
    return not (isinstance(data, dict) and data.get(name) is False)


def explicitly_on(control_path: Any, name: str) -> bool:
    """For flags that are OFF unless control.json says true (missing/unreadable = off)."""
    try:
        with open(control_path, encoding="utf-8") as fh:
            data: Dict[str, Any] = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get(name) is True
