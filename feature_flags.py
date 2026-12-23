"""Read-only on/off flags for data-only background parts (control.json, default ON).

Never touches trading: the trend engines, stops and the 5 % drawdown guard do not read these
flags. A missing, unreadable or non-boolean value means ON (nothing changes by accident).
"""
from __future__ import annotations

import json
from typing import Any, Dict

DATA_FLAGS = ("ai_training_enabled", "v7_shadow_enabled", "research_worker_enabled", "ai_pilot_trial_enabled")


def enabled(control_path: Any, name: str) -> bool:
    try:
        with open(control_path, encoding="utf-8") as fh:
            data: Dict[str, Any] = json.load(fh)
    except (OSError, ValueError):
        return True
    return not (isinstance(data, dict) and data.get(name) is False)
