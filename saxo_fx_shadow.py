"""Saxo SIM FX pilot, SHADOW MODE ONLY.

Reads daily FX prices from the Saxo SIM environment and logs what a simple
trend rule *would* do. This module contains no order code: it only issues GET
requests through the engine's guarded ``_request`` (SIM-only, byte budget).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger("saxo_fx_shadow")

PAIRS = ("EURUSD", "GBPUSD", "USDJPY")
PILOT_UNITS = 10_000          # planned size per trade once orders are approved
MAX_EXPOSURE_PCT = 0.10       # planned cap, whole FX pilot
STOP_LOSS_PCT = 0.01          # planned stop per trade
PILOT_HALT_LOSS_PCT = 0.05    # planned pilot stop
SMA_DAYS = 50
SLOPE_DAYS = 5
MIN_BARS = SMA_DAYS + SLOPE_DAYS


def _sma(values: List[float], n: int, end: int = 0) -> Optional[float]:
    seg = values[: len(values) - end] if end else values
    return sum(seg[-n:]) / n if len(seg) >= n else None


def decide(closes: List[float]) -> str:
    """LONG when price > SMA50 and SMA50 is rising, else FLAT. Long-only."""
    now = _sma(closes, SMA_DAYS)
    before = _sma(closes, SMA_DAYS, SLOPE_DAYS)
    if now is None or before is None:
        return "NO_DATA"
    return "LONG" if closes[-1] > now and now > before else "FLAT"


def _close(row: Dict[str, Any]) -> Optional[float]:
    try:
        if row.get("Close") is not None:
            return float(row["Close"])
        bid, ask = row.get("CloseBid"), row.get("CloseAsk")
        if bid is not None and ask is not None:
            return (float(bid) + float(ask)) / 2.0
    except (TypeError, ValueError):
        pass
    return None


class FxShadow:
    def __init__(self, state_dir: Path, request: Callable[..., Any]) -> None:
        self.state_path = Path(state_dir) / "saxo_fx_shadow.json"
        self.log_path = Path(state_dir) / "saxo_fx_shadow_log.jsonl"
        self.request = request

    def _load(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text())
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def run_once_per_day(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        state = self._load()
        if state.get("day") == today:
            return
        pairs: Dict[str, Any] = dict(state.get("pairs") or {})
        for pair in PAIRS:
            try:
                pairs[pair] = self._one(pair, pairs.get(pair) or {})
            except Exception as exc:  # never break the Norway engine
                prev = dict(pairs.get(pair) or {})
                prev["error"] = str(getattr(exc, "status", "")) or type(exc).__name__
                pairs[pair] = prev
        out = {"mode": "SHADOW_NO_ORDERS", "day": today, "pairs": pairs}
        self.state_path.write_text(json.dumps(out, ensure_ascii=False))
        log.warning("SAXO_FX_SHADOW %s", json.dumps(out, ensure_ascii=False, separators=(",", ":")))

    def _one(self, pair: str, prev: Dict[str, Any]) -> Dict[str, Any]:
        uic = prev.get("uic")
        if not uic:
            data = self.request("GET", "/ref/v1/instruments", params={
                "$top": 10, "AssetTypes": "FxSpot", "Keywords": pair, "IncludeNonTradable": "false"})
            row = next((r for r in (data.get("Data") or [])
                        if str(r.get("Symbol", "")).upper() == pair and r.get("Identifier") is not None), None)
            if not row:
                return {"status": "NOT_FOUND"}
            uic = int(row["Identifier"])
        info: Dict[str, Any] = {"uic": int(uic), "min_size": prev.get("min_size")}
        if info["min_size"] is None:
            det = self.request("GET", f"/ref/v1/instruments/details/{int(uic)}/FxSpot")
            info["min_size"] = det.get("MinimumTradeSize")
        charts = self.request("GET", "/chart/v3/charts", params={
            "AssetType": "FxSpot", "Uic": int(uic), "Horizon": 1440, "Count": MIN_BARS + 15,
            "FieldGroups": "Data"})
        closes = [c for c in (_close(r) for r in (charts.get("Data") or [])) if c and c > 0]
        info["bars"] = len(closes)
        info["signal"] = decide(closes) if len(closes) >= MIN_BARS else "NO_DATA"
        info["last_close"] = closes[-1] if closes else None
        info["size_ok"] = info["min_size"] is None or float(info["min_size"]) <= PILOT_UNITS
        # virtual position: enter on LONG, leave on FLAT or -1 % stop
        pos = prev.get("virtual_entry")
        price = info["last_close"]
        action = "WAIT"
        if price:
            if pos is None and info["signal"] == "LONG" and info["size_ok"]:
                pos, action = price, "WOULD_BUY"
            elif pos is not None and (info["signal"] == "FLAT" or price <= pos * (1 - STOP_LOSS_PCT)):
                pct = (price / pos - 1.0) * 100
                info["virtual_trade_pct"] = round(pct, 3)
                info["virtual_total_pct"] = round(float(prev.get("virtual_total_pct") or 0) + pct, 3)
                pos, action = None, "WOULD_SELL"
        info["virtual_entry"] = pos
        info.setdefault("virtual_total_pct", prev.get("virtual_total_pct", 0.0))
        info["would_do"] = action
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "pair": pair, **info}) + "\n")
        return info
