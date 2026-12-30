#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
trading_bot.py (IEX + Quotes) - IMPROVED DROP-IN

Mål:
- Beholde samme filmodell: control.json + status.json
- Beholde Alpaca REST via requests
- Beholde eksisterende strategi-modi: cross / trend / hype
- Beholde popup ved faktisk trading
- Gjøre loopen raskere og mindre tung:
  * parallell henting av data
  * cache av bars mellom looper
  * mindre unødvendig clock/bars-belastning
  * tryggere request-retry og timeout
"""

from __future__ import annotations

import json
import os
import time
import math
import traceback
import threading
import socket
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote as url_quote

import requests
from intelligence_engine import IntelligenceEngine, group_for_symbol
from research_worker import ResearchWorker
from profit_engine import ProfitEngine
from v7_policy_coordinator import V7PolicyCoordinator
from resource_policy import disk_budget, merge_stream_bars, stream_quotes_first, stream_origin_matches
from quote_fallback import FlatQuoteFallback, priority_symbols
from paper_research import persist_candles, SYMBOLS as RESEARCH_SYMBOLS
from execution_guard import ExecutionGuard
import trend_risk
from adaptive_edge import AdaptiveRouter, ShadowLab, dynamic_universe, sector_confirmation
from runtime_audit import RuntimeAudit, EntryConfirmation, supervise_stocks, epoch
from broker_history import BrokerHistory
from paper_ai_stock_pilot import (PaperStockPilot, enabled as ai_pilot_enabled, owned_pilot_position,
                                  stock_entry_mode, entry_admission)
from symbol_pnl_view import dashboard_symbol_pnl
from market_discovery_integration import expand_stock_universe, reconcile_discovery_exposure
from state_storage import resolve_state_dir, health as backup_health
from render_usage_guard import read_usage, throttle_limits
from trade_health import quote_health, bar_health, order_activity, stale_broker_supervision, canonical_bars, order_audit, entry_control_allows
from position_state import (FLAT, LONG, entry_position_allowed, hold_non_flat_position,
                            position_state, validate_broker_positions)

try:
    import tkinter as tk
    from tkinter import messagebox
except Exception:
    tk = None
    messagebox = None


HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = str(resolve_state_dir(HERE))
import drawdown_guard  # noqa: E402
os.makedirs(STATE_DIR, exist_ok=True)
CONTROL_PATH = os.path.join(STATE_DIR, "control.json")
SNAPSHOT_MIN_INTERVAL_SEC = 300
STATUS_PATH = os.path.join(STATE_DIR, "status.json")
TRADE_PLANS_PATH = os.path.join(STATE_DIR, "trade_plans_v4.json")
BOT_INSTANCE_PORT = int(os.getenv("TRADINGBOT_INSTANCE_PORT", "5051"))
MARKET_DISCOVERY = None  # Injected by cloud_app after persistent state is restored.


def merge_fresh_stream_quotes(rest_quotes: Dict[str, Dict[str, Any]], symbols: List[str],
                              intelligence: Any, stale_sec: int = 20, *,
                              expected_feed=None, expected_market=None) -> Dict[str, Dict[str, Any]]:
    """Prefer a genuinely newer live stream quote over delayed REST snapshots.

    Never synthesize timestamps, and never treat an absent/stale quote as fresh.
    This only improves data selection; existing entry freshness/risk gates remain.
    """
    merged = dict(rest_quotes)
    now = utc_now()
    try:
        lock = getattr(intelligence, "lock", None)
        if lock is None:
            return merged
        with lock:
            live = {symbol_key(sym): dict(intelligence.live_quotes.get(symbol_key(sym)) or {})
                    for sym in symbols}
    except Exception:
        return merged
    for sym in symbols:
        stream = live.get(symbol_key(sym)) or {}
        try:
            if not stream_origin_matches(stream, feed=expected_feed, market=expected_market):
                continue
            bid, ask = float(stream.get("bid") or 0), float(stream.get("ask") or 0)
            stamp = parse_any_ts(stream.get("ts"))
            if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask >= bid and stamp):
                continue
            age = (now - stamp).total_seconds()
            if not (-2 <= age <= max(1, int(stale_sec))):
                continue
            previous = merged.get(sym) or merged.get(sym.upper()) or {}
            prev_dt = parse_any_ts(previous.get("t") or previous.get("timestamp"))
            previous_ok = quote_health(previous.get("bp"), previous.get("ap"),
                                       previous.get("t") or previous.get("timestamp"),
                                       now.timestamp(), stale_sec)["fresh"]
            if not previous_ok or prev_dt is None or stamp > prev_dt:
                merged[sym.upper()] = {"bp": bid, "ap": ask, "t": stamp.isoformat()}
        except (ValueError, TypeError, OverflowError):
            continue
    return merged


def runtime_bot_version() -> str:
    from app_version import runtime_version
    return runtime_version()


def acquire_single_instance_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", BOT_INSTANCE_PORT))
        sock.listen(1)
        return sock
    except OSError as e:
        sock.close()
        raise RuntimeError(
            f"Another trading_bot instance appears to be running (local port {BOT_INSTANCE_PORT} is busy)."
        ) from e


DEFAULT_CONTROL: Dict[str, Any] = {
    "config_version": 11,
    "paused": True,
    "kill": False,
    "armed": False,
    "extended_hours": False,
    "test_mode": False,
    "strategy_mode": "scalp",
    "poll_sec": 1,
    "render_usage_guard_enabled": True,
    "render_usage_block_new_entries_at": "HARD",
    "fast_sma": 6,
    "slow_sma": 18,
    "timeframe": "1Min",
    "bars_limit": 160,
    "stock_qty": 1,
    "cooldown_sec": 45,
    "max_spread_usd": 0.08,
    "max_spread_bps": 8.0,
    "extended_limit_buffer_bps": 5.0,
    "quote_stale_sec": 20,
    "skip_if_open_order": True,
    "hype_mom_n": 4,
    "min_mom_pct": 0.0006,
    "min_move_pct": 0.00015,
    "min_abs_slope": 0.02,
    "min_slope_pct": 0.00015,
    "take_profit_pct": 0.0040,
    "stop_loss_pct": 0.0030,
    "trailing_activate_pct": 0.0020,
    "trailing_stop_pct": 0.0025,
    "max_hold_sec": 1800,
    "max_positions": 5,
    "max_positions_per_group": 2,
    "daily_loss_limit_pct": 0.02,
    "refresh_bars_every_sec": 10,
    "quotes_batch_size": 200,
    "bars_batch_size": 200,
    "market_mode": "auto",
    "crypto_strategy_mode": "scalp",
    "crypto_notional_usd": 100.0,
    "crypto_cooldown_sec": 30,
    "crypto_max_spread_bps": 25.0,
    "crypto_take_profit_pct": 0.0100,
    "crypto_stop_loss_pct": 0.0060,
    "crypto_trailing_activate_pct": 0.0060,
    "crypto_trailing_stop_pct": 0.0040,
    "crypto_max_hold_sec": 2700,
    "crypto_max_positions": 3,
    "crypto_taker_fee_bps": 25.0,
    "crypto_min_net_edge_bps": 20.0,
    "crypto_entry_confirm_bars": 2,
    "crypto_tier1_symbols": ["BTC/USD", "ETH/USD", "SOL/USD"],
    "crypto_tier2_score_bonus": 7.0,
    "crypto_tier2_ev_bonus_bps": 10.0,
    "crypto_tier2_confirm_bonus": 1,
    "crypto_tier2_notional_factor": 0.50,
    "crypto_symbols": [
        "BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "DOGE/USD", "LINK/USD", "AVAX/USD"
    ],
    "symbols": [
        "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "GOOG", "META", "TSLA", "AVGO", "AMD",
        "NFLX", "INTC", "QCOM", "TXN", "AMAT", "MU", "IBM", "ORCL", "ADBE", "CRM",
        "CSCO", "INTU", "PYPL", "NOW", "UBER", "ABNB", "BKNG", "SNOW", "PLTR", "CRWD",
        "PANW", "ZS", "SNPS", "CDNS", "JPM", "BAC", "WFC", "C", "GS", "MS",
        "V", "MA", "AXP", "KO", "PEP", "COST", "WMT", "HD", "UNH", "LLY",
        "XOM", "CVX", "COP", "OXY", "XLE", "LMT", "NOC", "RTX", "GD", "SPY", "QQQ",
        "IWM", "DIA", "SMH", "XLK", "XLF", "XLI", "XLV", "XLY", "XLP", "XLC", "XLU", "XLB", "GLD", "TLT"
    ],
    "intelligence_enabled": True,
    "activity_profile": "active",
    "intelligence_entry_score": 60.0,
    "intelligence_exit_score": 38.0,
    # V4 research-edge profit engine. Existing static TP/SL remain fallback only.
    "profit_engine_enabled": True,
    "paper_edge_research": True,
    "broker_bracket_enabled": True,
    "stock_slippage_bps": 2.5,
    "crypto_slippage_bps": 4.0,
    "max_stock_notional_usd": 5000.0,
    "max_crypto_notional_usd": 750.0,
    "stock_max_position_pct_equity": 0.02,
    "crypto_max_position_pct_equity": 0.0075,
    "stock_risk_pct_equity": 0.0005,
    "crypto_risk_pct_equity": 0.00035,
    "min_live_calibration_samples": 50.0,
    "allow_unvalidated_live": False,
    # V4.2 execution-safety: soft strategy exits must persist briefly; hard risk exits remain immediate.
    "soft_exit_min_hold_sec": 90,
    "soft_exit_confirm_sec": 20,
    "entry_require_signal_reset": True,
    # V4.4 profit/stability controls derived from the 7-day execution review.
    "stock_entry_cutoff_min": 15,
    "stock_flatten_before_close_min": 5,
    "stock_entry_confirm_sec": 20,
    "stock_entry_min_progress_bps": 1.0,
    "stock_loss_streak_window_sec": 1800,
    "stock_loss_streak_count": 2,
    "stock_loss_streak_cooldown_sec": 1800,
    "stock_group_loss_streak_count": 3,
    "soft_exit_consensus_min": 2,
    # V4.10: broker bracket remains primary protection. Soft discretionary exits
    # need stronger evidence before the bot cancels that protection.
    "bracket_soft_exit_min_hold_sec": 300,
    "bracket_soft_exit_consensus_min": 3,
    # Block fresh entries around high-impact corporate actions from Alpaca Market Data.
    "corporate_actions_enabled": True,
    "corporate_action_lookahead_days": 3,
    "decision_log_interval_sec": 300,
    # V4.5 adaptive edge: all enabled by default, but challengers are shadow-only.
    "adaptive_router_enabled": True,
    "dynamic_universe_enabled": True,
    "dynamic_universe_top_n": 18,
    "market_discovery_enabled": True,
    # Data-only background parts (read by feature_flags.py); ON by default. Never read by trading code.
    "ai_training_enabled": True,
    "v7_shadow_enabled": True,
    "research_worker_enabled": True,
    "ai_pilot_trial_enabled": True,
    # Stock quote ticks on the WebSocket (traffic): OFF by default; minute bars stay on.
    "stock_stream_quotes_enabled": False,
    "sector_confirmation_enabled": True,
    "champion_challenger_enabled": True,
    "shadow_log_interval_sec": 60,
    "test_buy": {"symbol": "AAPL", "qty": 1, "go": False},
    "test_sell_all": {"symbol": "AAPL", "go": False},
}


def ensure_control_file() -> Dict[str, Any]:
    """Load control.json and migrate older installs without losing user state.

    V4 migration is deliberately additive: existing armed/paused/strategy values
    stay intact, while new intelligence defaults and recommended market symbols
    are merged automatically after a cloud code update.
    """
    try:
        with open(CONTROL_PATH, "r", encoding="utf-8") as f:
            control = json.load(f)
    except FileNotFoundError:
        control = {}
        changed = True
    except (OSError, ValueError):
        control = None
        changed = False
    else:
        changed = False
    if not isinstance(control, dict):
        # Preserve unreadable operator state; do not persist default settings.
        fallback = json.loads(json.dumps(DEFAULT_CONTROL))
        fallback["_control_file_unavailable"] = True
        return fallback

    old_version = int(control.get("config_version", 0) or 0)
    # Add any newly introduced settings, never overwrite existing user settings.
    for key, value in DEFAULT_CONTROL.items():
        if key not in control:
            control[key] = json.loads(json.dumps(value)) if isinstance(value, (dict, list)) else value
            changed = True

    # V3/V4 expand the research universe. Merge rather than replace so custom
    # user tickers survive upgrades and new recommended tickers appear.
    if old_version < 3:
        existing = [str(x).upper().strip() for x in (control.get("symbols") or []) if str(x).strip()]
        merged = list(dict.fromkeys(existing + list(DEFAULT_CONTROL["symbols"])))
        if merged != control.get("symbols"):
            control["symbols"] = merged
            changed = True
        cexisting = [str(x).upper().strip() for x in (control.get("crypto_symbols") or []) if str(x).strip()]
        cmerged = list(dict.fromkeys(cexisting + list(DEFAULT_CONTROL["crypto_symbols"])))
        if cmerged != control.get("crypto_symbols"):
            control["crypto_symbols"] = cmerged
            changed = True

    # V4.4 deliberately upgrades a few unsafe legacy defaults observed in paper data.
    # These are execution-safety settings rather than personal strategy preferences.
    if old_version < 6:
        if int(control.get("soft_exit_min_hold_sec", 20) or 20) <= 20:
            control["soft_exit_min_hold_sec"] = 90
            changed = True
        if int(control.get("soft_exit_confirm_sec", 10) or 10) <= 10:
            control["soft_exit_confirm_sec"] = 20
            changed = True
        for _k in ("stock_entry_cutoff_min", "stock_flatten_before_close_min", "stock_loss_streak_window_sec",
                   "stock_loss_streak_count", "stock_loss_streak_cooldown_sec", "decision_log_interval_sec",
                   "dynamic_universe_top_n", "shadow_log_interval_sec"):
            if _k not in control:
                control[_k] = DEFAULT_CONTROL[_k]
                changed = True

    if old_version < 9:
        for _k in ("bracket_soft_exit_min_hold_sec", "bracket_soft_exit_consensus_min",
                   "corporate_actions_enabled", "corporate_action_lookahead_days"):
            if _k not in control:
                control[_k] = DEFAULT_CONTROL[_k]
                changed = True

    # V4.11 expands the existing equity engine with liquid ETFs that require no
    # new execution model. Custom symbols are preserved.
    if old_version < 10:
        etfs = ["IWM", "DIA", "SMH", "XLK", "XLF", "XLI", "GLD", "TLT"]
        existing = [str(x).upper().strip() for x in (control.get("symbols") or []) if str(x).strip()]
        merged = list(dict.fromkeys(existing + etfs))
        if merged != control.get("symbols"):
            control["symbols"] = merged
            changed = True
        for _k in ("render_usage_guard_enabled", "render_usage_block_new_entries_at"):
            if _k not in control:
                control[_k] = DEFAULT_CONTROL[_k]
                changed = True

    if old_version < 11:
        # Sector ETFs extend the existing Alpaca equity engine; no new broker path.
        sector_etfs = ["XLV", "XLY", "XLP", "XLC", "XLU", "XLB"]
        existing = [str(x).upper().strip() for x in (control.get("symbols") or []) if str(x).strip()]
        merged = list(dict.fromkeys(existing + sector_etfs))
        if merged != control.get("symbols"):
            control["symbols"] = merged
            changed = True
        for _k in ("crypto_tier1_symbols", "crypto_tier2_score_bonus", "crypto_tier2_ev_bonus_bps",
                   "crypto_tier2_confirm_bonus", "crypto_tier2_notional_factor"):
            if _k not in control:
                control[_k] = json.loads(json.dumps(DEFAULT_CONTROL[_k])) if isinstance(DEFAULT_CONTROL[_k], (dict, list)) else DEFAULT_CONTROL[_k]
                changed = True

    if control.get("config_version") != DEFAULT_CONTROL["config_version"]:
        control["config_version"] = DEFAULT_CONTROL["config_version"]
        changed = True

    if changed:
        safe_write_json(CONTROL_PATH, control)
    return control



# ----------------------------
# Utilities
# ----------------------------
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def safe_read_json(path: str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def safe_write_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def to_bool_env(v: Optional[str], default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "y", "on")


def popup_trade(message: str) -> None:
    def _show() -> None:
        if tk is None or messagebox is None:
            return
        try:
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            messagebox.showinfo("Trading Bot", message, parent=root)
            root.destroy()
        except Exception:
            pass

    threading.Thread(target=_show, daemon=True).start()


def parse_any_ts(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        s = str(value).strip()
        if not s:
            return None
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def timeframe_to_seconds(timeframe: str) -> int:
    tf = (timeframe or "").strip().lower()
    mapping = {
        "1min": 60,
        "5min": 300,
        "15min": 900,
        "30min": 1800,
        "1hour": 3600,
        "1day": 86400,
    }
    return mapping.get(tf, 60)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> int:
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    delta = (weekday - first.weekday()) % 7
    return 1 + delta + (n - 1) * 7


def eastern_now() -> datetime:
    """Return current US Eastern time, even on Windows without system tzdata."""
    now = utc_now()
    try:
        return now.astimezone(ZoneInfo("America/New_York"))
    except (ZoneInfoNotFoundError, ModuleNotFoundError):
        # Fallback implements the current US DST rule:
        # second Sunday in March 02:00 EST -> first Sunday in November 02:00 EDT.
        year = now.year
        march_day = _nth_weekday_of_month(year, 3, 6, 2)  # Sunday=6
        nov_day = _nth_weekday_of_month(year, 11, 6, 1)
        dst_start_utc = datetime(year, 3, march_day, 7, 0, tzinfo=timezone.utc)
        dst_end_utc = datetime(year, 11, nov_day, 6, 0, tzinfo=timezone.utc)
        is_dst = dst_start_utc <= now < dst_end_utc
        offset = timedelta(hours=-4 if is_dst else -5)
        name = "EDT" if is_dst else "EST"
        return now.astimezone(timezone(offset, name=name))


def stock_session_for_et(et: datetime, allow_extended: bool) -> str:
    """Return REGULAR/PREMARKET/AFTERHOURS/OVERNIGHT/CLOSED for US equities.

    Holiday eligibility is still enforced by Alpaca when an order is submitted.
    """
    wd = et.weekday()  # Mon=0 ... Sun=6
    minute = et.hour * 60 + et.minute
    if wd <= 4 and (9 * 60 + 30) <= minute < 16 * 60:
        return "REGULAR"
    if not allow_extended:
        return "CLOSED"
    if wd <= 4 and 4 * 60 <= minute < (9 * 60 + 30):
        return "PREMARKET"
    if wd <= 4 and 16 * 60 <= minute < 20 * 60:
        return "AFTERHOURS"
    overnight = (wd == 6 and minute >= 20 * 60) or (wd in (0, 1, 2, 3) and (minute < 4 * 60 or minute >= 20 * 60)) or (wd == 4 and minute < 4 * 60)
    if overnight:
        return "OVERNIGHT"
    return "CLOSED"


def current_stock_session(regular_market_open: bool, allow_extended: bool) -> str:
    if regular_market_open:
        return "REGULAR"
    session = stock_session_for_et(eastern_now(), allow_extended)
    # Alpaca clock is authoritative during regular hours (holidays/halts).
    if session == "REGULAR":
        return "CLOSED"
    return session


def is_supported_extended_session_now() -> bool:
    return current_stock_session(False, True) in {"PREMARKET", "AFTERHOURS", "OVERNIGHT"}


def regular_minutes_to_close_et(et: Optional[datetime] = None) -> Optional[float]:
    """Minutes until the regular 16:00 ET close on a weekday; None outside regular hours."""
    et = et or eastern_now()
    if et.weekday() > 4:
        return None
    minute = et.hour * 60 + et.minute + et.second / 60.0
    if minute < 9 * 60 + 30 or minute >= 16 * 60:
        return None
    return max(0.0, 16 * 60 - minute)


# ----------------------------
# .env loader (no deps)
# ----------------------------
def _strip_quotes(v: str) -> str:
    v = (v or "").strip()
    v = v.lstrip("\ufeff").strip()
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        v = v[1:-1].strip()
    return v


def load_dotenv_local(dotenv_path: str) -> Dict[str, str]:
    values: Dict[str, str] = {}
    try:
        with open(dotenv_path, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = _strip_quotes(v)
                if k:
                    values[k] = v
                    # Keep explicit server/cloud environment variables authoritative.
                    # Local .env only fills values that are not already set.
                    os.environ.setdefault(k, v)
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return values


LOCAL_ENV: Dict[str, str] = {}
for _cfg_path in (
    os.path.join(HERE, ".env"),
    os.path.join(HERE, "tradingbot.env"),
    os.path.join(HERE, "ALPACA_KEYS.env"),
    "/etc/secrets/tradingbot.env",
    "/etc/secrets/alpaca_keys.env",
):
    _loaded = load_dotenv_local(_cfg_path)
    for _k, _v in _loaded.items():
        LOCAL_ENV.setdefault(_k, _v)


def _env_value(*names: str, default: str = "") -> str:
    # Explicit process environment wins (Render/VPS/Docker secrets).
    for name in names:
        v = os.getenv(name)
        if v is not None and str(v).strip() != "":
            return str(v)
    for name in names:
        v = LOCAL_ENV.get(name)
        if v is not None and str(v).strip() != "":
            return str(v)
    return default


@dataclass
class BotCfg:
    key: str
    secret: str
    paper: bool
    trading_base: str
    data_base: str
    stock_feed: str


def load_cfg() -> BotCfg:
    key = _strip_quotes(_env_value("ALPACA_KEY", "APCA_API_KEY_ID", "ALPACA_KEY_ID"))
    secret = _strip_quotes(_env_value("ALPACA_SECRET", "APCA_API_SECRET_KEY", "ALPACA_SECRET_KEY"))
    key = (key or "").strip()
    secret = (secret or "").strip()
    if not key or not secret:
        raise RuntimeError(
            "Mangler Alpaca keys. Bruk ALPACA_KEY + ALPACA_SECRET som Render Environment-variabler, "
            "eller Render Secret File /etc/secrets/tradingbot.env, eller lokal tradingbot.env/.env."
        )

    paper = to_bool_env(_env_value("ALPACA_PAPER", default="true"), True)
    trading_base = "https://paper-api.alpaca.markets" if paper else "https://api.alpaca.markets"

    data_base = (_env_value("ALPACA_DATA_BASE", default="https://data.alpaca.markets") or "").strip().rstrip("/")
    if not data_base:
        data_base = "https://data.alpaca.markets"

    stock_feed = (_env_value("ALPACA_DATA_FEED", default="auto") or "auto").strip().lower()
    # V4.5 defaults to best-available feed even if an older Render install still
    # carries ALPACA_DATA_FEED=iex. Set ALPACA_DATA_FEED_AUTO=false to lock it.
    if to_bool_env(_env_value("ALPACA_DATA_FEED_AUTO", default="true"), True) and stock_feed in {"iex", "auto", "best", ""}:
        stock_feed = "auto"

    return BotCfg(
        key=key,
        secret=secret,
        paper=paper,
        trading_base=trading_base,
        data_base=data_base,
        stock_feed=stock_feed,
    )


class AlpacaAuthError(RuntimeError):
    pass


class AlpacaApiError(RuntimeError):
    def __init__(self, status_code: int, message: Any):
        self.status_code = int(status_code)
        self.payload = message
        super().__init__(f"Alpaca API {self.status_code}: {message}")


class AlpacaRest:
    _transport_budget_aware = True
    _api_budget = None  # Shared cloud budget injected before client startup.

    def __init__(self, cfg: BotCfg) -> None:
        if not cfg.paper or cfg.trading_base.rstrip("/") != "https://paper-api.alpaca.markets":
            raise RuntimeError("PAPER_ONLY_BLOCK: live Alpaca endpoint refused")
        self.cfg = cfg
        self._cooldowns = {}
        self.s = requests.Session()
        import traffic_meter
        traffic_meter.attach(self.s)
        adapter = requests.adapters.HTTPAdapter(pool_connections=64, pool_maxsize=64, max_retries=0)
        self.s.mount("https://", adapter)
        self.s.mount("http://", adapter)
        self.s.headers.update(
            {
                "APCA-API-KEY-ID": cfg.key,
                "APCA-API-SECRET-KEY": cfg.secret,
                "Content-Type": "application/json",
            }
        )

    def _req(
        self,
        method: str,
        url: str,
        *,
        params: Dict[str, Any] | None = None,
        json_body: Any | None = None,
        timeout: Tuple[int, int] = (4, 20),
        allow_404: bool = False,
        budget_reserve: Optional[int] = None,
    ) -> Any:
        if "api.alpaca.markets" in url and not url.startswith("https://paper-api.alpaca.markets/"):
            raise RuntimeError("PAPER_ONLY_BLOCK: live Alpaca endpoint refused")
        if (method.upper() == "POST" and url.rstrip("/").endswith("/v2/orders") and isinstance(json_body, dict)
                and str(json_body.get("side", "")).lower() == "buy"):
            self._buy_guard()
        if time.monotonic() < self._cooldowns.get(url, 0):
            raise AlpacaApiError(429, "Endpoint circuit open; waiting for rate-limit cooldown")
        last_error: Optional[Exception] = None
        # Optional charts retry on the next visible refresh. The trading
        # client's existing transport retry behavior remains unchanged.
        reserve=budget_reserve if budget_reserve is not None else getattr(self,'_chart_budget_reserve',None)
        attempts=1 if reserve is not None else 3
        for attempt in range(attempts):
            # Charge every physical attempt, including retries. A local
            # quota refusal is not a network failure and is not retried.
            budget=self._api_budget
            if budget is not None:
                if reserve is None:
                    budget.before(url)
                elif not budget.try_before(url,reserve=reserve):
                    raise RuntimeError('context_api_budget' if budget_reserve is not None else 'chart_api_budget')
            elif budget_reserve is not None:
                raise RuntimeError('context_api_budget')
            try:
                r = self.s.request(method, url, params=params, json=json_body, timeout=timeout, allow_redirects=False)
                if r.status_code == 429:
                    if budget is not None:
                        budget.note_429(url)
                    from corporate_backoff import retry_seconds
                    delay = max(60.0, retry_seconds(r.headers.get("Retry-After")))
                    self._cooldowns[url] = time.monotonic() + delay
                    raise AlpacaApiError(429, {"message": "Rate limited", "retry_in_sec": delay})
                if allow_404 and r.status_code == 404:
                    return None
                if r.status_code in (401, 403):
                    raise AlpacaAuthError(
                        f"Alpaca authentication failed ({r.status_code}). "
                        "Check PAPER/LIVE API keys with SETUP_ALPACA_KEYS.bat."
                    )
                if r.status_code >= 300:
                    try:
                        msg = r.json()
                    except Exception:
                        msg = r.text
                    raise AlpacaApiError(r.status_code, {"method": method, "url": url, "message": msg})
                if r.text.strip() == "":
                    return None
                return r.json()
            except (AlpacaApiError, AlpacaAuthError):
                raise
            except Exception as e:
                last_error = e
                if method.upper() != "GET" or attempt == attempts - 1:
                    raise
                time.sleep(0.20 * (attempt + 1))
        raise RuntimeError(f"Request failed unexpectedly: {last_error}")

    def account(self) -> Dict[str, Any]:
        acct = self._req("GET", f"{self.cfg.trading_base}/v2/account")
        try:  # 5 % buy-stop watch; never allowed to break the account read
            import drawdown_guard
            if isinstance(acct, dict):
                drawdown_guard.observe(STATE_DIR, acct.get("equity"), self._flows_cached)
                if "last_equity" in acct:
                    acct["day_flow_verified"] = False
                    acct["day_net_flow_usd"] = self._flows_cached(self._previous_close())
                    acct["day_flow_verified"] = True
        except Exception:  # noqa: BLE001
            pass
        return acct

    def _flows_cached(self, since_iso: str) -> float:
        """cash_flows_since, at most once a minute per start time (protects the broker rate limit).
        A failed read is also kept for the minute and raised again: callers fail closed."""
        cache = self.__dict__.setdefault("_flow_cache", {})
        now = time.time()
        hit = cache.get(since_iso)
        if hit and now - hit[0] < 60:
            if isinstance(hit[1], Exception):
                raise hit[1]
            return hit[1]
        try:
            value = self.cash_flows_since(since_iso)
        except Exception as e:  # noqa: BLE001
            cache[since_iso] = (now, e)
            raise
        if len(cache) > 8:
            cache.clear()
        cache[since_iso] = (now, value)
        return value

    def _previous_close(self) -> str:
        """Use previous exchange session, not midnight; respect holidays and early closes."""
        today = eastern_now().date()
        cached = getattr(self, "_close_cache", None)
        if cached and cached[0] == today:
            return cached[1]
        rows = self._req("GET", f"{self.cfg.trading_base}/v2/calendar", params={
            "start": (today - timedelta(days=15)).isoformat(),
            "end": (today - timedelta(days=1)).isoformat()})
        if not isinstance(rows, list) or not rows:
            raise ValueError("calendar unavailable")
        row = max(rows, key=lambda r: r["date"])
        close = datetime.fromisoformat(row["date"] + "T" + row["close"])
        if close.date() >= today or close.date() < today - timedelta(days=15):
            raise ValueError("calendar date")
        iso = close.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._close_cache = (today, iso)
        return iso

    def cash_flows_since(self, since_iso: str) -> float:
        """Net deposits minus withdrawals (USD) since a time; raises when unreadable."""
        total = 0.0
        for kind, sign in (("CSD", 1.0), ("CSW", -1.0)):
            rows = self._req("GET", f"{self.cfg.trading_base}/v2/account/activities",
                             params={"activity_types": kind, "after": since_iso, "direction": "desc", "page_size": 100})
            if not isinstance(rows, list) or len(rows) >= 100:
                raise ValueError("activities incomplete")
            for r in rows:
                if not isinstance(r, dict) or r.get("net_amount") is None:
                    raise ValueError("activity amount missing")
                amount = float(r["net_amount"])
                if not math.isfinite(amount):
                    raise ValueError("invalid amount")
                total += sign * abs(amount)
        return total

    def _buy_guard(self) -> None:
        import drawdown_guard
        blocked, reason = drawdown_guard.buy_blocked(STATE_DIR)
        if blocked and reason in {"NO_DATA", "STALE", "UNVERIFIED"}:
            try:
                self.account()  # fresh value; may settle an unknown state
            except Exception:  # noqa: BLE001
                pass
            blocked, reason = drawdown_guard.buy_blocked(STATE_DIR)
        if blocked:
            raise AlpacaApiError(423, {"message": f"BUY_HALT_{reason}: nye kjøp stoppet av 5 %-regelen"})

    def resolve_stock_feed(self) -> str:
        """Use SIP automatically when the account is entitled, else IEX.

        Alpaca returns a subscription error when recent SIP data is unavailable.
        Explicit ALPACA_DATA_FEED values still win over automatic detection.
        """
        requested = str(getattr(self.cfg, "stock_feed", "auto") or "auto").lower().strip()
        if requested in {"iex", "sip", "delayed_sip"}:
            return requested
        try:
            self.quotes_latest(["SPY"], "sip")
            return "sip"
        except AlpacaApiError as exc:
            if int(getattr(exc, "status_code", 0) or 0) not in {401, 403, 422}:
                pass
        except Exception:
            pass
        return "iex"

    def portfolio_history(
        self, period: str = "7D", timeframe: str = "1H", *, continuous: bool = True
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "period": period,
            "timeframe": timeframe,
            "pnl_reset": "no_reset",
        }
        if continuous:
            params["intraday_reporting"] = "continuous"
        data = self._req("GET", f"{self.cfg.trading_base}/v2/account/portfolio/history", params=params)
        return data if isinstance(data, dict) else {}

    def clock(self) -> Dict[str, Any]:
        return self._req("GET", f"{self.cfg.trading_base}/v2/clock")

    def positions(self) -> List[Dict[str, Any]]:
        return validate_broker_positions(self._req("GET", f"{self.cfg.trading_base}/v2/positions"))

    def get_orders(self, limit: int = 30, status: str = "all", nested: bool = True) -> List[Dict[str, Any]]:
        return self._req(
            "GET",
            f"{self.cfg.trading_base}/v2/orders",
            params={"status": status, "limit": int(limit), "direction": "desc", "nested": str(bool(nested)).lower()},
        )

    def submit_order(
        self,
        symbol: str,
        side: str,
        qty: float,
        tif: str = "day",
        *,
        order_type: str = "market",
        limit_price: Optional[float] = None,
        extended_hours: bool = False,
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "time_in_force": tif,
            "qty": str(qty),
        }
        if order_type == "limit":
            if limit_price is None:
                raise ValueError("limit_price is required for limit orders")
            body["limit_price"] = self._order_price_str(symbol, float(limit_price))
        if extended_hours:
            body["extended_hours"] = True
        if client_order_id:
            body["client_order_id"] = str(client_order_id)
        return self._req("POST", f"{self.cfg.trading_base}/v2/orders", json_body=body)

    def submit_protective_stop(
        self, symbol: str, qty: int, stop_price: float,
        *, client_order_id: str,
    ) -> Dict[str, Any]:
        """Existing long-holding stop, PAPER only. Never an entry or LIVE order."""
        if not self.cfg.paper or self.cfg.trading_base.rstrip("/") != "https://paper-api.alpaca.markets":
            raise RuntimeError("PAPER_ONLY_BLOCK: protective stop denied")
        if str(symbol).upper() != "AEP" or isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise ValueError("Only whole AEP PAPER position stop allowed")
        if not client_order_id.startswith("tbp-aep-"):
            raise ValueError("Missing unique AEP stop client order identifier")
        import math
        if not math.isfinite(float(stop_price)) or float(stop_price) <= 0:
            raise ValueError("invalid stop price")
        body = {
            "symbol": "AEP", "side": "sell", "type": "stop",
            "qty": str(qty), "stop_price": self._order_price_str("AEP", stop_price),
            "time_in_force": "gtc", "client_order_id": client_order_id,
        }
        return self._req("POST", f"{self.cfg.trading_base}/v2/orders", json_body=body)

    @staticmethod
    def _price_str(price: float) -> str:
        p = max(0.0001, float(price))
        return f"{p:.2f}" if p >= 1.0 else f"{p:.4f}"

    @staticmethod
    def _order_price_str(symbol: str, price: float) -> str:
        """Normalize order prices to exchange-valid increments.

        US equities >= $1 use cents; sub-dollar equities use 4 decimals.
        Crypto keeps enough precision for limit orders if introduced later.
        """
        p = max(0.00000001, float(price))
        if "/" in str(symbol):
            return (f"{p:.8f}").rstrip("0").rstrip(".")
        return f"{p:.2f}" if p >= 1.0 else f"{p:.4f}"

    def submit_bracket_order(
        self, symbol: str, qty: float, take_profit_price: float, stop_price: float, tif: str = "day",
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "symbol": symbol, "side": "buy", "type": "market", "time_in_force": tif,
            "qty": str(int(qty) if float(qty).is_integer() else qty),
            "order_class": "bracket",
            "take_profit": {"limit_price": self._order_price_str(symbol, take_profit_price)},
            "stop_loss": {"stop_price": self._order_price_str(symbol, stop_price)},
        }
        if client_order_id:
            body["client_order_id"] = str(client_order_id)
        return self._req("POST", f"{self.cfg.trading_base}/v2/orders", json_body=body)

    def get_order_by_client_order_id(self, client_order_id: str) -> Optional[Dict[str, Any]]:
        cid = str(client_order_id)
        if not cid:
            raise ValueError("missing_client_order_id")
        try:
            data = self._req(
                "GET", f"{self.cfg.trading_base}/v2/orders:by_client_order_id",
                params={"client_order_id": cid},
            )
        except AlpacaApiError as exc:
            if exc.status_code == 404:
                return None
            raise
        # None is a strict not-found contract, not an empty/malformed 2xx.
        if not isinstance(data, dict) or not data.get("id") or str(data.get("client_order_id") or "") != cid:
            raise ValueError("invalid_order_lookup_response")
        return data

    def cancel_order(self, order_id: str) -> Any:
        return self._req("DELETE", f"{self.cfg.trading_base}/v2/orders/{order_id}")

    def close_position(self, symbol: str) -> Any:
        encoded = url_quote(symbol, safe="")
        return self._req("DELETE", f"{self.cfg.trading_base}/v2/positions/{encoded}")

    def quotes_latest(self, symbols: List[str], feed: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        if not symbols:
            return {}
        data = self._req(
            "GET",
            f"{self.cfg.data_base}/v2/stocks/quotes/latest",
            params={"symbols": ",".join(symbols), "feed": feed or self.cfg.stock_feed},
        )
        quotes = (data or {}).get("quotes") or {}
        return quotes if isinstance(quotes, dict) else {}

    def latest_bars(self, symbols: List[str], feed: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
        if not symbols:
            return {}
        data = self._req(
            "GET",
            f"{self.cfg.data_base}/v2/stocks/bars/latest",
            params={"symbols": ",".join(symbols), "feed": feed or self.cfg.stock_feed},
        )
        bars = (data or {}).get("bars") or {}
        return bars if isinstance(bars, dict) else {}

    def corporate_actions(
        self, symbols: List[str], start_date: str, end_date: str,
        types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """High-impact corporate actions from Alpaca Market Data v1.

        This is read-only market data used only as an entry safety filter.
        """
        if not symbols:
            return {}
        params: Dict[str, Any] = {
            "symbols": ",".join(sorted({str(s).upper() for s in symbols if str(s).strip()})),
            "start": start_date,
            "end": end_date,
            "limit": 1000,
        }
        if types:
            params["types"] = ",".join(types)
        from corporate_backoff import corporate_get
        url=f"{self.cfg.data_base}/v1/corporate-actions"
        if self._api_budget is not None:
            self._api_budget.before(url)
        try:
            data=corporate_get(self.s,url,params)
        except Exception as exc:
            if self._api_budget is not None and getattr(getattr(exc,"response",None),"status_code",None)==429:
                self._api_budget.note_429(url)
            raise
        return data if isinstance(data, dict) else {}

    def delayed_context_bars(self,symbols,start_iso,end_iso):
        """One optional, bounded historical SIP request, never for execution."""
        from world_market_context import context_symbols
        wanted=list(dict.fromkeys(symbols))
        if not wanted:
            return {}
        if (len(wanted)>25 or not set(wanted)<=set(context_symbols())
                or self.cfg.paper is not True
                or self.cfg.trading_base.rstrip('/')!='https://paper-api.alpaca.markets'
                or self.cfg.data_base.rstrip('/')!='https://data.alpaca.markets'):
            raise ValueError('CONTEXT_SCOPE')
        start=parse_any_ts(start_iso)
        end=parse_any_ts(end_iso)
        if start is None or end is None or not 0<(end-start).total_seconds()<=5400:
            raise ValueError('CONTEXT_WINDOW')
        data=self._req('GET','https://data.alpaca.markets/v2/stocks/bars',
                       params={'symbols':','.join(wanted),'timeframe':'5Min','limit':500,
                               'feed':'sip','adjustment':'raw','sort':'desc',
                               'start':start_iso,'end':end_iso},
                       timeout=(4,8),budget_reserve=20)
        if not isinstance(data,dict) or not isinstance(data.get('bars'),dict):
            raise ValueError('CONTEXT_INVALID_RESPONSE')
        if data.get('next_page_token'):
            raise ValueError('CONTEXT_INCOMPLETE_PAGE')
        return data['bars']

    def bars(
        self,
        symbols: List[str],
        timeframe: str,
        limit: int,
        start_iso: str,
        end_iso: str,
        feed: Optional[str] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        if not symbols:
            return {}

        wanted = [s.upper() for s in symbols]
        out: Dict[str, List[Dict[str, Any]]] = {s: [] for s in wanted}
        page_token: Optional[str] = None
        # The multi-symbol endpoint applies limit to the whole page, not each symbol.
        # Use a large page and follow next_page_token until each requested symbol has
        # enough bars or the API has no more pages.
        page_limit = min(10000, max(1000, int(limit) * max(1, len(wanted))))

        for _ in range(30):
            params: Dict[str, Any] = {
                "symbols": ",".join(wanted),
                "timeframe": timeframe,
                "limit": page_limit,
                "feed": feed or self.cfg.stock_feed,
                "adjustment": "raw",
                "start": start_iso,
                "end": end_iso,
                "sort": "desc",
            }
            if page_token:
                params["page_token"] = page_token

            data = self._req("GET", f"{self.cfg.data_base}/v2/stocks/bars", params=params) or {}
            page_bars = data.get("bars") or {}
            if isinstance(page_bars, dict):
                for sym, arr in page_bars.items():
                    key = str(sym).upper()
                    if key in out and isinstance(arr, list):
                        out[key].extend(arr)
                        if int(limit) > 0 and len(out[key]) > int(limit):
                            # Keep the same stable timestamp ordering and raw
                            # duplicates as the final result, but discard older
                            # rows after each page. Canonicalization/revision
                            # handling remains in the existing BarsCache path.
                            out[key].sort(key=lambda row: str(row.get("t") or row.get("timestamp") or ""))
                            out[key] = out[key][-int(limit):]

            if all(len(out.get(sym, [])) >= int(limit) for sym in wanted):
                break

            page_token = data.get("next_page_token")
            if not page_token:
                break

        for sym in wanted:
            arr = out.get(sym, [])
            arr = sorted(arr, key=lambda x: str(x.get("t") or x.get("timestamp") or ""))
            if limit > 0 and len(arr) > limit:
                arr = arr[-int(limit):]
            out[sym] = arr
        return out

    def submit_notional_order(
        self,
        symbol: str,
        side: str,
        notional: float,
        *,
        tif: str = "gtc",
        order_type: str = "market",
        client_order_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "time_in_force": tif,
            "notional": f"{float(notional):.2f}",
        }
        if client_order_id:
            body["client_order_id"] = str(client_order_id)
        return self._req("POST", f"{self.cfg.trading_base}/v2/orders", json_body=body)

    def crypto_quotes_latest(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        if not symbols:
            return {}
        data = self._req(
            "GET",
            f"{self.cfg.data_base}/v1beta3/crypto/us/latest/quotes",
            params={"symbols": ",".join(symbols)},
        )
        quotes = (data or {}).get("quotes") or {}
        return quotes if isinstance(quotes, dict) else {}

    def crypto_latest_bars(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        if not symbols:
            return {}
        data = self._req(
            "GET",
            f"{self.cfg.data_base}/v1beta3/crypto/us/latest/bars",
            params={"symbols": ",".join(symbols)},
        )
        bars = (data or {}).get("bars") or {}
        return bars if isinstance(bars, dict) else {}

    def crypto_bars(
        self,
        symbols: List[str],
        timeframe: str,
        limit: int,
        start_iso: str,
        end_iso: str,
    ) -> Dict[str, List[Dict[str, Any]]]:
        if not symbols:
            return {}
        wanted = [s.upper() for s in symbols]
        out: Dict[str, List[Dict[str, Any]]] = {s: [] for s in wanted}
        page_token: Optional[str] = None
        page_limit = min(10000, max(1000, int(limit) * max(1, len(wanted))))
        for _ in range(30):
            params: Dict[str, Any] = {
                "symbols": ",".join(wanted),
                "timeframe": timeframe,
                "limit": page_limit,
                "start": start_iso,
                "end": end_iso,
                "sort": "desc",
            }
            if page_token:
                params["page_token"] = page_token
            data = self._req("GET", f"{self.cfg.data_base}/v1beta3/crypto/us/bars", params=params) or {}
            page_bars = data.get("bars") or {}
            if isinstance(page_bars, dict):
                for sym, arr in page_bars.items():
                    key = str(sym).upper()
                    if key in out and isinstance(arr, list):
                        out[key].extend(arr)
                        if int(limit) > 0 and len(out[key]) > int(limit):
                            # Match the old final sort/slice without retaining
                            # every downloaded page while other symbols fill.
                            out[key].sort(key=lambda row: str(row.get("t") or row.get("timestamp") or ""))
                            out[key] = out[key][-int(limit):]
            if all(len(out.get(sym, [])) >= int(limit) for sym in wanted):
                break
            page_token = data.get("next_page_token")
            if not page_token:
                break
        for sym in wanted:
            arr = sorted(out.get(sym, []), key=lambda x: str(x.get("t") or x.get("timestamp") or ""))
            if limit > 0 and len(arr) > limit:
                arr = arr[-int(limit):]
            out[sym] = arr
        return out


# ----------------------------
# Indicators
# ----------------------------
def sma(values: List[float], n: int) -> Optional[float]:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def crossover_signal(closes: List[float], fast: int, slow: int) -> int:
    if len(closes) < slow + 2:
        return 0
    f1 = sma(closes[:-1], fast)
    s1 = sma(closes[:-1], slow)
    f2 = sma(closes, fast)
    s2 = sma(closes, slow)
    if f1 is None or s1 is None or f2 is None or s2 is None:
        return 0
    if f1 <= s1 and f2 > s2:
        return 1
    if f1 >= s1 and f2 < s2:
        return -1
    return 0


def trend_state(closes: List[float], fast: int, slow: int) -> Optional[int]:
    if len(closes) < slow:
        return None
    f = sma(closes, fast)
    s = sma(closes, slow)
    if f is None or s is None:
        return None
    if f > s:
        return 1
    if f < s:
        return -1
    return 0


def pct_change(a: float, b: float) -> float:
    if a == 0:
        return 0.0
    return (b - a) / a


def slope_of_sma(closes: List[float], n: int, lookback: int = 3) -> Optional[float]:
    if len(closes) < n + lookback:
        return None
    now = sma(closes, n)
    prev = sma(closes[:-lookback], n)
    if now is None or prev is None:
        return None
    return now - prev


def momentum_score(closes: List[float], mom_n: int = 6) -> Optional[float]:
    if len(closes) < mom_n + 1:
        return None
    a = closes[-(mom_n + 1)]
    b = closes[-1]
    return pct_change(a, b)


def slope_pct_of_sma(closes: List[float], n: int, lookback: int = 3) -> Optional[float]:
    if len(closes) < n + lookback:
        return None
    now = sma(closes, n)
    prev = sma(closes[:-lookback], n)
    if now is None or prev is None or prev == 0:
        return None
    return pct_change(prev, now)


def scalp_signal(
    closes: List[float],
    live_price: Optional[float],
    fast: int,
    slow: int,
    mom_n: int,
    min_mom_pct: float,
    min_move_pct: float,
    min_slope_pct: float,
) -> Tuple[int, Dict[str, Any]]:
    debug: Dict[str, Any] = {}
    if len(closes) < max(slow + 2, mom_n + 2):
        return 0, debug

    f = sma(closes, fast)
    sl = sma(closes, slow)
    mom = momentum_score(closes, mom_n)
    slope_pct = slope_pct_of_sma(closes, fast, lookback=3)
    last_move = pct_change(closes[-2], closes[-1]) if len(closes) >= 2 else 0.0
    micro = pct_change(closes[-1], float(live_price)) if live_price and closes[-1] else 0.0

    debug.update({
        "fast_sma": None if f is None else round(f, 6),
        "slow_sma": None if sl is None else round(sl, 6),
        "mom": None if mom is None else round(mom, 6),
        "slope_pct": None if slope_pct is None else round(slope_pct, 6),
        "last_move_pct": round(last_move, 6),
        "micro_move_pct": round(micro, 6),
    })

    if f is None or sl is None or mom is None or slope_pct is None:
        return 0, debug

    long_votes = 0
    short_votes = 0
    long_votes += 1 if f > sl else 0
    short_votes += 1 if f < sl else 0
    long_votes += 1 if mom >= abs(min_mom_pct) else 0
    short_votes += 1 if mom <= -abs(min_mom_pct) else 0
    long_votes += 1 if slope_pct >= abs(min_slope_pct) else 0
    short_votes += 1 if slope_pct <= -abs(min_slope_pct) else 0
    long_votes += 1 if (last_move >= abs(min_move_pct) or micro >= abs(min_move_pct)) else 0
    short_votes += 1 if (last_move <= -abs(min_move_pct) or micro <= -abs(min_move_pct)) else 0

    debug["long_votes"] = long_votes
    debug["short_votes"] = short_votes

    # Require trend alignment plus at least two supporting momentum votes.
    if f > sl and long_votes >= 3:
        return 1, debug
    if f < sl and short_votes >= 3:
        return -1, debug
    return 0, debug


def mean_reversion_signal(closes: List[float], live_price: Optional[float], lookback: int = 30) -> Tuple[int, Dict[str, Any]]:
    """Neutral-regime mean-reversion setup with reversal confirmation.

    Long-only entry waits for an oversold deviation *and* a positive turn; the
    negative signal is used only as an exit bias for an existing long.
    """
    dbg: Dict[str, Any] = {}
    vals = [float(x) for x in closes[-max(12, lookback):] if x and float(x) > 0]
    if len(vals) < 12:
        return 0, dbg
    mean = sum(vals) / len(vals)
    var = sum((x-mean)**2 for x in vals) / max(1, len(vals)-1)
    sd = math.sqrt(max(0.0, var))
    px = float(live_price or vals[-1])
    z = (px-mean)/sd if sd > 1e-12 else 0.0
    last = pct_change(vals[-2], vals[-1]) if len(vals) >= 2 else 0.0
    prev = pct_change(vals[-3], vals[-2]) if len(vals) >= 3 else 0.0
    dbg.update({"meanrev_z": round(z,3), "meanrev_mean": round(mean,6), "meanrev_sd": round(sd,6), "meanrev_last": round(last,6)})
    if z <= -1.10 and last > 0 and (prev <= 0 or last > prev):
        return 1, dbg
    if z >= 0.85 and last < 0:
        return -1, dbg
    return 0, dbg


def crypto_estimated_roundtrip_cost_bps(spread_bps: float, taker_fee_bps: float) -> float:
    """Conservative market-order round-trip estimate: buy+sell taker fees plus one full spread."""
    return max(0.0, float(spread_bps)) + 2.0 * max(0.0, float(taker_fee_bps))


def crypto_long_confirmations(
    closes: List[float],
    live_price: Optional[float],
    fast: int,
    slow: int,
    mom_n: int,
    min_mom_pct: float,
    min_move_pct: float,
    min_slope_pct: float,
    required: int,
) -> int:
    """Count consecutive bullish scalp states across distinct 1-minute bar snapshots."""
    need = max(1, int(required))
    count = 0
    for offset in range(need):
        end = len(closes) - offset
        if end <= 0:
            break
        subset = closes[:end]
        lp = live_price if offset == 0 else subset[-1]
        sig, _ = scalp_signal(
            subset, lp, fast, slow, mom_n,
            min_mom_pct, min_move_pct, min_slope_pct,
        )
        if sig <= 0:
            break
        count += 1
    return count


# ----------------------------
# Helpers
# ----------------------------
def _dedupe_symbols(syms: List[Any]) -> List[str]:
    deduped: List[str] = []
    seen = set()
    for raw in syms:
        s = str(raw).strip().upper()
        if s and s not in seen:
            seen.add(s)
            deduped.append(s)
    return deduped


def symbol_universe(control: Dict[str, Any]) -> List[str]:
    syms = control.get("symbols") or []
    return _dedupe_symbols(list(syms))


def crypto_universe(control: Dict[str, Any]) -> List[str]:
    syms = control.get("crypto_symbols") or []
    return _dedupe_symbols(list(syms))


def symbol_key(symbol: str) -> str:
    return str(symbol or "").strip().upper().replace("/", "")


def position_for_symbol(positions_map: Dict[str, Dict[str, Any]], sym: str) -> Optional[Dict[str, Any]]:
    exact = positions_map.get(sym.upper())
    if exact:
        return exact
    target = symbol_key(sym)
    for psym, pos in positions_map.items():
        if symbol_key(psym) == target:
            return pos
    return None


def positions_to_map(positions: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for p in positions or []:
        sym = str(p.get("symbol", "")).upper()
        if sym:
            out[sym] = p
    return out


def calc_day_pnl_usd(acct: Dict[str, Any]) -> float:
    try:
        eq = float(acct.get("equity", 0) or 0)
        le = float(acct.get("last_equity", 0) or 0)
        return eq - le - float(acct.get("day_net_flow_usd", 0))
    except Exception:
        return 0.0


def summarize_profit_windows(history: Dict[str, Any], acct: Dict[str, Any]) -> Dict[str, Any]:
    """Build a compact account P/L summary for the dashboard.

    Uses Alpaca's authoritative portfolio-history P/L series for rolling 3/7-day
    windows and the account's current equity-vs-last_equity for today's figure.
    The result intentionally represents the whole Alpaca account, including
    unrealized P/L on open positions.
    """
    today_usd = calc_day_pnl_usd(acct)
    try:
        last_equity = float(acct.get("last_equity", 0) or 0)
    except Exception:
        last_equity = 0.0
    today_pct = (today_usd / last_equity * 100.0) if last_equity > 0 else None

    result: Dict[str, Any] = {
        "today_usd": round(today_usd, 2) if acct.get("day_flow_verified", True) else None,
        "today_pct": round(today_pct, 3) if today_pct is not None and acct.get("day_flow_verified", True) else None,
        "day_flow_verified": acct.get("day_flow_verified"),
        "days3_usd": None, "days3_pct": None,
        "days7_usd": None, "days7_pct": None,
        "includes_open_positions": True,
        "source": "Alpaca portfolio history",
        "updated_at": utc_now_iso(),
    }
    if not isinstance(history, dict):
        return result

    timestamps = history.get("timestamp") or []
    pnl = history.get("profit_loss") or []
    equity = history.get("equity") or []
    rows: List[Tuple[float, float, Optional[float]]] = []
    n = min(len(timestamps), len(pnl))
    for i in range(n):
        try:
            ts = float(timestamps[i])
            pv = float(pnl[i])
        except Exception:
            continue
        ev: Optional[float] = None
        if i < len(equity):
            try:
                ev = float(equity[i])
            except Exception:
                ev = None
        rows.append((ts, pv, ev))
    if len(rows) < 2:
        return result
    rows.sort(key=lambda x: x[0])
    end_ts, end_pnl, _ = rows[-1]

    def window(days: int) -> Tuple[Optional[float], Optional[float]]:
        target = end_ts - days * 86400.0
        base = rows[0]
        for row in rows:
            if row[0] <= target:
                base = row
            else:
                break
        delta = end_pnl - base[1]
        base_equity = base[2]
        pct = (delta / base_equity * 100.0) if base_equity and base_equity > 0 else None
        return round(delta, 2), (round(pct, 3) if pct is not None else None)

    d3, p3 = window(3)
    d7, p7 = window(7)
    result.update({"days3_usd": d3, "days3_pct": p3, "days7_usd": d7, "days7_pct": p7})
    return result


def json_safe_order(o: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(o)
    if "id" in out:
        out["id"] = str(out["id"])
    if isinstance(out.get("legs"), list):
        out["legs"] = [json_safe_order(x) for x in out["legs"] if isinstance(x, dict)]
    return out


def flatten_orders(orders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    def walk(o: Dict[str, Any]) -> None:
        out.append(o)
        for leg in o.get("legs") or []:
            if isinstance(leg, dict):
                walk(leg)
    for order in orders or []:
        if isinstance(order, dict):
            walk(order)
    return out


def cancel_open_orders_for_symbol(api: "AlpacaRest", orders: List[Dict[str, Any]], sym: str) -> int:
    open_statuses = {"new", "accepted", "pending_new", "partially_filled", "held", "replaced", "pending_replace"}
    n = 0
    for o in flatten_orders(orders):
        if symbol_key(str(o.get("symbol", ""))) != symbol_key(sym):
            continue
        if str(o.get("status", "")).lower() not in open_statuses:
            continue
        oid = str(o.get("id") or "").strip()
        if not oid:
            continue
        try:
            api.cancel_order(oid)
            n += 1
        except Exception:
            pass
    if n:
        time.sleep(0.12)
    return n


def load_trade_plans() -> Dict[str, Dict[str, Any]]:
    raw = safe_read_json(TRADE_PLANS_PATH, {})
    return raw if isinstance(raw, dict) else {}


def save_trade_plans(plans: Dict[str, Dict[str, Any]]) -> None:
    safe_write_json(TRADE_PLANS_PATH, plans)


def trade_plan_key(market: str, symbol: str) -> str:
    return f"{str(market).upper()}:{str(symbol).upper()}"


def intelligence_with_plan(intel: Dict[str, Any], plan: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(intel or {})
    if not isinstance(plan, dict):
        return out
    out.update({
        "probability_up": plan.get("probability_up"),
        "probability_tp_before_sl": plan.get("probability_tp_before_sl"),
        "expected_value_bps": plan.get("expected_value_bps"),
        "take_profit_pct": plan.get("take_profit_pct"),
        "stop_loss_pct": plan.get("stop_loss_pct"),
        "estimated_cost_bps": plan.get("estimated_cost_bps"),
    })
    out["reason"] = str(out.get("reason", "")) + (
        f" plan_ev={plan.get('expected_value_bps')}bps p={plan.get('probability_up_pct')}%"
    )
    return out


def intelligence_from_status(st: Dict[str, Any]) -> Dict[str, Any]:
    dbg = st.get("debug") if isinstance(st.get("debug"), dict) else {}
    p_pct = dbg.get("prob_up_pct")
    try:
        p_raw = float(p_pct) / 100.0 if p_pct is not None else None
    except Exception:
        p_raw = None
    return {
        "score": dbg.get("intel_score"),
        "technical": dbg.get("technical_score"),
        "mtf": dbg.get("mtf_score"),
        "relative": dbg.get("relative_strength"),
        "news": dbg.get("news_score"),
        "regime": dbg.get("regime_score"),
        "global_risk": dbg.get("global_risk"),
        "reason": dbg.get("intel_reason") or dbg.get("profit_plan_reason") or "periodic_snapshot",
        "probability_up": p_raw,
        "probability_tp_before_sl": (float(dbg.get("p_tp_before_sl_pct")) / 100.0
                                      if dbg.get("p_tp_before_sl_pct") is not None else None),
        "expected_value_bps": dbg.get("ev_bps"),
        "take_profit_pct": dbg.get("active_tp_pct", dbg.get("dynamic_tp_pct")),
        "stop_loss_pct": dbg.get("active_sl_pct", dbg.get("dynamic_sl_pct")),
        "estimated_cost_bps": dbg.get("estimated_rt_cost_bps"),
        "bot_version": runtime_bot_version(),
        "event_type": "SNAPSHOT",
        "position_qty": st.get("pos_qty"),
        "avg_entry": st.get("avg_entry"),
        "held_sec": dbg.get("held_sec"),
        "peak_price": dbg.get("peak_price"),
        "spread_bps": dbg.get("spread_bps"),
        "quote_age_sec": dbg.get("quote_age_sec"),
        "context_json": {"strategy": dbg.get("effective_strategy"), "router": dbg.get("router"),
                         "forecast_horizon_min": dbg.get("forecast_horizon_min"),
                         "probability_model": dbg.get("probability_model"),
                         "target_probability_validated": dbg.get("target_probability_validated"),
                         "quote_feed": dbg.get("research_quote_feed"), "bar_timeframe": dbg.get("research_bar_timeframe"),
                         "bar_feed": dbg.get("research_bar_feed"),
                         "configured_hold_limit_sec": dbg.get("configured_hold_limit_sec"),
                         "trail_activate_pct": dbg.get("research_trail_activate_pct"),
                         "trail_stop_pct": dbg.get("research_trail_stop_pct"),
                         "plan_source": dbg.get("research_plan_source"),
                         "quote_time": st.get("quote_time"),
                         "sector_confirmation": dbg.get("sector_confirmation"), "debug": dbg,
                         "bid": st.get("bid"), "ask": st.get("ask"), "action": st.get("action")},
    }


def crypto_entry_journal_record(intel, st, plan, response, client_order_id, quote_at_submit):
    """Preserve actual pre-submission evidence; a broker response is not a fill."""
    row = intelligence_with_plan(intel, plan)
    snapshot = intelligence_from_status(st)
    previous_context = row.get("context_json")
    context = dict(previous_context) if isinstance(previous_context, dict) else {}
    context.update(snapshot["context_json"])
    context["debug"] = dict(context.get("debug") or {})
    context["debug"]["quote_age_sec"] = quote_at_submit.get("age_sec")
    context["debug"]["quote_fresh"] = quote_at_submit.get("fresh")
    context["plan"] = dict(plan)
    # Geometry must be the submitted plan, not a later runtime default.
    context["trail_activate_pct"] = plan.get("trailing_activate_pct")
    context["trail_stop_pct"] = plan.get("trailing_stop_pct")
    context["forecast_horizon_min"] = plan.get("horizon_min")
    broker = response if isinstance(response, dict) else {}
    context["broker_submission"] = {key: broker.get(key) for key in (
        "status", "submitted_at", "filled_at", "filled_qty", "filled_avg_price")}
    row.update({
        "bot_version": runtime_bot_version(),
        "event_type": "ENTRY",
        "client_order_id": client_order_id,
        "order_id": broker.get("id"),
        "position_qty": st.get("pos_qty"),
        "spread_bps": snapshot.get("spread_bps"),
        "quote_age_sec": quote_at_submit.get("age_sec"),
        "context_json": context,
    })
    return row


def maybe_handle_test_orders(api, control, notes):
    # Legacy requests were persistent and could be executed repeatedly.
    # New dashboard test buttons validate only, without any broker order.
    if any(isinstance(control.get(k), dict) and control[k].get("go") for k in ("test_buy", "test_sell_all")):
        notes.append("Legacy test order ignored; use read-only dashboard order check.")


def chunk(lst: List[str], n: int) -> List[List[str]]:
    return [lst[i : i + n] for i in range(0, len(lst), n)]


def has_open_order_for_symbol(orders: List[Dict[str, Any]], sym: str) -> bool:
    sym = sym.upper()
    open_statuses = {"new", "accepted", "pending_new", "partially_filled", "held", "replaced", "pending_replace"}
    for o in flatten_orders(orders or []):
        try:
            if symbol_key(str(o.get("symbol", ""))) != symbol_key(sym):
                continue
            st = str(o.get("status", "")).lower()
            if st in open_statuses:
                return True
        except Exception:
            continue
    return False


def has_open_sell_order_for_symbol(orders: List[Dict[str, Any]], sym: str) -> bool:
    open_statuses = {"new", "accepted", "pending_new", "partially_filled", "held", "replaced", "pending_replace"}
    for o in flatten_orders(orders or []):
        try:
            if symbol_key(str(o.get("symbol", ""))) != symbol_key(sym):
                continue
            if str(o.get("side", "")).lower() != "sell":
                continue
            if str(o.get("status", "")).lower() in open_statuses:
                return True
        except Exception:
            continue
    return False



def recent_filled_stop_count(orders: List[Dict[str, Any]], symbol: str, window_sec: int) -> int:
    """Count recent filled broker stop exits, including nested bracket legs."""
    want = symbol_key(symbol)
    now = utc_now()
    count = 0
    for o in flatten_orders(orders or []):
        try:
            if symbol_key(str(o.get("symbol") or "")) != want:
                continue
            if str(o.get("side") or "").lower() != "sell":
                continue
            if str(o.get("type") or o.get("order_type") or "").lower() not in {"stop", "stop_limit"}:
                continue
            if str(o.get("status") or "").lower() != "filled":
                continue
            dt = parse_any_ts(o.get("filled_at") or o.get("updated_at"))
            if dt is not None and (now - dt).total_seconds() <= max(1, int(window_sec)):
                count += 1
        except Exception:
            continue
    return count


def recent_group_stop_count(orders: List[Dict[str, Any]], group: str, window_sec: int) -> int:
    """Count recent filled broker stop exits across a market group."""
    now = utc_now()
    count = 0
    for o in flatten_orders(orders or []):
        try:
            sym = str(o.get("symbol") or "").upper()
            if not sym or "/" in sym or group_for_symbol(sym) != group:
                continue
            if str(o.get("side") or "").lower() != "sell":
                continue
            if str(o.get("type") or o.get("order_type") or "").lower() not in {"stop", "stop_limit"}:
                continue
            if str(o.get("status") or "").lower() != "filled":
                continue
            dt = parse_any_ts(o.get("filled_at") or o.get("updated_at"))
            if dt is not None and (now - dt).total_seconds() <= max(1, int(window_sec)):
                count += 1
        except Exception:
            continue
    return count

# ----------------------------
# Data cache
# ----------------------------
def normalized_signal_context(closes, fast_sma, slow_sma, mom_n):
    """Score inputs in dimensionless returns; no signal or threshold changes."""
    f = sma(closes, fast_sma)
    s = sma(closes, slow_sma)
    mom = momentum_score(closes, mom_n)
    slope = slope_pct_of_sma(closes, fast_sma, lookback=3)
    last = pct_change(closes[-2], closes[-1]) if len(closes) >= 2 else None
    return {k: None if v is None else round(v, 6) for k, v in {
        "fast_sma": f, "slow_sma": s, "mom": mom, "slope_pct": slope, "last_move_pct": last,
    }.items()}


def stock_signal_for_strategy(effective_strategy, closes, price, fast_sma, slow_sma,
                              hype_mom_n, min_mom_pct, min_move_pct, min_slope_pct, min_abs_slope):
    """Pure signal calculation shared by opportunity ranking and execution."""
    debug = {}
    sig = 0
    if effective_strategy == "cross":
        sig = crossover_signal(closes, fast_sma, slow_sma)
        debug.update(normalized_signal_context(closes, fast_sma, slow_sma, hype_mom_n))
    elif effective_strategy == "trend":
        tsig = trend_state(closes, fast_sma, slow_sma)
        sig = int(tsig or 0)
        debug.update(normalized_signal_context(closes, fast_sma, slow_sma, hype_mom_n))
    elif effective_strategy == "meanrev":
        sig, dbg = mean_reversion_signal(closes, price)
        debug.update(dbg)
    elif effective_strategy == "scalp":
        sig, dbg = scalp_signal(
            closes, price, fast_sma, slow_sma, hype_mom_n,
            min_mom_pct, min_move_pct, min_slope_pct,
        )
        debug.update(dbg)
    else:  # event/hype route
        tsig = trend_state(closes, fast_sma, slow_sma)
        mom = momentum_score(closes, hype_mom_n)
        slp = slope_of_sma(closes, fast_sma, lookback=3)
        debug["mom"] = None if mom is None else round(mom, 6)
        debug["slope_fast_sma"] = None if slp is None else round(slp, 6)
        # Keep the configured absolute-price Hype signal gate unchanged;
        # pass a dimensionless slope to the shared intelligence score.
        _slope_pct = slope_pct_of_sma(closes, fast_sma, lookback=3)
        debug["slope_pct"] = None if _slope_pct is None else round(_slope_pct, 6)
        base = int(tsig or 0)
        last_move = pct_change(closes[-2], closes[-1]) if len(closes) >= 2 else 0.0
        debug["last_move_pct"] = round(last_move, 6)
        if base > 0 and mom is not None and mom >= abs(min_mom_pct) and slp is not None and slp >= abs(min_abs_slope) and last_move >= abs(min_move_pct):
            sig = 1
        elif base < 0 and mom is not None and mom <= -abs(min_mom_pct) and slp is not None and slp <= -abs(min_abs_slope) and last_move <= -abs(min_move_pct):
            sig = -1

    return sig, debug


class BarsCache:
    def __init__(self) -> None:
        self.data: Dict[str, List[Dict[str, Any]]] = {}
        self.last_refresh_ts: Dict[str, float] = {}
        # Read-only chart views point at these same bounded lists. Do not copy
        # every symbol's price history into a second in-memory collector.
        self._chart_snapshots: Dict[str, Tuple[str, List[Dict[str, Any]]]] = {}

    def get_bars(self, symbol: str) -> List[Dict[str, Any]]:
        return list(self.data.get(symbol.upper()) or [])

    def retain(self, symbols) -> None:
        """Rotating discovery names must not leave an ever-growing RAM cache."""
        keep = {str(symbol).upper() for symbol in symbols}
        for symbol in list(self.data):
            if symbol not in keep:
                self.data.pop(symbol, None)
                self.last_refresh_ts.pop(symbol, None)
                self._chart_snapshots.pop(symbol, None)

    def get_closes(self, symbol: str) -> List[float]:
        bars = self.data.get(symbol.upper()) or []
        closes: List[float] = []
        for b in bars:
            c = b.get("c")
            if c is None:
                continue
            try:
                closes.append(float(c))
            except Exception:
                continue
        return closes

    def needs_refresh(self, symbol: str, min_interval_sec: int) -> bool:
        last_ts = self.last_refresh_ts.get(symbol.upper(), 0.0)
        return (time.time() - last_ts) >= max(1, min_interval_sec)

    def _publish_chart(self, sym, rows, *, timeframe, feed, previous=None, replace=False):
        source = str(feed or '').strip().lower()
        minute = str(timeframe or '').strip().lower() in {'1min', '1m', '1t'}
        known = self._chart_snapshots.get(sym)
        # Never relabel mixed timeframes/feeds as minute IEX data. A new full
        # backfill restores chart provenance after an unknown/mixed merge.
        if not minute or source not in {'iex', 'sip', 'crypto'} or (
                not replace and previous and (not known or known[0] != source or known[1] is not previous)):
            self._chart_snapshots.pop(sym, None)
            return
        if sym not in self._chart_snapshots and len(self._chart_snapshots) >= 128:
            self._chart_snapshots.pop(next(iter(self._chart_snapshots)))
        self._chart_snapshots[sym] = (source, rows)

    def chart_snapshot(self, symbol: str) -> Dict[str, Any]:
        """Copy only the requested symbol; provenance and rows are one snapshot."""
        snapshot = self._chart_snapshots.get(str(symbol).upper())
        if not snapshot:
            return {}
        feed, rows = snapshot
        return {'source': 'alpaca_' + feed + '_bot_cache', 'feed': feed,
                'interval': '1m', 'complete_history': False,
                'bars': [dict(row) for row in rows[-600:]]}

    def audit_bars(self, symbol: str, feed: str) -> List[Dict[str, Any]]:
        """Return only a known, homogeneous minute series for durable evidence."""
        snap = self._chart_snapshots.get(str(symbol).upper())
        if not snap or snap[0] != feed or feed not in {'iex', 'sip', 'crypto'}:
            return []
        return list(snap[1])

    def research_bar_feed(self, symbol: str):
        snap = self._chart_snapshots.get(str(symbol).upper())
        return snap[0] if snap else None

    def research_bars(self, symbol: str, max_rows=70) -> List[Dict[str, Any]]:
        # Only minute crypto data with established cache provenance.
        snap=self._chart_snapshots.get(str(symbol).upper())
        if not snap or snap[0]!='crypto':
            return []
        return [dict(row) for row in snap[1][-max_rows:]]

    def merge(self, symbol: str, incoming: List[Dict[str, Any]], limit: int,
              *, timeframe=None, feed=None) -> None:
        sym = symbol.upper()
        current = self.data.get(sym) or []
        self.data[sym] = canonical_bars(current + list(incoming or []), limit)
        self._publish_chart(sym, self.data[sym], timeframe=timeframe, feed=feed, previous=current)
        self.last_refresh_ts[sym] = time.time()

    def replace(self, symbol: str, incoming: List[Dict[str, Any]], limit: int,
                *, timeframe=None, feed=None) -> None:
        sym = symbol.upper()
        self.data[sym] = canonical_bars(incoming, limit)
        self._publish_chart(sym, self.data[sym], timeframe=timeframe, feed=feed, replace=True)
        self.last_refresh_ts[sym] = time.time()


# ----------------------------
# Main
# ----------------------------
def main() -> None:
    instance_socket = acquire_single_instance_socket()
    cfg = load_cfg()
    paper_only_mode = to_bool_env(_env_value("TRADINGBOT_PAPER_ONLY", default="true"), True)
    if paper_only_mode and not cfg.paper:
        safe_write_json(
            STATUS_PATH,
            {
                "paper": False, "auth_ok": False, "engine_state": "PAPER_ONLY_BLOCK",
                "armed": False, "paused": True, "kill": True, "last_update": utc_now_iso(),
                "day_pnl_usd": 0, "notes": "V4.12 is locked to Alpaca PAPER trading. Live trading is blocked.",
                "symbols": {}, "orders": [],
            },
        )
        raise RuntimeError("PAPER_ONLY_BLOCK: set ALPACA_PAPER=true; V4.12 refuses live trading")
    ai_stock_enabled = ai_pilot_enabled(to_bool_env(_env_value("TRADINGBOT_PAPER_AI_STOCK_PILOT", default="false"), False),cfg.paper,cfg.trading_base)
    ai_entry_mode = stock_entry_mode(_env_value("TRADINGBOT_PAPER_STOCK_ENTRY_MODE", default="guarded"),
                                     ai_stock_enabled,cfg.paper,cfg.trading_base)
    ai_stock = PaperStockPilot(STATE_DIR,ai_stock_enabled,entry_mode=ai_entry_mode)
    print("PAPER_AI_STOCK_PILOT " + json.dumps(ai_stock.status(time.time())),flush=True)
    api = AlpacaRest(cfg)
    try:
        cfg.stock_feed = api.resolve_stock_feed()
    except Exception:
        if str(cfg.stock_feed).lower() in {"auto", "best", ""}:
            cfg.stock_feed = "iex"

    print(f"{utc_now_iso()} | INFO | Starter bot. PAPER={cfg.paper} TRADING_URL={cfg.trading_base} FEED={cfg.stock_feed}")
    print(f"{utc_now_iso()} | INFO | HERE={HERE}")
    print(f"{utc_now_iso()} | INFO | CONTROL_PATH={CONTROL_PATH}")

    ensure_control_file()
    try:
        acct = api.account()
        print(f"{utc_now_iso()} | INFO | Account OK: status={acct.get('status')} equity={acct.get('equity')}")
    except AlpacaAuthError as e:
        control = safe_read_json(CONTROL_PATH, {})
        strategy = str(control.get("strategy_mode", "scalp")) if isinstance(control, dict) else "scalp"
        msg = str(e)
        print(f"{utc_now_iso()} | ERROR | {msg}")
        safe_write_json(
            STATUS_PATH,
            {
                "paper": cfg.paper,
                "auth_ok": False,
                "engine_state": "AUTH_ERROR",
                "armed": False,
                "paused": True,
                "kill": False,
                "extended_hours": False,
                "test_mode": False,
                "strategy_mode": strategy,
                "last_update": utc_now_iso(),
                "day_pnl_usd": 0,
                "notes": msg,
                "symbols": {},
                "orders": [],
            },
        )
        return
    except Exception as e:
        acct = {}
        print(f"{utc_now_iso()} | WARNING | Initial account check failed: {e}")


    if not os.path.exists(STATUS_PATH):
        safe_write_json(
            STATUS_PATH,
            {
                "paper": cfg.paper,
                "auth_ok": True,
                "engine_state": "STARTING",
                "armed": False,
                "paused": True,
                "kill": False,
                "extended_hours": False,
                "test_mode": False,
                "strategy_mode": "scalp",
                "last_update": utc_now_iso(),
                "day_pnl_usd": 0,
                "notes": "",
                "symbols": {},
                "orders": [],
            },
        )

    last_trade_ts: Dict[str, float] = {}
    position_peak_price: Dict[str, float] = {}
    position_seen_ts: Dict[str, float] = {}
    bars_cache = BarsCache()
    crypto_bars_cache = BarsCache()
    stock_quote_rest = FlatQuoteFallback()
    crypto_quote_rest = FlatQuoteFallback()
    from market_learning import MarketLearning
    market_learning = MarketLearning(time.time(),state_dir=STATE_DIR)
    last_market_learning = -1e10
    last_crypto_outcomes_submit = -1e10
    last_crypto_audit_submit = -1e10
    last_crypto_context_update = -1e10
    last_research_cache_submit = -1e10

    cached_clock: Dict[str, Any] = {"value": None, "ts": 0.0}
    cached_account: Dict[str, Any] = {"value": acct if isinstance(acct, dict) else {}, "ts": time.time() if acct else 0.0}
    cached_positions: Dict[str, Any] = {"value": [], "ts": 0.0}
    cached_orders: Dict[str, Any] = {"value": [], "ts": 0.0}
    cached_open_orders: Dict[str, Any] = {"value": [], "ts": 0.0}
    cached_profit_history: Dict[str, Any] = {"value": {}, "ts": 0.0}
    cached_corporate_actions: Dict[str, Any] = {"value": {}, "ts": 0.0, "covered_symbols": []}

    # Intelligence + research-edge profit engine run behind the existing simple dashboard.
    # Intelligence scores context; ProfitEngine converts it into cost/volatility/EV-aware plans.
    initial_control = ensure_control_file()
    intelligence = IntelligenceEngine(
        api, cfg, STATE_DIR, symbol_universe(initial_control), crypto_universe(initial_control)
    )
    intelligence.chart_stock_bars = bars_cache.chart_snapshot
    intelligence.chart_crypto_bars = crypto_bars_cache.chart_snapshot
    profit_engine = ProfitEngine(STATE_DIR)
    adaptive_router = AdaptiveRouter(intelligence)
    v7_policy = V7PolicyCoordinator(intelligence,profit_engine,adaptive_router,ai_stock)
    shadow_lab = ShadowLab(STATE_DIR)
    trade_plans = load_trade_plans()
    execution_guard = ExecutionGuard(STATE_DIR)
    runtime_audit = RuntimeAudit(STATE_DIR)
    broker_history = BrokerHistory(STATE_DIR)
    broker_history.start(api, cfg)
    entry_confirmation = EntryConfirmation()
    soft_exit_since: Dict[str, Tuple[str, float]] = {}
    last_decision_snapshot_ts = 0.0
    last_heartbeat_ts = 0.0
    v7_decision_status = {'state':'STARTING','order_authority':False,'activation_ready':False}
    research = ResearchWorker(capacity=256)
    cycle_id = 0

    while True:
        loop_start = time.time()
        cycle_id += 1
        phase_start = time.monotonic()
        phases = {}
        def mark_phase(name):
            nonlocal phase_start
            now = time.monotonic()
            phases[name] = round(now - phase_start, 3)
            phase_start = now
        notes: List[str] = []

        try:
            control = ensure_control_file()
            if not isinstance(control, dict):
                control = {}

            paused = bool(control.get("paused", False))
            kill = bool(control.get("kill", False))
            armed = bool(control.get("armed", False))
            extended = bool(control.get("extended_hours", False))
            test_mode = bool(control.get("test_mode", True))
            market_mode = str(control.get("market_mode", "auto")).strip().lower()
            if market_mode not in ("auto", "stocks", "crypto"):
                market_mode = "auto"
            crypto_strategy_mode = str(control.get("crypto_strategy_mode", "scalp")).strip().lower()
            if crypto_strategy_mode not in ("scalp", "trend", "cross"):
                crypto_strategy_mode = "scalp"

            strategy_mode = str(control.get("strategy_mode", "cross")).strip().lower()
            if strategy_mode not in ("cross", "trend", "hype", "scalp"):
                strategy_mode = "scalp"

            fast_sma = int(control.get("fast_sma", 10))
            slow_sma = int(control.get("slow_sma", 30))
            fast_sma = max(2, fast_sma)
            slow_sma = max(fast_sma + 1, slow_sma)

            poll_sec = int(control.get("poll_sec", 5))
            poll_sec = max(1, poll_sec)

            # V4.11 Render usage guard. This never closes positions and never changes
            # the Render plan. It only reduces polling and blocks NEW entries when
            # bandwidth approaches the configured monthly cap.
            render_usage_guard_enabled = bool(control.get("render_usage_guard_enabled", True))
            render_usage = read_usage(os.path.join(STATE_DIR, "render_usage.json")) if render_usage_guard_enabled else {}
            render_usage_policy = str(render_usage.get("policy") or "UNMETERED").upper()
            _usage_rank = {"UNMETERED": 0, "NORMAL": 0, "WARN": 1, "SAVE": 2, "STRONG": 3, "HARD": 4, "OVER": 5}
            _block_at = str(control.get("render_usage_block_new_entries_at", "HARD") or "HARD").upper()
            if _block_at not in {"WARN", "SAVE", "STRONG", "HARD", "OVER"}:
                _block_at = "HARD"
            state_disk = disk_budget(STATE_DIR)
            usage_entry_blocked = (
                render_usage_guard_enabled
                and _usage_rank.get(render_usage_policy, 0) >= _usage_rank[_block_at]
            )
            # A conservative, adjustable throttling floor determined from
            # workspace-level Render usage. Re-evaluated after broker position
            # cache is refreshed: no crypto exposure -> far fewer API cycles.
            usage_poll_floor, usage_bar_floor = throttle_limits(render_usage_policy)
            poll_sec = max(poll_sec, usage_poll_floor)

            stock_qty = float(control.get("stock_qty", 1) or 1)

            cooldown_sec = int(control.get("cooldown_sec", 15))
            cooldown_sec = max(1, cooldown_sec)

            timeframe = str(control.get("timeframe", "1Min")).strip() or "1Min"
            limit = int(control.get("bars_limit", max(120, slow_sma + 10)))

            max_spread_usd = float(control.get("max_spread_usd", 0.10) or 0.0)
            quote_stale_sec = int(control.get("quote_stale_sec", 20))
            skip_if_open_order = bool(control.get("skip_if_open_order", True))

            hype_mom_n = int(control.get("hype_mom_n", 6))
            min_mom_pct = float(control.get("min_mom_pct", 0.002) or 0.0)
            min_move_pct = float(control.get("min_move_pct", 0.001) or 0.0)
            min_abs_slope = float(control.get("min_abs_slope", 0.02) or 0.0)
            min_slope_pct = float(control.get("min_slope_pct", 0.00015) or 0.0)

            take_profit_pct = max(0.0, float(control.get("take_profit_pct", 0.0040) or 0.0))
            stop_loss_pct = max(0.0, float(control.get("stop_loss_pct", 0.0030) or 0.0))
            trailing_activate_pct = max(0.0, float(control.get("trailing_activate_pct", 0.0020) or 0.0))
            trailing_stop_pct = max(0.0, float(control.get("trailing_stop_pct", 0.0025) or 0.0))
            max_hold_sec = max(0, int(control.get("max_hold_sec", 1800) or 0))
            max_positions = max(1, int(control.get("max_positions", 5) or 5))
            max_positions_per_group = max(1, int(control.get("max_positions_per_group", 2) or 2))
            max_spread_bps = max(0.0, float(control.get("max_spread_bps", 8.0) or 0.0))
            extended_limit_buffer_bps = max(0.0, float(control.get("extended_limit_buffer_bps", 5.0) or 0.0))

            crypto_notional_usd = max(1.0, float(control.get("crypto_notional_usd", 100.0) or 100.0))
            crypto_cooldown_sec = max(1, int(control.get("crypto_cooldown_sec", 30) or 30))
            crypto_max_spread_bps = max(0.0, float(control.get("crypto_max_spread_bps", 25.0) or 0.0))
            crypto_take_profit_pct = max(0.0, float(control.get("crypto_take_profit_pct", 0.0100) or 0.0))
            crypto_stop_loss_pct = max(0.0, float(control.get("crypto_stop_loss_pct", 0.0060) or 0.0))
            crypto_trailing_activate_pct = max(0.0, float(control.get("crypto_trailing_activate_pct", 0.0060) or 0.0))
            crypto_trailing_stop_pct = max(0.0, float(control.get("crypto_trailing_stop_pct", 0.0040) or 0.0))
            crypto_max_hold_sec = max(0, int(control.get("crypto_max_hold_sec", 2700) or 0))
            crypto_max_positions = max(1, int(control.get("crypto_max_positions", 3) or 3))
            crypto_taker_fee_bps = max(0.0, float(control.get("crypto_taker_fee_bps", 25.0) or 0.0))
            crypto_min_net_edge_bps = max(0.0, float(control.get("crypto_min_net_edge_bps", 20.0) or 0.0))
            crypto_entry_confirm_bars = max(1, int(control.get("crypto_entry_confirm_bars", 2) or 1))
            crypto_tier1_symbols = {
                symbol_key(str(x)) for x in (control.get("crypto_tier1_symbols") or ["BTC/USD", "ETH/USD", "SOL/USD"])
            }
            crypto_tier2_score_bonus = max(0.0, float(control.get("crypto_tier2_score_bonus", 7.0) or 0.0))
            crypto_tier2_ev_bonus_bps = max(0.0, float(control.get("crypto_tier2_ev_bonus_bps", 10.0) or 0.0))
            crypto_tier2_confirm_bonus = max(0, int(control.get("crypto_tier2_confirm_bonus", 1) or 0))
            crypto_tier2_notional_factor = max(0.10, min(1.0, float(control.get("crypto_tier2_notional_factor", 0.50) or 0.50)))
            stock_entry_min_progress_bps = max(0.0, float(control.get("stock_entry_min_progress_bps", 1.0) or 0.0))
            stock_group_loss_streak_count = max(1, int(control.get("stock_group_loss_streak_count", 3) or 3))
            soft_exit_consensus_min = max(1, int(control.get("soft_exit_consensus_min", 2) or 2))
            corporate_actions_enabled = bool(control.get("corporate_actions_enabled", True))
            corporate_action_lookahead_days = max(
                0, min(14, int(control.get("corporate_action_lookahead_days", 3) or 3))
            )

            intelligence_enabled = bool(control.get("intelligence_enabled", True))
            activity_profile = str(control.get("activity_profile", "active")).strip().lower()
            if activity_profile not in ("active", "balanced"):
                activity_profile = "active"
            intelligence_entry_score = float(control.get("intelligence_entry_score", 60 if activity_profile == "active" else 67) or 60)
            intelligence_exit_score = float(control.get("intelligence_exit_score", 38 if activity_profile == "active" else 42) or 38)

            profit_engine_enabled = bool(control.get("profit_engine_enabled", True))
            paper_edge_research = (cfg.paper is True and cfg.trading_base.rstrip("/") == "https://paper-api.alpaca.markets"
                                   and control.get("paper_edge_research", True) is True)
            broker_bracket_enabled = bool(control.get("broker_bracket_enabled", True))
            stock_slippage_bps = max(0.0, float(control.get("stock_slippage_bps", 2.5) or 0.0))
            crypto_slippage_bps = max(0.0, float(control.get("crypto_slippage_bps", 4.0) or 0.0))
            max_stock_notional_usd = max(1.0, float(control.get("max_stock_notional_usd", 5000.0) or 5000.0))
            max_crypto_notional_usd = max(1.0, float(control.get("max_crypto_notional_usd", 750.0) or 750.0))
            stock_max_position_pct_equity = max(0.001, float(control.get("stock_max_position_pct_equity", 0.02) or 0.02))
            crypto_max_position_pct_equity = max(0.001, float(control.get("crypto_max_position_pct_equity", 0.0075) or 0.0075))
            stock_risk_pct_equity = max(0.00005, float(control.get("stock_risk_pct_equity", 0.0005) or 0.0005))
            crypto_risk_pct_equity = max(0.00005, float(control.get("crypto_risk_pct_equity", 0.00035) or 0.00035))
            min_live_calibration_samples = max(0.0, float(control.get("min_live_calibration_samples", 50.0) or 0.0))
            allow_unvalidated_live = bool(control.get("allow_unvalidated_live", False))
            soft_exit_min_hold_sec = max(0, int(control.get("soft_exit_min_hold_sec", 90) or 0))
            soft_exit_confirm_sec = max(0, int(control.get("soft_exit_confirm_sec", 20) or 0))
            bracket_soft_exit_min_hold_sec = max(
                soft_exit_min_hold_sec, int(control.get("bracket_soft_exit_min_hold_sec", 300) or 300)
            )
            bracket_soft_exit_consensus_min = max(
                soft_exit_consensus_min, int(control.get("bracket_soft_exit_consensus_min", 3) or 3)
            )
            stock_entry_cutoff_min = max(0, int(control.get("stock_entry_cutoff_min", 15) or 0))
            stock_flatten_before_close_min = max(0, int(control.get("stock_flatten_before_close_min", 5) or 0))
            # Periodic SNAPSHOT rows are research telemetry only. Since trend is the
            # core strategy, one row per symbol every 5 minutes is enough and cuts
            # the journal growth about five-fold. Existing history is kept.
            decision_log_interval_sec = max(SNAPSHOT_MIN_INTERVAL_SEC, int(control.get("decision_log_interval_sec", SNAPSHOT_MIN_INTERVAL_SEC) or SNAPSHOT_MIN_INTERVAL_SEC))
            adaptive_router_enabled = bool(control.get("adaptive_router_enabled", True))
            dynamic_universe_enabled = bool(control.get("dynamic_universe_enabled", True))
            dynamic_universe_top_n = max(5, int(control.get("dynamic_universe_top_n", 18) or 18))
            sector_confirmation_enabled = bool(control.get("sector_confirmation_enabled", True))
            champion_challenger_enabled = bool(control.get("champion_challenger_enabled", True))
            shadow_log_interval_sec = max(30, int(control.get("shadow_log_interval_sec", 60) or 60))
            stock_loss_streak_window_sec = max(60, int(control.get("stock_loss_streak_window_sec", 1800) or 1800))
            stock_loss_streak_count = max(1, int(control.get("stock_loss_streak_count", 2) or 2))
            stock_loss_streak_cooldown_sec = max(60, int(control.get("stock_loss_streak_cooldown_sec", 1800) or 1800))
            entry_require_signal_reset = bool(control.get("entry_require_signal_reset", True))

            daily_loss_limit_usd = float(control.get("daily_loss_limit_usd", 0.0) or 0.0)
            daily_loss_limit_pct = max(0.0, float(control.get("daily_loss_limit_pct", 0.02) or 0.0))

            quotes_batch_size = int(control.get("quotes_batch_size", 200) or 200)
            quotes_batch_size = max(1, min(500, quotes_batch_size))

            bars_batch_size = int(control.get("bars_batch_size", 200) or 200)
            bars_batch_size = max(1, min(500, bars_batch_size))

            # Ytelsesforbedring:
            # bars trenger ikke refetches hvert sekund siden 1Min bars ikke endrer seg meningsfullt like ofte.
            refresh_bars_every_sec = int(control.get("refresh_bars_every_sec", max(10, min(60, timeframe_to_seconds(timeframe) // 2))))
            refresh_bars_every_sec = max(1, refresh_bars_every_sec)
            refresh_bars_every_sec = max(refresh_bars_every_sec, usage_bar_floor)

            core_stocks = symbol_universe(control)
            stocks, discovery_universe = expand_stock_universe(
                core_stocks, MARKET_DISCOVERY, paper=cfg.paper,
                enabled=control.get('market_discovery_enabled', True) is True,
                positions=cached_positions.get('value') or [],
                orders=cached_orders.get('value') or [], plans=trade_plans,
            )
            bars_cache.retain(stocks)
            crypto_symbols = crypto_universe(control)
            trade_stocks = market_mode in ("auto", "stocks")
            trade_crypto = market_mode in ("auto", "crypto")

            if armed and not kill:
                try:
                    maybe_handle_test_orders(api, control, notes)
                except Exception as e:
                    notes.append(f"Test-order handler feilet: {e}")

            # The dashboard is the writer of control.json. Never write this
            # loop's stale snapshot back: that used to undo a newly selected
            # strategy if the user clicked while a long cycle was running.
            # Konto/posisjoner/ordrer caches. Markedsdata kan fortsatt skannes hvert sekund,
            # men vi bruker ikke opp REST-kall på uforandret kontostatus.
            day_pnl = 0.0
            positions_map: Dict[str, Dict[str, Any]] = {}
            orders: List[Dict[str, Any]] = []
            stock_ok = False
            stock_research_target = {}
            mark_phase('control')
            now_api = time.time()

            future_map: Dict[Any, str] = {}
            if broker_history.reconcile_needed.is_set():
                broker_history.reconcile_needed.clear()
                cached_positions["ts"] = 0.0
                cached_orders["ts"] = 0.0
            with ThreadPoolExecutor(max_workers=5) as pool:
                if (now_api - cached_account["ts"]) >= 5.0:
                    future_map[pool.submit(api.account)] = "account"
                if (now_api - cached_positions["ts"]) >= 2.0:
                    future_map[pool.submit(api.positions)] = "positions"
                if (now_api - cached_orders["ts"]) >= 2.0:
                    future_map[pool.submit(api.get_orders, 500, "all", True)] = "orders"
                    future_map[pool.submit(api.get_orders, 500, "open", True)] = "open_orders"
                if (now_api - cached_clock["ts"]) >= 10.0:
                    future_map[pool.submit(api.clock)] = "clock"
                if (now_api - cached_profit_history["ts"]) >= 60.0:
                    future_map[pool.submit(api.portfolio_history, "7D", "1H")] = "profit_history"
                if corporate_actions_enabled and stocks and ((now_api - cached_corporate_actions["ts"]) >= 900.0
                        or (not set(stocks).issubset(set(cached_corporate_actions['covered_symbols']))
                            and (now_api - cached_corporate_actions['ts']) >= 60.0)):
                    cached_corporate_actions["ts"] = now_api  # Also throttle failed attempts.
                    _ca_start = eastern_now().date()
                    _ca_end = _ca_start + timedelta(days=corporate_action_lookahead_days)
                    _ca_types = [
                        "reverse_split", "forward_split", "unit_split", "spin_off",
                        "cash_merger", "stock_merger", "stock_and_cash_merger",
                        "redemption", "name_change", "worthless_removal",
                        "rights_distribution", "reorganization", "partial_call",
                    ]
                    future_map[
                        pool.submit(api.corporate_actions, stocks, _ca_start.isoformat(), _ca_end.isoformat(), _ca_types)
                    ] = "corporate_actions"

                results: Dict[str, Any] = {}
                for fut in as_completed(future_map):
                    name = future_map[fut]
                    try:
                        results[name] = fut.result()
                    except Exception as e:
                        notes.append(f"{name.title()} feilet: {e}")

            if isinstance(results.get("account"), dict):
                cached_account["value"] = results["account"]
                cached_account["ts"] = time.time()
            if isinstance(results.get("positions"), list):
                cached_positions["value"] = results["positions"]
                cached_positions["ts"] = time.time()
            elif "positions" in future_map.values():
                # Keep the last evidence, but never act on a failed fresh read.
                cached_positions["ts"] = 0.0
            if isinstance(results.get("open_orders"), list):
                cached_open_orders["value"] = results["open_orders"]
                cached_open_orders["ts"] = time.time()
            if isinstance(results.get("orders"), list):
                cached_orders["value"] = results["orders"]
                cached_orders["ts"] = time.time()
                if isinstance(results.get("open_orders"), list):
                    combined = {str(o.get("id")): o for o in cached_orders["value"]}
                    combined.update({str(o.get("id")): o for o in results["open_orders"]})
                    cached_orders["value"] = list(combined.values())
            if isinstance(results.get("clock"), dict):
                cached_clock["value"] = results["clock"]
                cached_clock["ts"] = time.time()
            if isinstance(results.get("profit_history"), dict):
                cached_profit_history["value"] = results["profit_history"]
                cached_profit_history["ts"] = time.time()
            if isinstance(results.get("corporate_actions"), dict):
                cached_corporate_actions["value"] = results["corporate_actions"]
                cached_corporate_actions["ts"] = time.time()
                cached_corporate_actions['covered_symbols'] = list(stocks)

            mark_phase('broker_reads')
            # Flatten Alpaca's type-specific corporate-action arrays into a symbol map.
            corporate_action_blocked: Dict[str, List[str]] = {}
            if corporate_actions_enabled:
                _ca_payload = cached_corporate_actions.get("value") or {}
                if isinstance(_ca_payload, dict):
                    for _ca_type, _rows in _ca_payload.items():
                        if not isinstance(_rows, list):
                            continue
                        for _row in _rows:
                            if not isinstance(_row, dict):
                                continue
                            _sym = str(
                                _row.get("symbol") or _row.get("old_symbol") or
                                _row.get("from_symbol") or _row.get("initiating_symbol") or ""
                            ).upper().strip()
                            if not _sym:
                                continue
                            _desc = str(_ca_type).replace("_", " ").upper()
                            _date = str(_row.get("process_date") or _row.get("ex_date") or _row.get("record_date") or "")
                            if _date:
                                _desc += ":" + _date
                            corporate_action_blocked.setdefault(_sym, []).append(_desc)

            acct = cached_account.get("value") or {}
            account_equity = 0.0
            if acct:
                day_pnl = calc_day_pnl_usd(acct)
                try:
                    account_equity = float(acct.get("equity", 0) or 0)
                except Exception:
                    account_equity = 0.0

            profit_summary = summarize_profit_windows(cached_profit_history.get("value") or {}, acct)

            pos_raw = cached_positions.get("value") or []
            positions_map = positions_to_map(pos_raw if isinstance(pos_raw, list) else [])
            # Preserve responsive exits for existing crypto holdings, while
            # allowing aggressive bandwidth saving when no crypto is held.
            has_crypto_exposure = any(
                float(_pos.get("qty") or 0) > 0 and (
                    str(_pos.get("asset_class") or "").lower() == "crypto"
                    or str(_pos.get("exchange") or "").upper() == "CRYPTO"
                    or "/" in str(_pos.get("symbol") or "")
                )
                for _pos in (pos_raw if isinstance(pos_raw, list) else [])
            )
            if has_crypto_exposure:
                exposure_poll_floor, _ = throttle_limits(
                    render_usage_policy, has_crypto_position=True
                )
                poll_sec = min(poll_sec, max(1, exposure_poll_floor))
                _, exposure_bar_floor = throttle_limits(
                    render_usage_policy, has_crypto_position=True
                )
                refresh_bars_every_sec = min(
                    refresh_bars_every_sec, max(10, exposure_bar_floor)
                )

            orders_raw = cached_orders.get("value") or []
            if isinstance(orders_raw, list):
                orders = [json_safe_order(o) for o in orders_raw]

            stocks, discovery_universe = reconcile_discovery_exposure(
                stocks, discovery_universe, pos_raw, orders, trade_plans,
            )
            bars_cache.retain(stocks)

            clk = cached_clock.get("value") or {}
            execution_guard.reconcile_entries(api, orders)
            regular_market_open = bool(clk.get("is_open", False))
            allow_extended = bool(extended)
            stock_session = current_stock_session(regular_market_open, allow_extended)
            extended_session_open = stock_session in {"PREMARKET", "AFTERHOURS", "OVERNIGHT"}
            stock_ok = trade_stocks and stock_session != "CLOSED"
            if not stock_ok or not armed or paused or kill or test_mode:
                entry_confirmation.clear()
            close_epoch = epoch(clk.get("next_close"))
            minutes_to_close = max(0.0, (close_epoch-time.time())/60.0) if regular_market_open and close_epoch else None
            entry_close_window = bool(minutes_to_close is not None and stock_entry_cutoff_min > 0 and minutes_to_close <= stock_entry_cutoff_min)
            flatten_close_window = bool(minutes_to_close is not None and stock_flatten_before_close_min > 0 and minutes_to_close <= stock_flatten_before_close_min)
            stock_live_feed = "overnight" if stock_session == "OVERNIGHT" else cfg.stock_feed

            if intelligence_enabled:
                try:
                    intelligence.stock_symbols = list(stocks)
                    intelligence.crypto_symbols = list(crypto_symbols)
                    intelligence.refresh_if_due()
                except Exception as e:
                    notes.append(f"Intelligence refresh feilet: {e}")

            risk_blocked = bool(acct and acct.get("day_flow_verified") is False)
            if risk_blocked:
                notes.append("Daily cash flows unavailable; daily risk check unverified")
            effective_daily_loss_limit = abs(daily_loss_limit_usd) if daily_loss_limit_usd > 0 else 0.0
            if effective_daily_loss_limit <= 0 and daily_loss_limit_pct > 0 and acct:
                try:
                    last_equity = float(acct.get("last_equity", 0) or 0)
                    if last_equity > 0:
                        effective_daily_loss_limit = last_equity * daily_loss_limit_pct
                except Exception:
                    effective_daily_loss_limit = 0.0
            if effective_daily_loss_limit > 0 and day_pnl <= -effective_daily_loss_limit:
                notes.append(
                    f"DAILY LOSS LIMIT hit ({day_pnl:.2f} <= -{effective_daily_loss_limit:.2f}) -> trading blocked"
                )
                risk_blocked = True

            symbols_state: Dict[str, Any] = {}
            broker_fresh = all(time.time()-cache["ts"] < 15 for cache in (cached_positions, cached_orders, cached_open_orders, cached_clock))
            if "orders" in results and not isinstance(results.get("open_orders"), list):
                broker_fresh = False
            supervision = stale_broker_supervision(pos_raw)
            if broker_fresh:
                try:
                    from stock_trend_paper import owned_symbols as _stock_trend_owned
                    trend_skip = _stock_trend_owned(STATE_DIR)
                except Exception:
                    trend_skip = frozenset()
                supervision = supervise_stocks(api, pos_raw, orders, trade_plans, execution_guard,
                                               control, clk, runtime_audit,
                                               open_orders=cached_open_orders.get("value") or [],
                                               skip=trend_skip)
                save_trade_plans(trade_plans)
            else:
                notes.append("Broker data stale: entries blocked; stock protection status unverified")
            if supervision["actions"]:
                notes.append("Risk supervision: " + json.dumps(supervision["actions"]))
            if supervision.get("unmanaged_positions"):
                notes.append("UNMANAGED STOCK RISK (read-only): " +
                             json.dumps(supervision["unmanaged_positions"]))
            if runtime_audit.summary().get("warning"):
                notes.append(runtime_audit.summary()["warning"])
            # Fresh broker exposure, open orders and local unresolved intents bypass
            # REST reuse entirely. No risk or quote freshness limit is changed.
            def quote_priority(market, universe):
                return priority_symbols(market, universe, broker_fresh=broker_fresh,
                    positions=pos_raw, open_orders=cached_open_orders.get('value'),
                    plans=trade_plans, guard=execution_guard)
            stock_quote_rest.prepare((stock_live_feed,stock_session),stocks,
                                     quote_priority('STOCK',stocks),quote_stale_sec)
            crypto_quote_rest.prepare(('alpaca_crypto_us','24/7'),crypto_symbols,
                                      quote_priority('CRYPTO',crypto_symbols),max(quote_stale_sec,30))
            mark_phase('risk_supervision')
            if trade_stocks and not stocks:
                notes.append("Ingen aksjesymboler i control.json['symbols'].")
            elif trade_stocks and not stock_ok:
                for sym in stocks:
                    pos = position_for_symbol(positions_map, sym)
                    symbols_state[sym] = {
                        "market": "STOCK", "price": None, "bid": None, "ask": None, "spread": None,
                        "quote_time": None, "signal": None,
                        "pos_qty": float(pos.get("qty", 0) or 0) if pos else 0,
                        "avg_entry": float(pos.get("avg_entry_price", 0) or 0) if pos else None,
                        "action": "WAIT_MARKET", "error": "", "debug": {"session": stock_session},
                    }
            elif trade_stocks:
                # Bars: backfill history only for cold symbols. Once warm, use the
                # lightweight latest-bar endpoint instead of repeatedly downloading days of history.
                if timeframe.strip().lower() in ('1min', '1t'):
                    merge_stream_bars(bars_cache, stocks, intelligence, limit, feed=stock_live_feed, expected_market='STOCK')
                refresh_syms = [s for s in stocks if bars_cache.needs_refresh(s, refresh_bars_every_sec)]
                cold_syms = [s for s in refresh_syms if not bars_cache.get_closes(s)]
                warm_syms = [s for s in refresh_syms if bars_cache.get_closes(s)]

                if cold_syms:
                    end_dt = utc_now()
                    start_dt = end_dt - timedelta(days=3)
                    start_iso = start_dt.isoformat()
                    end_iso = end_dt.isoformat()
                    bar_parts = chunk(cold_syms, bars_batch_size)
                    with ThreadPoolExecutor(max_workers=min(4, len(bar_parts))) as pool:
                        futs = [pool.submit(api.bars, part, timeframe, limit, start_iso, end_iso, cfg.stock_feed) for part in bar_parts]
                        for fut in as_completed(futs):
                            try:
                                result = fut.result() or {}
                                for rsym, arr in result.items():
                                    if isinstance(arr, list):
                                        bars_cache.replace(rsym.upper(), arr, limit, timeframe=timeframe, feed=cfg.stock_feed)
                            except Exception as e:
                                notes.append(f"Bars backfill failed: {e}")

                if warm_syms and timeframe.strip().lower() in ("1min", "1t"):
                    latest_parts = chunk(warm_syms, bars_batch_size)
                    with ThreadPoolExecutor(max_workers=min(4, len(latest_parts))) as pool:
                        futs = [pool.submit(api.latest_bars, part, stock_live_feed) for part in latest_parts]
                        for fut in as_completed(futs):
                            try:
                                result = fut.result() or {}
                                for rsym, bar in result.items():
                                    if isinstance(bar, dict):
                                        bars_cache.merge(rsym.upper(), [bar], limit, timeframe='1Min', feed=stock_live_feed)
                            except Exception as e:
                                notes.append(f"Latest bars failed: {e}")
                elif warm_syms:
                    end_dt = utc_now()
                    start_dt = end_dt - timedelta(days=3)
                    for part in chunk(warm_syms, bars_batch_size):
                        try:
                            result = api.bars(part, timeframe, limit, start_dt.isoformat(), end_dt.isoformat(), cfg.stock_feed)
                            for rsym, arr in (result or {}).items():
                                if isinstance(arr, list):
                                    bars_cache.replace(rsym.upper(), arr, limit, timeframe=timeframe, feed=cfg.stock_feed)
                        except Exception as e:
                            notes.append(f"Bars refresh failed: {e}")

                mark_phase('stock_bars')
                if state_disk['telemetry_allowed']:
                    research.submit_periodic('capture_bars', 60, runtime_audit.capture_bars,
                                             {s: bars_cache.audit_bars(s, cfg.stock_feed) for s in stocks}, cfg.stock_feed)
                # Fetch quotes AFTER potentially slow history loads.
                quotes_by_sym: Dict[str, Dict[str, Any]] = {}
                quote_parts = chunk(stocks, quotes_batch_size)
                if quote_parts:
                    with ThreadPoolExecutor(max_workers=min(8, len(quote_parts))) as pool:
                        futs = [pool.submit(stream_quotes_first, part, intelligence, quote_stale_sec,
                                            lambda missing: stock_quote_rest.fetch(missing,
                                                lambda ss: api.quotes_latest(ss, stock_live_feed)),
                                            expected_feed=stock_live_feed, expected_market='STOCK') for part in quote_parts]
                        for fut in as_completed(futs):
                            try:
                                quotes_by_sym.update(fut.result() or {})
                            except Exception as e:
                                notes.append(f"Quotes feilet: {e}")

                quotes_by_sym = merge_fresh_stream_quotes(
                    quotes_by_sym, stocks, intelligence, quote_stale_sec,
                    expected_feed=stock_live_feed, expected_market='STOCK',
                )

                closes_map = {ss: bars_cache.get_closes(ss) for ss in stocks}
                eligible_stock_symbols = set() if cfg.paper else None
                priority_stock_symbols = set()
                qualified_stock_symbols = set()
                mark_phase('stock_quotes')
                analysis_rows = {}
                for sym in stocks:
                    st: Dict[str, Any] = {
                        "market": "STOCK",
                        "price": None,
                        "bid": None,
                        "ask": None,
                        "spread": None,
                        "quote_time": None,
                        "signal": None,
                        "pos_qty": 0,
                        "avg_entry": None,
                        "action": "NONE",
                        "error": "",
                        "debug": {},
                    }
                    # Names owned by the stock/ETF trend engine are left entirely
                    # to it: no entries and no exits from this loop.
                    try:
                        from stock_trend_paper import owned_symbols as _stock_trend_owned
                        stock_trend_owned = symbol_key(sym) in _stock_trend_owned(STATE_DIR)
                    except Exception:
                        stock_trend_owned = False
                    if stock_trend_owned:
                        st["action"] = "TREND_ENGINE_OWNED"
                        symbols_state[sym] = st
                        continue

                    quote_is_stale_early = True
                    try:
                        pos = position_for_symbol(positions_map, sym)
                        if pos:
                            try:
                                st["pos_qty"] = float(pos.get("qty", 0) or 0)
                                st["avg_entry"] = float(pos.get("avg_entry_price", 0) or 0)
                            except Exception:
                                pass
                        if sym in supervision["actions"]:
                            st.update(supervision["actions"][sym])
                            symbols_state[sym] = st
                            continue

                        q = merge_fresh_stream_quotes(quotes_by_sym, [sym], intelligence, quote_stale_sec,
                                                      expected_feed=stock_live_feed, expected_market='STOCK').get(sym.upper())
                        if q is not None:
                            quotes_by_sym[sym.upper()] = q
                        quote_age_ok = True
                        if isinstance(q, dict):
                            try:
                                bp = q.get("bp")
                                ap = q.get("ap")
                                qt = q.get("t") or q.get("timestamp")

                                if bp is not None and float(bp) > 0:
                                    st["bid"] = float(bp)
                                if ap is not None and float(ap) > 0:
                                    st["ask"] = float(ap)

                                if st["bid"] is not None and st["ask"] is not None and float(st["ask"]) >= float(st["bid"]):
                                    st["spread"] = float(st["ask"]) - float(st["bid"])
                                    st["price"] = (float(st["bid"]) + float(st["ask"])) / 2.0
                                    if st["price"] and float(st["price"]) > 0:
                                        st["debug"]["spread_bps"] = round(
                                            10000.0 * float(st["spread"]) / float(st["price"]), 3
                                        )

                                if qt is not None:
                                    st["quote_time"] = str(qt)

                                if qt is not None and quote_stale_sec > 0:
                                    qdt = parse_any_ts(qt)
                                    if qdt is not None:
                                        age = (utc_now() - qdt).total_seconds()
                                        st["debug"]["quote_age_sec"] = round(age, 3)
                                        if age > quote_stale_sec:
                                            quote_age_ok = False
                            except Exception:
                                pass

                        closes = bars_cache.get_closes(sym.upper())
                        qh = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"), time.time(), quote_stale_sec)
                        quote_is_stale_early = not qh["fresh"]
                        st["debug"].update({"quote_fresh": qh["fresh"], "quote_age_sec": qh["age_sec"],
                                            "quote_fresh_limit_sec": qh["limit_sec"]})
                        if quote_is_stale_early:
                            # Never feed stale/wide quotes into EV, stop-loss, or sizing.
                            if "spread_bps" in st["debug"]:
                                st["debug"]["stale_spread_bps"] = st["debug"].get("spread_bps")
                                st["debug"].pop("spread_bps", None)
                            st["debug"]["stale_quote_ignored"] = True
                            st["bid"] = None; st["ask"] = None; st["spread"] = None
                            st["price"] = closes[-1] if closes else None
                        elif closes and st["price"] is None:
                            st["price"] = closes[-1]

                        if not closes:
                            st["error"] = "No bars"
                            st["action"] = "WAIT_DATA"
                            symbols_state[sym] = st
                            continue

                        effective_strategy = strategy_mode
                        router_debug: Dict[str, Any] = {"mode": strategy_mode, "reason": "manual"}
                        if adaptive_router_enabled and intelligence_enabled:
                            try:
                                effective_strategy, router_debug = v7_policy.route_stock(sym, strategy_mode)
                            except Exception as e:
                                st["debug"]["router_error"] = str(e)
                        st["debug"]["router"] = router_debug
                        st["debug"]["effective_strategy"] = effective_strategy

                        sig, dbg = stock_signal_for_strategy(effective_strategy, closes, st.get("price"),
                            fast_sma, slow_sma, hype_mom_n, min_mom_pct, min_move_pct, min_slope_pct, min_abs_slope)
                        st["debug"].update(dbg)
                        st["signal"] = sig

                        intel = v7_policy.score("STOCK",sym,closes,sig,st["debug"],activity_profile,
                            enabled=intelligence_enabled,entry_threshold=intelligence_entry_score,
                            exit_threshold=intelligence_exit_score,sector_enabled=sector_confirmation_enabled,
                            strategy=effective_strategy)
                        profit_plan = None
                        if profit_engine_enabled and st.get("price") and not quote_is_stale_early:
                            try:
                                profit_plan = v7_policy.plan(
                                    market="STOCK", symbol=sym, price=float(st["price"]), closes=closes,
                                    spread_bps=float(st["debug"]["spread_bps"]),
                                    intelligence=intel, strategy=effective_strategy, profile=activity_profile,
                                    account_equity=account_equity, base_stock_qty=stock_qty,
                                    stock_slippage_bps=stock_slippage_bps,
                                    max_stock_notional_usd=max_stock_notional_usd,
                                    stock_max_position_pct_equity=stock_max_position_pct_equity,
                                    stock_risk_pct_equity=stock_risk_pct_equity,
                                    paper_research=paper_edge_research and sig > 0,
                                )
                                pd = profit_plan.to_dict()
                                st["debug"].update({
                                    "prob_up_pct": pd.get("probability_up_pct"),
                                    "p_tp_before_sl_pct": pd.get("probability_tp_before_sl_pct"),
                                    "forecast_horizon_min": pd.get("horizon_min"),
                                    "probability_model": pd.get("probability_model"),
                                    "target_probability_validated": pd.get("target_probability_validated"),
                                    "research_quote_feed": stock_live_feed,
                                    "research_bar_feed": bars_cache.research_bar_feed(sym),
                                    "configured_hold_limit_sec": max_hold_sec,
                                    "research_bar_timeframe": timeframe,
                                    "ev_bps": pd.get("expected_value_bps"),
                                    "dynamic_tp_pct": pd.get("take_profit_pct"),
                                    "dynamic_sl_pct": pd.get("stop_loss_pct"),
                                    "research_trail_activate_pct": pd.get("trailing_activate_pct"),
                                    "research_trail_stop_pct": pd.get("trailing_stop_pct"),
                                    "research_plan_source": "planned_entry",
                                    "reward_risk": pd.get("reward_risk"),
                                    "estimated_rt_cost_bps": pd.get("estimated_cost_bps"),
                                    "planned_qty": pd.get("qty"),
                                    "profit_plan_reason": pd.get("reason"),
                                     "edge_policy": pd.get("entry_policy"),
                                     "strict_edge_allowed": pd.get("strict_allowed"),
                                     "strict_edge_reason": pd.get("strict_reason"),
                                     "research_minimum_ev_bps": pd.get("research_minimum_ev_bps"),
                                     "edge_thresholds": {k: pd.get(k) for k in ("minimum_direction_probability", "minimum_target_probability", "minimum_net_edge_bps", "minimum_reward_risk", "breakeven_target_probability", "calibration_samples", "target_probability_validated")},
                                })
                            except Exception as e:
                                st["debug"]["profit_engine_error"] = str(e)

                        analysis_rows[sym] = (st, pos, closes, effective_strategy, sig, intel, profit_plan, quote_is_stale_early)
                    except Exception as e:
                        st["error"] = str(e)
                        st["action"] = "ANALYSIS_ERROR"
                        symbols_state[sym] = st

                mark_phase('stock_analysis')
                # Rank AFTER computing the existing signal, intelligence and cost-aware
                # plan. The universe cap, risk caps, position management and all entry
                # gates are unchanged. Unqualified names cannot crowd out qualified ones.
                from trade_health import stock_rank_tier
                _rank_now = time.time()
                _rank_bar_limit = max(180, timeframe_to_seconds(timeframe)*5)
                rank_tiers = {}
                for sym, row in analysis_rows.items():
                    st, pos, closes, strategy, sig, intel, plan, stale = row
                    _bars = bars_cache.get_bars(sym)
                    _last = epoch((_bars[-1] if _bars else {}).get("t"))
                    _qh = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"), _rank_now, quote_stale_sec)
                    fresh = bool(closes and _qh["fresh"] and _last is not None and -2 <= _rank_now-_last <= _rank_bar_limit)
                    if fresh and eligible_stock_symbols is not None:
                        eligible_stock_symbols.add(sym)
                    spread_ok = (st.get("spread") is not None
                                 and (max_spread_usd <= 0 or st["spread"] <= max_spread_usd)
                                 and (max_spread_bps <= 0 or float(st["debug"].get("spread_bps", 1e9)) <= max_spread_bps))
                    tier = stock_rank_tier(fresh, spread_ok, sig, intel.get("entry_allowed"),
                                           not profit_engine_enabled or (plan is not None and plan.allowed))
                    rank_tiers[sym] = tier
                    st["debug"]["rank_gate_trace"] = {"fresh": fresh, "spread_ok": spread_ok, "positive": sig > 0, "score_ok": float(intel.get("score", 0)) >= intelligence_entry_score, "intel_ok": bool(intel.get("entry_allowed")), "edge_ok": not profit_engine_enabled or (plan is not None and plan.allowed), "threshold": intelligence_entry_score, "score": intel.get("score"), "edge_reason": getattr(plan, "reason", "NO_PLAN"), "ev_bps": getattr(plan, "expected_value_bps", None), "min_ev_bps": getattr(plan, "minimum_net_edge_bps", None)}
                    if tier >= 1:
                        priority_stock_symbols.add(sym)
                    if tier == 2:
                        qualified_stock_symbols.add(sym)
                if paper_edge_research:
                    selected_research, stock_research_target = v7_policy.select_stock_research(analysis_rows)
                    for sym, row in list(analysis_rows.items()):
                        st, pos, closes, strategy, sig, intel, plan, stale = row
                        if plan is None or plan.entry_policy != "paper_stock_exploration" or sig <= 0 or st.get("pos_qty", 0) > 0 or sym in selected_research:
                            continue
                        plan = replace(plan, allowed=False, reason="WAIT_PAPER_SELECTION", entry_policy="paper_stock_not_selected")
                        analysis_rows[sym] = (st, pos, closes, strategy, sig, intel, plan, stale)
                        st["debug"].update({"edge_policy": plan.entry_policy, "profit_plan_reason": plan.reason})
                        st["debug"]["rank_gate_trace"].update({"edge_ok": False, "edge_reason": plan.reason})
                        if rank_tiers[sym] == 2:
                            rank_tiers[sym] = 1
                        qualified_stock_symbols.discard(sym)
                if dynamic_universe_enabled:
                    active_universe, universe_scores = v7_policy.rank_universe(
                        stocks, closes_map, quotes_by_sym,
                        top_n=dynamic_universe_top_n, positions=positions_map,
                        eligible_symbols=eligible_stock_symbols, priority_symbols=priority_stock_symbols,
                        qualified_symbols=qualified_stock_symbols,
                    )
                else:
                    active_universe, universe_scores = list(stocks), {ss: 50.0 for ss in stocks}
                active_universe_set = set(active_universe)
                entry_confirmation.retain(analysis_rows)
                mark_phase('stock_ranking')
                # Existing positions first, then qualified candidates within the cap.
                ai_entries = {s:v7_policy.stock_pilot_decide('ENTRY',row[0],time.time()) for s,row in analysis_rows.items()} if ai_stock_enabled else {}
                decision_order = v7_policy.stock_decision_order(analysis_rows,active_universe_set,ai_entries,rank_tiers)
                for sym in decision_order:
                    st, pos, closes, effective_strategy, sig, intel, profit_plan, quote_is_stale_early = analysis_rows[sym]
                    now_ts = time.time()
                    st["debug"]["universe_score"] = universe_scores.get(sym)
                    st["debug"]["universe_active"] = sym in active_universe_set
                    st["debug"]["rank_tier"] = rank_tiers.get(sym, 0)
                    ai_entry = ai_entries.get(sym,{'allowed':not ai_stock_enabled,'state':'WAIT_AI_INPUT'})
                    if ai_stock_enabled: st['debug']['ai_stock_entry']=ai_entry
                    try:
                        if not armed or paused or kill:
                            entry_confirmation.reset(sym, "CONTROL_BLOCKED")
                            st["action"] = "HOLD"
                            symbols_state[sym] = st
                            continue

                        if not stock_ok:
                            st["action"] = "WAIT_MARKET"
                            symbols_state[sym] = st
                            continue

                        if test_mode:
                            st["action"] = "TEST_MODE"
                            symbols_state[sym] = st
                            continue

                        # Stale quotes block new entries, but existing positions must still
                        # be able to execute protective exits.
                        qh = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"), time.time(), quote_stale_sec)
                        quote_is_stale = not qh["fresh"]
                        st["debug"].update({"quote_fresh": qh["fresh"], "quote_age_sec": qh["age_sec"]})
                        pkey = trade_plan_key("STOCK", sym)
                        saved_plan = trade_plans.get(pkey) if isinstance(trade_plans.get(pkey), dict) else {}

                        # Position management always has priority over entry-only filters.
                        # Only a verified flat position may enter or clear saved exits/plans.
                        if time.time() - cached_positions["ts"] >= 15:
                            entry_confirmation.reset(sym, "BROKER_POSITION_UNKNOWN")
                            st["action"] = "WAIT_BROKER_DATA"
                            symbols_state[sym] = st
                            continue
                        pstate = position_state(st["pos_qty"], st.get("avg_entry"))
                        st["debug"]["position_state"] = pstate
                        if pstate == LONG:
                            entry_confirmation.reset(sym, "POSITION_EXISTS")
                            avg_entry = float(st["avg_entry"])
                            broker_price = 0.0
                            try:
                                broker_price = float((pos or {}).get("current_price") or 0)
                            except Exception:
                                broker_price = 0.0
                            if not quote_is_stale and st.get("price"):
                                live_price = float(st["price"])
                                price_source = "fresh_quote"
                            elif broker_price > 0:
                                live_price = broker_price
                                price_source = "broker_position"
                            elif closes:
                                live_price = float(closes[-1])
                                price_source = "latest_bar"
                            else:
                                live_price = 0.0
                                price_source = "none"
                            st["debug"]["position_price_source"] = price_source
                            if live_price <= 0:
                                st["action"] = "POSITION_PRICE_UNAVAILABLE"
                                symbols_state[sym] = st
                                continue
                            pnl_pct = pct_change(avg_entry, live_price)
                            st["debug"]["position_pnl_pct"] = round(pnl_pct, 6)
                            if entry_require_signal_reset and not execution_guard.entry_blocked("STOCK", sym):
                                execution_guard.block_entry("STOCK", sym, "existing_position")

                            if sym not in position_seen_ts:
                                position_seen_ts[sym] = epoch(saved_plan.get("entry_filled_at") or saved_plan.get("created_at")) or now_ts
                            peak = max(position_peak_price.get(sym, float(saved_plan.get("peak_price") or live_price)), live_price)
                            position_peak_price[sym] = peak
                            if saved_plan and peak != float(saved_plan.get("peak_price") or 0):
                                saved_plan["peak_price"] = peak
                                trade_plans[pkey] = saved_plan
                                save_trade_plans(trade_plans)
                            held_sec = max(0.0, now_ts - position_seen_ts.get(sym, now_ts))
                            st["debug"]["held_sec"] = int(held_sec)
                            st["debug"]["peak_price"] = round(peak, 4)

                            # Freeze the plan created at entry so targets do not move every second.
                            active_plan = saved_plan or (profit_plan.to_dict() if profit_plan is not None else {})
                            tp_pct = max(0.0, float(active_plan.get("take_profit_pct", take_profit_pct) or take_profit_pct))
                            sl_pct = max(0.0, float(active_plan.get("stop_loss_pct", stop_loss_pct) or stop_loss_pct))
                            trail_activate = max(0.0, float(active_plan.get("trailing_activate_pct", trailing_activate_pct) or trailing_activate_pct))
                            trail_stop = max(0.0, float(active_plan.get("trailing_stop_pct", trailing_stop_pct) or trailing_stop_pct))
                            broker_bracket = has_open_sell_order_for_symbol(orders, sym)
                            st["debug"]["active_tp_pct"] = round(tp_pct, 6)
                            st["debug"]["active_sl_pct"] = round(sl_pct, 6)
                            st["debug"]["research_trail_activate_pct"] = trail_activate
                            st["debug"]["research_trail_stop_pct"] = trail_stop
                            st["debug"]["research_plan_source"] = ("saved_entry" if saved_plan and all(
                                k in saved_plan for k in ("take_profit_pct","stop_loss_pct","trailing_activate_pct","trailing_stop_pct"))
                                else "unverified_plan")
                            st["debug"]["peak_price"] = peak
                            st["debug"]["broker_bracket"] = broker_bracket

                            # If an exit was already started in a previous loop/restart, finish reconciling it
                            # before any strategy rule is allowed to submit another sell.
                            existing_exit = execution_guard.get_exit("STOCK", sym)
                            if existing_exit:
                                existing_reason = str(existing_exit.get("latest_reason") or existing_exit.get("reason") or "")
                                existing_phase = str(existing_exit.get("phase") or "")
                                reeval_allowed = existing_phase in {"reconcile_required", "rejected_known", "retry_ready", "waiting_market"} and not existing_exit.get("order_id")
                                still_valid = True
                                if reeval_allowed:
                                    if existing_reason == "STOP_LOSS":
                                        still_valid = bool(sl_pct > 0 and pnl_pct <= -sl_pct)
                                    elif existing_reason == "TAKE_PROFIT":
                                        still_valid = bool(tp_pct > 0 and pnl_pct >= tp_pct)
                                    elif existing_reason == "TRAILING_STOP":
                                        still_valid = bool(trail_stop > 0 and trail_activate > 0 and peak >= avg_entry*(1+trail_activate) and live_price <= peak*(1-trail_stop))
                                    elif existing_reason == "INTELLIGENCE_EXIT":
                                        still_valid = bool(intelligence_enabled and intel.get("exit_bias") and held_sec >= soft_exit_min_hold_sec)
                                    elif existing_reason == "SIGNAL_FLIP":
                                        still_valid = bool(sig < 0 and held_sec >= soft_exit_min_hold_sec)
                                    elif existing_reason == "MAX_HOLD":
                                        still_valid = bool(max_hold_sec > 0 and held_sec >= max_hold_sec)
                                    elif existing_reason == "CLOSE_FLATTEN":
                                        still_valid = bool(flatten_close_window)
                                if reeval_allowed and not still_valid:
                                    execution_guard.clear_exit("STOCK", sym, "reason_no_longer_valid")
                                    existing_exit = None
                                    st["debug"]["stale_exit_cleared"] = existing_reason
                            if existing_exit:
                                action = execution_guard.advance_exit(
                                    api, orders, market="STOCK", symbol=sym, position_qty=float(st["pos_qty"]),
                                    reason=str(existing_exit.get("latest_reason") or existing_exit.get("reason") or "PENDING_EXIT"),
                                    regular_market_open=regular_market_open, extended_session_open=extended_session_open,
                                    bid=float(st.get("bid") or 0) if st.get("bid") else None,
                                    extended_limit_buffer_bps=extended_limit_buffer_bps,
                                )
                                st["action"] = action
                                st["debug"]["exit_intent"] = existing_exit
                                if action == "EXIT_RECONCILE_REQUIRED":
                                    notes.append(f"ORDER RECONCILE REQUIRED {sym}")
                                symbols_state[sym] = st
                                continue

                            exit_reason = ""
                            soft_reason = ""
                            if flatten_close_window:
                                exit_reason = "CLOSE_FLATTEN"
                            # Broker-side bracket owns hard TP/SL during regular hours. This keeps
                            # protection alive even if the Render process restarts.
                            if not exit_reason and not broker_bracket and tp_pct > 0 and pnl_pct >= tp_pct:
                                exit_reason = "TAKE_PROFIT"
                            elif not exit_reason and not broker_bracket and sl_pct > 0 and pnl_pct <= -sl_pct:
                                exit_reason = "STOP_LOSS"
                            elif not exit_reason and (
                                trail_stop > 0 and trail_activate > 0
                                and peak >= avg_entry * (1.0 + trail_activate)
                                and live_price <= peak * (1.0 - trail_stop)
                            ):
                                exit_reason = "TRAILING_STOP"
                            elif not exit_reason and max_hold_sec > 0 and held_sec >= max_hold_sec:
                                exit_reason = "MAX_HOLD"
                            elif not exit_reason:
                                pilot = (lambda: v7_policy.stock_pilot_decide('EXIT',st,now_ts)) if (
                                    ai_stock_enabled and broker_fresh and regular_market_open and not quote_is_stale
                                    and owned_pilot_position(sym,pos or {},saved_plan,orders,cached_open_orders.get('value') or [])) else None
                                soft_reason = v7_policy.soft_exit_reason("STOCK",intel,sig,intelligence_enabled,
                                                                         pilot=pilot,debug=st["debug"])

                            # V4.8.2: a soft exit needs independent confirmation. The last
                            # analysis showed several losing market exits that recovered soon after,
                            # so one flipped indicator is no longer enough to cancel broker protection.
                            if soft_reason and not exit_reason:
                                _sector_exit = intel.get("sector_confirmation") or {}
                                _exit_votes = 0
                                _exit_votes += 1 if bool(intel.get("exit_bias")) else 0
                                _exit_votes += 1 if sig < 0 else 0
                                _exit_votes += 1 if float(intel.get("micro") or 0.0) <= -3.0 else 0
                                _exit_votes += 1 if float(intel.get("relative") or 0.0) <= -3.0 else 0
                                _exit_votes += 1 if (not bool(_sector_exit.get("ok", True)) or float(_sector_exit.get("score") or 0.0) <= -2.0) else 0
                                _required_votes = bracket_soft_exit_consensus_min if broker_bracket else soft_exit_consensus_min
                                st["debug"]["soft_exit_votes"] = _exit_votes
                                st["debug"]["soft_exit_required_votes"] = _required_votes
                                if _exit_votes < _required_votes:
                                    st["debug"]["soft_exit_suppressed"] = soft_reason
                                    soft_reason = ""

                            # Soft strategy exits are confirmed for a short period to avoid churn.
                            # Hard TP/SL/trailing/max-hold remain immediate.
                            soft_key = f"STOCK:{sym}"
                            if soft_reason and not exit_reason:
                                prior = soft_exit_since.get(soft_key)
                                if not prior or prior[0] != soft_reason:
                                    soft_exit_since[soft_key] = (soft_reason, now_ts)
                                    prior = soft_exit_since[soft_key]
                                soft_age = max(0.0, now_ts - prior[1])
                                st["debug"]["soft_exit_reason"] = soft_reason
                                st["debug"]["soft_exit_age_sec"] = round(soft_age, 1)
                                _required_hold = bracket_soft_exit_min_hold_sec if broker_bracket else soft_exit_min_hold_sec
                                st["debug"]["soft_exit_required_hold_sec"] = _required_hold
                                if held_sec >= _required_hold and soft_age >= soft_exit_confirm_sec:
                                    exit_reason = soft_reason
                                else:
                                    st["action"] = f"CONFIRM_EXIT:{soft_reason}"
                            else:
                                soft_exit_since.pop(soft_key, None)

                            if soft_reason and not exit_reason:
                                symbols_state[sym] = st
                                continue

                            if exit_reason:
                                action = execution_guard.advance_exit(
                                    api, orders, market="STOCK", symbol=sym, position_qty=float(st["pos_qty"]),
                                    reason=exit_reason, regular_market_open=regular_market_open,
                                    extended_session_open=extended_session_open,
                                    bid=float(st.get("bid") or 0) if st.get("bid") else None,
                                    extended_limit_buffer_bps=extended_limit_buffer_bps,
                                )
                                popup_trade(f"SELL {sym} ({exit_reason})")
                                last_trade_ts[sym] = now_ts
                                st["action"] = action
                                notes.append(f"AUTO EXIT {sym} reason={exit_reason} state={action} pnl={pnl_pct:.4%}")
                                if intelligence_enabled:
                                    intel_log = intelligence_with_plan(intel, active_plan)
                                    intel_log.update({
                                        "bot_version": runtime_bot_version(), "event_type": "EXIT_REQUEST",
                                        "client_order_id": (execution_guard.get_exit("STOCK", sym) or {}).get("client_order_id"),
                                        "order_id": (execution_guard.get_exit("STOCK", sym) or {}).get("order_id"),
                                        "exit_reason": exit_reason, "position_qty": float(st.get("pos_qty") or 0),
                                        "avg_entry": avg_entry, "held_sec": held_sec, "peak_price": peak,
                                        "spread_bps": st.get("debug", {}).get("spread_bps"),
                                        "quote_age_sec": st.get("debug", {}).get("quote_age_sec"),
                                        "entry_client_order_id": active_plan.get("entry_client_order_id"),
                                        "group_id": active_plan.get("entry_group_id"),
                                        "group_role": active_plan.get("entry_group_role"),
                                    })
                                    intelligence.record_decision(sym, "STOCK", st.get("price"), sig, action, intel_log)
                                symbols_state[sym] = st
                                continue

                            if quote_is_stale:
                                st["action"] = "QUOTE_STALE_HOLD"
                                symbols_state[sym] = st
                                continue
                        elif pstate != FLAT:
                            # Short, unknown quantity or long without cost basis:
                            # no new entry, no cover, no exit/plan cleanup.
                            entry_confirmation.reset(sym, "POSITION_NOT_FLAT")
                            hold_non_flat_position(
                                st, pstate, market="STOCK", symbol=sym, guard=execution_guard,
                                advance_existing_exit=lambda: execution_guard.advance_exit(
                                    api, orders, market="STOCK", symbol=sym, position_qty=float(st["pos_qty"]),
                                    reason=str((execution_guard.get_exit("STOCK", sym) or {}).get("latest_reason") or "PENDING_EXIT"),
                                    regular_market_open=regular_market_open, extended_session_open=extended_session_open,
                                    bid=float(st.get("bid") or 0) if st.get("bid") else None,
                                    extended_limit_buffer_bps=extended_limit_buffer_bps,
                                ),
                            )
                            if st["action"] == "EXIT_RECONCILE_REQUIRED":
                                notes.append(f"ORDER RECONCILE REQUIRED {sym}")
                            symbols_state[sym] = st
                            continue
                        else:
                            position_peak_price.pop(sym, None)
                            position_seen_ts.pop(sym, None)
                            soft_exit_since.pop(f"STOCK:{sym}", None)
                            if execution_guard.get_exit("STOCK", sym):
                                execution_guard.advance_exit(
                                    api, orders, market="STOCK", symbol=sym, position_qty=0.0, reason="POSITION_CLOSED",
                                    regular_market_open=regular_market_open, extended_session_open=extended_session_open,
                                    bid=float(st.get("bid") or 0) if st.get("bid") else None,
                                    extended_limit_buffer_bps=extended_limit_buffer_bps,
                                )
                            if sig <= 0 and entry_require_signal_reset and not has_open_order_for_symbol(orders, sym) and not execution_guard.get_exit("STOCK", sym):
                                execution_guard.rearm_entry("STOCK", sym)
                            # Clear an orphaned plan only after entry/bracket orders and exit reconciliation are gone.
                            if pkey in trade_plans and not has_open_order_for_symbol(orders, sym) and not execution_guard.get_exit("STOCK", sym):
                                trade_plans.pop(pkey, None)
                                save_trade_plans(trade_plans)
                                saved_plan = {}

                        open_position_count = sum(
                            1 for p in positions_map.values()
                            if float(p.get("qty", 0) or 0) > 0
                            and str(p.get("asset_class", "")).lower() != "crypto"
                            and str(p.get("exchange", "")).upper() != "CRYPTO"
                            and "/" not in str(p.get("symbol", ""))
                            and str(p.get("symbol", "")).upper() in set(stocks)
                        )

                        current_group = group_for_symbol(sym)
                        same_group_count = sum(
                            1 for p in positions_map.values()
                            if float(p.get("qty", 0) or 0) > 0
                            and "/" not in str(p.get("symbol", ""))
                            and str(p.get("symbol", "")).upper() in set(stocks)
                            and group_for_symbol(str(p.get("symbol", ""))) == current_group
                        )
                        st["debug"]["group"] = current_group
                        st["debug"]["same_group_positions"] = same_group_count
                        candidate_ok = (sig > 0 and entry_position_allowed(pstate) and not quote_is_stale
                                        and bool(intel.get("entry_allowed"))
                                        and (not profit_engine_enabled or (profit_plan is not None and profit_plan.allowed)))
                        last_bar_epoch = epoch((bars_cache.get_bars(sym)[-1] if bars_cache.get_bars(sym) else {}).get("t"))
                        _bar_fresh_limit = max(180, timeframe_to_seconds(timeframe)*3)
                        # Paper mode may use IEX names whose last 1m trade bar is sparse even while
                        # the quote is current. Allow up to 5 minutes only when the quote is fresh;
                        # live trading keeps the stricter production limit.
                        if cfg.paper and not quote_is_stale:
                            _bar_fresh_limit = max(_bar_fresh_limit, timeframe_to_seconds(timeframe)*5)
                        bar_fresh = last_bar_epoch is not None and -2 <= now_ts-last_bar_epoch <= _bar_fresh_limit
                        st["debug"]["bar_age_sec"] = None if last_bar_epoch is None else round(now_ts-last_bar_epoch, 3)
                        st["debug"]["bar_fresh_limit_sec"] = _bar_fresh_limit
                        candidate_ok = candidate_ok and bar_fresh and broker_fresh and not paused and armed and not kill
                        candidate_ok = candidate_ok and bool(st["debug"].get("rank_gate_trace", {}).get("spread_ok"))
                        candidate_ok = candidate_ok and (not dynamic_universe_enabled or sym in active_universe_set)
                        candidate_ok = candidate_ok and not entry_close_window
                        discovery_covered = (sym not in discovery_universe['discovery_symbols']
                            or not corporate_actions_enabled
                            or sym in cached_corporate_actions['covered_symbols'])
                        candidate_ok = candidate_ok and discovery_covered
                        if ai_stock_enabled:
                            candidate_ok = candidate_ok and v7_policy.stock_admission(ai_entry,regular_market_open,profit_plan,entry_mode=ai_entry_mode)
                        _sector_ctx = intel.get("sector_confirmation") or {}
                        confirmed = entry_confirmation.ready(
                            sym, effective_strategy, candidate_ok, now_ts,
                            float(control.get("stock_entry_confirm_sec", 20)),
                            price=st.get("price"),
                            min_progress_bps=stock_entry_min_progress_bps,
                            micro=float(intel.get("micro") or 0.0),
                            relative=float(intel.get("relative") or 0.0),
                            sector_ok=bool(_sector_ctx.get("ok", True)) or effective_strategy == "meanrev",
                            quote_time=st.get("quote_time"), quote_age_limit=quote_stale_sec,
                        )
                        st["debug"]["entry_confirmed"] = confirmed
                        st["debug"]["entry_confirmation"] = entry_confirmation.details.get(sym, {})

                        if sig > 0 and entry_position_allowed(pstate):
                            qty = float(profit_plan.qty) if profit_engine_enabled and profit_plan is not None else stock_qty
                            # Read-only research eligibility. Never changes any order branch.
                            # Existing non-edge checks, with independent two-observation
                            # confirmation in the isolated virtual experiment.
                            if cfg.paper and regular_market_open and profit_plan is not None:
                                st["debug"]["half_hour_trial_eligible"] = bool(
                                    broker_fresh and not quote_is_stale and bar_fresh and discovery_covered
                                    and armed and not paused and not kill and not risk_blocked
                                    and not state_disk["new_entries_blocked"] and not usage_entry_blocked
                                    and not entry_close_window and not runtime_audit.last_error
                                    and broker_history.enabled
                                    and (not intelligence_enabled or (intelligence.journal._enabled and not intelligence.journal.last_error and intel.get("entry_allowed")))
                                    and (not corporate_actions_enabled or sym not in corporate_action_blocked)
                                    and (not dynamic_universe_enabled or sym in active_universe_set)
                                    and not (entry_require_signal_reset and execution_guard.entry_blocked("STOCK", sym))
                                    and not has_open_order_for_symbol(orders, sym)
                                    and recent_filled_stop_count(orders, sym, stock_loss_streak_window_sec) < stock_loss_streak_count
                                    and recent_group_stop_count(orders, current_group, stock_loss_streak_window_sec) < stock_group_loss_streak_count
                                    and now_ts - last_trade_ts.get(sym, 0) >= cooldown_sec
                                    and bool(st["debug"].get("rank_gate_trace", {}).get("spread_ok"))
                                    and open_position_count < max_positions
                                    and (max_positions_per_group <= 0 or same_group_count < max_positions_per_group)
                                    and qty >= 1)
                                st["debug"]["half_hour_trial_edge_allowed"] = bool(profit_plan.allowed)
                            if not broker_fresh:
                                st["action"] = "WAIT_BROKER_DATA"
                            elif quote_is_stale:
                                st["action"] = "QUOTE_STALE"
                            elif not bar_fresh:
                                st["action"] = "WAIT_FRESH_BARS"
                            elif not discovery_covered:
                                st['action'] = 'WAIT_DISCOVERY_CORPORATE_CHECK'
                            elif not runtime_audit.summary()["persistent"] and not cfg.paper:
                                st["action"] = "WAIT_PERSISTENT_STORAGE"
                            elif backup_health(STATE_DIR).get("configured") and not backup_health(STATE_DIR).get("restored"):
                                st["action"] = "WAIT_HISTORY_RESTORE"
                            elif runtime_audit.last_error:
                                st["action"] = "WAIT_MARKET_AUDIT"
                            elif not broker_history.enabled:
                                st["action"] = "WAIT_BROKER_ARCHIVE"
                            elif intelligence_enabled and (not intelligence.journal._enabled or intelligence.journal.last_error):
                                st["action"] = "WAIT_AUDIT_LOG"
                            elif corporate_actions_enabled and sym in corporate_action_blocked:
                                st["action"] = "CORPORATE_ACTION_BLOCK"
                                st["debug"]["corporate_actions"] = corporate_action_blocked.get(sym, [])
                            elif dynamic_universe_enabled and sym not in active_universe_set:
                                st["action"] = "WAIT_UNIVERSE"
                            elif entry_close_window:
                                st["action"] = f"WAIT_CLOSE:{minutes_to_close:.1f}m"
                            elif intelligence_enabled and not bool(intel.get("entry_allowed")):
                                _sector_gate = bool((intel.get("sector_confirmation") or {}).get("ok", True)) or effective_strategy == "meanrev"
                                if bool(intel.get("event_blackout")):
                                    st["action"] = "WAIT_EVENT_BLACKOUT"
                                elif bool(intel.get("risk_veto")):
                                    st["action"] = "WAIT_RISK_VETO"
                                elif float(intel.get("score", 0) or 0) < intelligence_entry_score:
                                    st["action"] = f"WAIT_SCORE:{float(intel.get('score', 0)):.0f}/{intelligence_entry_score:.0f}"
                                elif not _sector_gate:
                                    _sec = intel.get("sector_confirmation") or {}
                                    st["action"] = f"WAIT_SECTOR:{float(_sec.get('score', 0) or 0):+.1f}"
                                else:
                                    st["action"] = f"WAIT_INTEL:{float(intel.get('score', 0)):.0f}"
                            elif profit_engine_enabled and (profit_plan is None or not bool(profit_plan.allowed)):
                                if profit_plan is None:
                                    st["action"] = "WAIT_EDGE"
                                else:
                                    _p_gate = getattr(profit_plan, "probability_tp_before_sl", profit_plan.probability_up)
                                    _edge_reason = str(getattr(profit_plan, "reason", "WAIT_EDGE") or "WAIT_EDGE").replace("WAIT_", "")
                                    st["action"] = f"WAIT_EDGE_{_edge_reason}:{_p_gate*100:.0f}%/{profit_plan.expected_value_bps:+.0f}bp"
                            elif (not cfg.paper and profit_engine_enabled and profit_plan is not None
                                  and not allow_unvalidated_live and profit_plan.calibration_samples < min_live_calibration_samples):
                                st["action"] = f"WAIT_VALIDATION:{profit_plan.calibration_samples:.0f}/{min_live_calibration_samples:.0f}"
                            elif entry_require_signal_reset and execution_guard.entry_blocked("STOCK", sym):
                                st["action"] = "WAIT_NEW_SIGNAL"
                            elif quote_is_stale:
                                st["action"] = "QUOTE_STALE"
                            elif ai_stock_enabled and not ai_entry['allowed']:
                                st['action']=ai_entry['state']
                            elif ai_stock_enabled and not v7_policy.stock_admission(ai_entry,regular_market_open,profit_plan,entry_mode=ai_entry_mode):
                                st['action']=('WAIT_PAPER_PLAN' if ai_entry_mode=='legacy_paper_research' else 'WAIT_AI_STRICT_PAPER_ENTRY')
                            elif not confirmed:
                                st["action"] = "WAIT_ENTRY_CONFIRMATION"
                            elif state_disk["new_entries_blocked"]:
                                st["action"] = "STORAGE_BUDGET_GUARD"
                            elif usage_entry_blocked:
                                st["action"] = "RENDER_USAGE_GUARD"
                            elif risk_blocked:
                                st["action"] = "RISK_BLOCKED"
                            elif skip_if_open_order and has_open_order_for_symbol(orders, sym):
                                st["action"] = "OPEN_ORDER"
                            elif recent_filled_stop_count(orders, sym, stock_loss_streak_window_sec) >= stock_loss_streak_count:
                                st["action"] = f"LOSS_COOLDOWN:{stock_loss_streak_cooldown_sec//60}m"
                            elif recent_group_stop_count(orders, current_group, stock_loss_streak_window_sec) >= stock_group_loss_streak_count:
                                st["action"] = f"GROUP_LOSS_COOLDOWN:{current_group}"
                            elif now_ts - last_trade_ts.get(sym, 0) < cooldown_sec:
                                st["action"] = "COOLDOWN"
                            elif max_spread_usd > 0 and st["spread"] is not None and float(st["spread"]) > max_spread_usd:
                                st["action"] = "SPREAD_TOO_WIDE"
                            elif max_spread_bps > 0 and float(st["debug"].get("spread_bps", 0.0) or 0.0) > max_spread_bps:
                                st["action"] = "SPREAD_BPS_TOO_WIDE"
                            elif open_position_count >= max_positions:
                                st["action"] = "MAX_POSITIONS"
                            elif max_positions_per_group > 0 and same_group_count >= max_positions_per_group:
                                st["action"] = f"GROUP_LIMIT:{current_group}"
                            elif qty < 1:
                                st["action"] = "SIZE_TOO_SMALL"
                            else:
                                if not trend_risk.legacy_entries_enabled():
                                    # Trend is the core strategy: this engine only collects data.
                                    st["action"] = trend_risk.LEGACY_DATA_ONLY_ACTION
                                    symbols_state[sym] = st
                                    continue
                                if not entry_control_allows(safe_read_json(CONTROL_PATH, {}), "STOCK", market_mode, research_entry=profit_plan is not None and profit_plan.entry_policy != "strict"):
                                    st["action"] = "WAIT_CONTROL_CHANGED"
                                    symbols_state[sym] = st
                                    continue
                                if not quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"), time.time(), quote_stale_sec)["fresh"]:
                                    st["action"] = "QUOTE_STALE"
                                    symbols_state[sym] = st
                                    continue
                                if ai_stock_enabled:
                                    # Final AI check after the existing control/quote/risk checks.
                                    # Explicit policy selection, never automatic fallback.
                                    # All modes retain the selected plan, one-share cap and existing order guards.
                                    ai_entry=v7_policy.stock_pilot_decide('ENTRY',st,time.time())
                                    if not v7_policy.stock_admission(ai_entry,regular_market_open,profit_plan,entry_mode=ai_entry_mode):
                                        st['action']=ai_entry['state'] if not ai_entry['allowed'] else ('WAIT_PAPER_PLAN' if ai_entry_mode=='legacy_paper_research' else 'WAIT_AI_STRICT_PAPER_ENTRY')
                                        symbols_state[sym]=st
                                        continue
                                    qty=min(qty,1.0)
                                plan_to_save = profit_plan.to_dict() if profit_plan is not None else {
                                    "take_profit_pct": take_profit_pct, "stop_loss_pct": stop_loss_pct,
                                    "trailing_activate_pct": trailing_activate_pct, "trailing_stop_pct": trailing_stop_pct,
                                    "qty": qty, "expected_value_bps": None, "probability_up_pct": None,
                                }
                                if ai_stock_enabled:
                                    plan_to_save.update(qty=qty,stock_entry_mode=ai_entry_mode)
                                    if ai_entry_mode=='guarded':
                                        plan_to_save.update(ai_stock_pilot={'mode':'AI_PAPER_GUARDED','model_id':ai_entry['model_id'],'p':ai_entry['p']})
                                broker_bracket = False
                                # Use a unique client id for audit/reconciliation, while the persistent latch
                                # prevents a filled/quickly-closed trade from re-entering on the same stale signal.
                                from execution_guard import make_entry_client_order_id as _make_entry_cid
                                _p_tp = getattr(profit_plan, "probability_tp_before_sl", 0.0) if profit_plan is not None else 0.0
                                _ev = getattr(profit_plan, "expected_value_bps", 0.0) if profit_plan is not None else 0.0
                                entry_cid = _make_entry_cid(
                                    sym, strategy=effective_strategy, score=float(intel.get("score") or 0.0),
                                    p_tp=float(_p_tp or 0.0), ev_bps=float(_ev or 0.0),
                                    global_risk=float(intel.get("global_risk") or 0.0),
                                )
                                if regular_market_open:
                                    if broker_bracket_enabled and profit_engine_enabled and profit_plan is not None:
                                        ref_price = float(st.get("ask") or st.get("price") or 0)
                                        if ref_price <= 0:
                                            st["action"] = "WAIT_PRICE"
                                            symbols_state[sym] = st
                                            continue
                                        tp_price = ref_price * (1.0 + float(profit_plan.take_profit_pct))
                                        stop_price = ref_price * (1.0 - float(profit_plan.stop_loss_pct))
                                        execution_guard.block_entry("STOCK", sym, "entry_submitting", entry_cid)
                                        entry_response = api.submit_bracket_order(sym, qty, tp_price, stop_price, tif="day", client_order_id=entry_cid)
                                        broker_bracket = True
                                    else:
                                        execution_guard.block_entry("STOCK", sym, "entry_submitting", entry_cid)
                                        entry_response = api.submit_order(sym, "buy", qty, tif="day", client_order_id=entry_cid)
                                else:
                                    if not extended_session_open or not st.get("ask"):
                                        st["action"] = "WAIT_EXTENDED_QUOTE"
                                        symbols_state[sym] = st
                                        continue
                                    buy_limit = float(st["ask"]) * (1.0 + extended_limit_buffer_bps / 10000.0)
                                    execution_guard.block_entry("STOCK", sym, "entry_submitting", entry_cid)
                                    entry_response = api.submit_order(
                                        sym, "buy", qty, tif="day", order_type="limit",
                                        limit_price=buy_limit, extended_hours=True, client_order_id=entry_cid,
                                    )
                                execution_guard.block_entry("STOCK", sym, "entry_submitted", entry_cid)
                                plan_to_save.update({
                                    "broker_bracket": broker_bracket,
                                    "created_at": utc_now_iso(),
                                    "entry_reference_price": float(st.get("ask") or st.get("price") or 0),
                                    "strategy": effective_strategy,
                                    "entry_client_order_id": entry_cid,
                                    "order_id": (entry_response or {}).get("id"),
                                    "entry_group_id": (entry_response or {}).get("group_id"),
                                    "entry_group_role": (entry_response or {}).get("group_role"),
                                    "entry_filled_at": (entry_response or {}).get("filled_at"),
                                    "confirmed_qty": float((entry_response or {}).get("filled_qty") or 0),
                                })
                                trade_plans[pkey] = plan_to_save
                                save_trade_plans(trade_plans)
                                popup_trade(f"BUY {sym} x{qty:g}")
                                last_trade_ts[sym] = now_ts
                                st["action"] = f"BUY {qty:g}" + (" BRACKET" if broker_bracket else "")
                                notes.append(
                                    f"AUTO {strategy_mode.upper()} BUY {sym} x{qty:g} intel={float(intel.get('score', 0)):.1f} "
                                    f"p={plan_to_save.get('probability_up_pct')} ev={plan_to_save.get('expected_value_bps')}bps "
                                    f"tp={float(plan_to_save.get('take_profit_pct',0))*100:.2f}% sl={float(plan_to_save.get('stop_loss_pct',0))*100:.2f}%"
                                )
                                if intelligence_enabled:
                                    intel_log = intelligence_with_plan(intel, plan_to_save)
                                    intel_log.update({
                                        "bot_version": runtime_bot_version(), "event_type": "ENTRY",
                                        "client_order_id": entry_cid, "position_qty": qty,
                                        "spread_bps": st.get("debug", {}).get("spread_bps"),
                                        "quote_age_sec": st.get("debug", {}).get("quote_age_sec"),
                                        "order_id": (entry_response or {}).get("id"),
                                        "group_id": (entry_response or {}).get("group_id"),
                                        "group_role": (entry_response or {}).get("group_role"),
                                        "context_json": {"debug": st.get("debug"), "plan": plan_to_save,
                                                         "bid": st.get("bid"), "ask": st.get("ask"),
                                                         "settings": {k: control.get(k) for k in ("stock_entry_confirm_sec", "max_hold_sec", "intelligence_entry_score", "activity_profile")}},
                                    })
                                    intelligence.record_decision(sym, "STOCK", st.get("price"), sig, st["action"], intel_log)
                                positions_map[sym] = {"symbol": sym, "qty": str(qty), "avg_entry_price": str(st.get("price") or 0)}
                        else:
                            st["action"] = "HOLD"

                    except Exception as e:
                        st["error"] = str(e)

                    symbols_state[sym] = st

                mark_phase('stock_execution')
                # Evidence capture follows decision evaluation, so SQLite work for
                # unrelated symbols does not age the quote before an order gate.
                for sym, row in analysis_rows.items():
                    st, pos, closes, effective_strategy, sig, intel, profit_plan, quote_is_stale_early = row
                    try:
                        if state_disk['telemetry_allowed'] and champion_challenger_enabled and sig > 0 and st.get("price") and not quote_is_stale_early and profit_plan is not None:
                            try:
                                _pd = profit_plan.to_dict()
                                _sector = intel.get("sector_confirmation") or {"ok": True, "score": 0.0}
                                research.submit_periodic(("shadow", "STOCK", sym), shadow_log_interval_sec, shadow_lab.observe,
                                    observed_at=utc_now_iso(), symbol=sym, price=float(st["price"]), signal=int(sig or 0), intel=intel, plan=_pd,
                                    router_mode=str(effective_strategy), sector=_sector,
                                    champion_allowed=bool(intel.get("entry_allowed")) and bool(_pd.get("strict_allowed")),
                                    bot_version=runtime_bot_version(), min_interval_sec=shadow_log_interval_sec,
                                )
                            except Exception as e:
                                st["debug"]["shadow_error"] = str(e)
                        # Never label a historical signal using an old/stale quote.
                        try:
                            if st.get("price") and not quote_is_stale_early:
                                research.submit_periodic(("shadow_outcome", "STOCK", sym), 30, shadow_lab.update_outcomes, sym, float(st["price"]), bars=bars_cache.get_bars(sym))
                        except Exception as e:
                            st["debug"]["shadow_outcome_error"] = str(e)

                        if intelligence_enabled and st.get("price") and not quote_is_stale_early:
                            research.submit_periodic(("learning", "STOCK", sym), 30, intelligence.update_learning_outcomes, sym, st.get("price"), bars=bars_cache.get_bars(sym))
                    except Exception as e:
                        st["debug"]["post_decision_audit_error"] = str(e)

            mark_phase('stock_telemetry_enqueue')
            # CRYPTO 24/7 -----------------------------------------------------
            crypto_quotes = {}
            if trade_crypto:
                if not crypto_symbols:
                    notes.append("Ingen crypto_symbols i control.json.")
                else:
                    if timeframe.strip().lower() in ('1min', '1t'):
                        merge_stream_bars(crypto_bars_cache, crypto_symbols, intelligence, limit, feed='crypto', expected_market='CRYPTO')
                    refresh_crypto = [s for s in crypto_symbols if crypto_bars_cache.needs_refresh(s, refresh_bars_every_sec)]
                    cold_crypto = [s for s in refresh_crypto if not crypto_bars_cache.get_closes(s)]
                    warm_crypto = [s for s in refresh_crypto if crypto_bars_cache.get_closes(s)]
                    if cold_crypto:
                        end_dt = utc_now()
                        start_dt = end_dt - timedelta(days=2)
                        for part in chunk(cold_crypto, min(50, bars_batch_size)):
                            try:
                                result = api.crypto_bars(part, timeframe, limit, start_dt.isoformat(), end_dt.isoformat())
                                for rsym, arr in (result or {}).items():
                                    if isinstance(arr, list):
                                        crypto_bars_cache.replace(rsym.upper(), arr, limit, timeframe=timeframe, feed='crypto')
                            except Exception as e:
                                notes.append(f"Crypto bars backfill feilet: {e}")
                    if warm_crypto and timeframe.strip().lower() in ("1min", "1t"):
                        for part in chunk(warm_crypto, min(100, bars_batch_size)):
                            try:
                                result = api.crypto_latest_bars(part) or {}
                                for rsym, bar in result.items():
                                    if isinstance(bar, dict):
                                        crypto_bars_cache.merge(rsym.upper(), [bar], limit, timeframe='1Min', feed='crypto')
                            except Exception as e:
                                notes.append(f"Crypto latest bars feilet: {e}")
                    elif warm_crypto:
                        end_dt = utc_now()
                        start_dt = end_dt - timedelta(days=2)
                        for part in chunk(warm_crypto, min(50, bars_batch_size)):
                            try:
                                result = api.crypto_bars(part, timeframe, limit, start_dt.isoformat(), end_dt.isoformat())
                                for rsym, arr in (result or {}).items():
                                    if isinstance(arr, list):
                                        crypto_bars_cache.replace(rsym.upper(), arr, limit, timeframe=timeframe, feed='crypto')
                            except Exception as e:
                                notes.append(f"Crypto bars refresh feilet: {e}")

                    crypto_quotes: Dict[str, Dict[str, Any]] = {}
                    for part in chunk(crypto_symbols, min(100, quotes_batch_size)):
                        try:
                            crypto_quotes.update(stream_quotes_first(part, intelligence, max(quote_stale_sec, 30),
                                lambda ss: crypto_quote_rest.fetch(ss,api.crypto_quotes_latest),
                                expected_feed='crypto', expected_market='CRYPTO'))
                        except Exception as e:
                            notes.append(f"Crypto quotes feilet: {e}")

                    crypto_quotes = merge_fresh_stream_quotes(
                        crypto_quotes, crypto_symbols, intelligence, max(quote_stale_sec, 30),
                        expected_feed='crypto', expected_market='CRYPTO',
                    )
                    mark_phase('crypto_data')
                    now_crypto_ts = time.time()
                    crypto_position_count = sum(
                        1 for p in (pos_raw if isinstance(pos_raw, list) else [])
                        if float(p.get("qty", 0) or 0) > 0
                        and (str(p.get("asset_class", "")).lower() == "crypto"
                             or str(p.get("exchange", "")).upper() == "CRYPTO"
                             or symbol_key(str(p.get("symbol", ""))) in {symbol_key(x) for x in crypto_symbols})
                    )

                    for sym in crypto_symbols:
                        st: Dict[str, Any] = {
                            "market": "CRYPTO", "price": None, "bid": None, "ask": None, "spread": None,
                            "quote_time": None, "signal": None, "pos_qty": 0, "avg_entry": None,
                            "action": "NONE", "error": "", "debug": {"session": "24/7"},
                        }
                        # Coins owned by the separate crypto trend engine are left
                        # entirely to it: no entries and no exits from this loop.
                        try:
                            from crypto_trend_paper import owned_symbols as _trend_owned
                            trend_owned = symbol_key(sym) in _trend_owned(STATE_DIR)
                        except Exception:
                            trend_owned = False
                        if trend_owned:
                            st["action"] = "TREND_ENGINE_OWNED"
                            symbols_state[sym] = st
                            continue
                        # Per-symbol initialization also covers exceptions before quote parsing.
                        quote_is_stale = True
                        try:
                            pos = position_for_symbol(positions_map, sym)
                            if pos:
                                st["pos_qty"] = float(pos.get("qty", 0) or 0)
                                st["avg_entry"] = float(pos.get("avg_entry_price", 0) or 0)

                            # Bars and previous symbols can take longer than quote TTL.
                            # Re-read the existing streaming cache at decision time.
                            current_quotes = merge_fresh_stream_quotes(crypto_quotes, [sym], intelligence, max(quote_stale_sec, 30),
                                                                       expected_feed='crypto', expected_market='CRYPTO')
                            q = current_quotes.get(sym) or current_quotes.get(sym.upper())
                            quote_age_ok = True
                            if isinstance(q, dict):
                                bp, ap = q.get("bp"), q.get("ap")
                                qt = q.get("t") or q.get("timestamp")
                                if bp is not None and float(bp) > 0:
                                    st["bid"] = float(bp)
                                if ap is not None and float(ap) > 0:
                                    st["ask"] = float(ap)
                                if st["bid"] is not None and st["ask"] is not None and float(st["ask"]) >= float(st["bid"]):
                                    st["spread"] = float(st["ask"]) - float(st["bid"])
                                    st["price"] = (float(st["bid"]) + float(st["ask"])) / 2.0
                                    if st["price"] > 0:
                                        st["debug"]["spread_bps"] = round(10000.0 * float(st["spread"]) / float(st["price"]), 3)
                                if qt is not None:
                                    st["quote_time"] = str(qt)
                                    qdt = parse_any_ts(qt)
                                    if qdt is not None and quote_stale_sec > 0:
                                        age = (utc_now() - qdt).total_seconds()
                                        st["debug"]["quote_age_sec"] = round(age, 3)
                                        if age > max(quote_stale_sec, 30):
                                            quote_age_ok = False

                            # Record freshness independently of whichever decision gate wins.
                            qh = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"),
                                              time.time(), max(quote_stale_sec, 30))
                            bh = bar_health(crypto_bars_cache.get_bars(sym), time.time(),
                                            timeframe_to_seconds(timeframe))
                            st["debug"].update({"quote_fresh": qh["fresh"], "quote_age_sec": qh["age_sec"],
                                                "quote_fresh_limit_sec": qh["limit_sec"],
                                                "bar_fresh": bh["fresh"], "bar_age_sec": bh["age_sec"],
                                                "bar_fresh_limit_sec": bh["limit_sec"],
                                                "effective_strategy": crypto_strategy_mode})
                            quote_is_stale = not qh["fresh"]
                            if quote_is_stale:
                                st["debug"]["stale_quote_ignored"] = True
                                st["debug"].pop("spread_bps", None)
                                st["bid"] = st["ask"] = st["spread"] = st["price"] = None
                            closes = crypto_bars_cache.get_closes(sym)
                            if closes and st["price"] is None:
                                st["price"] = closes[-1]
                            if not closes:
                                st["error"] = "No crypto bars"
                                st["action"] = "WAIT_DATA"
                                symbols_state[sym] = st
                                continue

                            sig, dbg = stock_signal_for_strategy(
                                crypto_strategy_mode, closes, st.get("price"), fast_sma, slow_sma,
                                hype_mom_n, min_mom_pct, min_move_pct, min_slope_pct, min_abs_slope,
                            )
                            st["debug"].update(dbg)
                            st["signal"] = sig

                            crypto_tier = 1 if symbol_key(sym) in crypto_tier1_symbols else 2
                            tier_score_threshold = intelligence_entry_score + (0.0 if crypto_tier == 1 else crypto_tier2_score_bonus)
                            tier_confirm_required = crypto_entry_confirm_bars + (0 if crypto_tier == 1 else crypto_tier2_confirm_bonus)
                            st["debug"]["crypto_tier"] = crypto_tier
                            st["debug"]["tier_score_threshold"] = tier_score_threshold

                            intel = v7_policy.score("CRYPTO",sym,closes,sig,st["debug"],activity_profile,
                                enabled=intelligence_enabled,entry_threshold=tier_score_threshold,
                                exit_threshold=intelligence_exit_score)
                            profit_plan = None
                            if profit_engine_enabled and st.get("price") and not quote_is_stale and bh["fresh"]:
                                try:
                                    profit_plan = v7_policy.plan(
                                        market="CRYPTO", symbol=sym, price=float(st["price"]), closes=closes,
                                        spread_bps=float(st["debug"].get("spread_bps", 0.0) or 0.0),
                                        intelligence=intel, strategy=crypto_strategy_mode, profile=activity_profile,
                                        account_equity=account_equity, base_crypto_notional=crypto_notional_usd,
                                        crypto_taker_fee_bps=crypto_taker_fee_bps,
                                        crypto_min_net_edge_bps=crypto_min_net_edge_bps,
                                        crypto_slippage_bps=crypto_slippage_bps,
                                        max_crypto_notional_usd=max_crypto_notional_usd,
                                        crypto_max_position_pct_equity=crypto_max_position_pct_equity,
                                        crypto_risk_pct_equity=crypto_risk_pct_equity,
                                        paper_research=paper_edge_research and sig > 0,
                                        crypto_tier=crypto_tier,
                                        crypto_tier2_ev_bonus_bps=crypto_tier2_ev_bonus_bps,
                                    )
                                    pd = profit_plan.to_dict()
                                    st["debug"].update({
                                        "prob_up_pct": pd.get("probability_up_pct"),
                                        "p_tp_before_sl_pct": pd.get("probability_tp_before_sl_pct"),
                                        "forecast_horizon_min": pd.get("horizon_min"),
                                        "probability_model": pd.get("probability_model"),
                                        "target_probability_validated": pd.get("target_probability_validated"),
                                        "research_quote_feed": "alpaca_crypto_us",
                                        "research_bar_feed": crypto_bars_cache.research_bar_feed(sym),
                                        "configured_hold_limit_sec": crypto_max_hold_sec,
                                        "research_bar_timeframe": timeframe,
                                        "ev_bps": pd.get("expected_value_bps"),
                                        "dynamic_tp_pct": pd.get("take_profit_pct"),
                                        "dynamic_sl_pct": pd.get("stop_loss_pct"),
                                        "research_trail_activate_pct": pd.get("trailing_activate_pct"),
                                        "research_trail_stop_pct": pd.get("trailing_stop_pct"),
                                        "research_plan_source": "planned_entry",
                                        "reward_risk": pd.get("reward_risk"),
                                        "estimated_rt_cost_bps": pd.get("estimated_cost_bps"),
                                        "planned_notional_usd": pd.get("notional_usd"),
                                        "profit_plan_reason": pd.get("reason"),
                                     "edge_policy": pd.get("entry_policy"),
                                     "strict_edge_allowed": pd.get("strict_allowed"),
                                     "strict_edge_reason": pd.get("strict_reason"),
                                     "research_minimum_ev_bps": pd.get("research_minimum_ev_bps"),
                                     "edge_thresholds": {k: pd.get(k) for k in ("minimum_direction_probability", "minimum_target_probability", "minimum_net_edge_bps", "minimum_reward_risk", "breakeven_target_probability", "calibration_samples", "target_probability_validated")},
                                    })
                                except Exception as e:
                                    st["debug"]["profit_engine_error"] = str(e)

                            if not armed or paused or kill:
                                st["action"] = "HOLD"
                                symbols_state[sym] = st
                                continue
                            if test_mode:
                                st["action"] = "TEST_MODE"
                                symbols_state[sym] = st
                                continue

                            # Recheck at decision time; earlier analytics may have taken time.
                            qh = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"),
                                              time.time(), max(quote_stale_sec, 30))
                            quote_is_stale = not qh["fresh"]
                            st["debug"]["quote_fresh"] = qh["fresh"]
                            st["debug"]["quote_age_sec"] = qh["age_sec"]
                            # Keep crypto shadow training evidence, including rejected entries.
                            # Challengers only write observations; they cannot submit orders.
                            if champion_challenger_enabled and st.get("price") and not quote_is_stale:
                                try:
                                    if state_disk['telemetry_allowed'] and sig > 0 and profit_plan is not None:
                                        research.submit_periodic(("shadow", "CRYPTO", sym), shadow_log_interval_sec, shadow_lab.observe,
                                            observed_at=utc_now_iso(), symbol=sym, price=float(st["price"]), signal=int(sig or 0),
                                            intel=intel, plan=profit_plan.to_dict(),
                                            router_mode=str(crypto_strategy_mode),
                                            sector={"ok": True, "score": 0.0},
                                            champion_allowed=bool(intel.get("entry_allowed")) and bool(profit_plan.strict_allowed),
                                            bot_version=runtime_bot_version(),
                                            min_interval_sec=shadow_log_interval_sec,
                                        )
                                    research.submit_periodic(("shadow_outcome", "CRYPTO", sym), 30, shadow_lab.update_outcomes, sym, float(st["price"]), bars=crypto_bars_cache.get_bars(sym))
                                except Exception as e:
                                    st["debug"]["shadow_crypto_error"] = str(e)
                            k = trade_plan_key("CRYPTO", sym)
                            saved_plan = trade_plans.get(k) if isinstance(trade_plans.get(k), dict) else {}

                            if time.time() - cached_positions["ts"] >= 15:
                                st["action"] = "WAIT_BROKER_DATA"
                                symbols_state[sym] = st
                                continue
                            pstate = position_state(st["pos_qty"], st.get("avg_entry"),
                                                    price=st.get("price"), require_price=True)
                            st["debug"]["position_state"] = pstate
                            if pstate == LONG:
                                avg_entry = float(st["avg_entry"])
                                live_price = float(st["price"])
                                pnl_pct = pct_change(avg_entry, live_price)
                                st["debug"]["position_pnl_pct"] = round(pnl_pct, 6)
                                if k not in position_seen_ts:
                                    position_seen_ts[k] = epoch(saved_plan.get("entry_filled_at") or saved_plan.get("created_at")) or now_crypto_ts
                                # Never advance trailing-stop state from a stale quote or bar.
                                peak = position_peak_price.get(k, avg_entry)
                                if not quote_is_stale:
                                    peak = max(peak, live_price)
                                    position_peak_price[k] = peak
                                held_sec = max(0.0, now_crypto_ts - position_seen_ts.get(k, now_crypto_ts))
                                st["debug"]["held_sec"] = int(held_sec)

                                active_plan = saved_plan or (profit_plan.to_dict() if profit_plan is not None else {})
                                tp_pct = max(0.0, float(active_plan.get("take_profit_pct", crypto_take_profit_pct) or crypto_take_profit_pct))
                                sl_pct = max(0.0, float(active_plan.get("stop_loss_pct", crypto_stop_loss_pct) or crypto_stop_loss_pct))
                                trail_activate = max(0.0, float(active_plan.get("trailing_activate_pct", crypto_trailing_activate_pct) or crypto_trailing_activate_pct))
                                trail_stop = max(0.0, float(active_plan.get("trailing_stop_pct", crypto_trailing_stop_pct) or crypto_trailing_stop_pct))
                                st["debug"]["active_tp_pct"] = round(tp_pct, 6)
                                st["debug"]["active_sl_pct"] = round(sl_pct, 6)
                                st["debug"]["research_trail_activate_pct"] = trail_activate
                                st["debug"]["research_trail_stop_pct"] = trail_stop
                                st["debug"]["research_plan_source"] = ("saved_entry" if saved_plan and all(
                                    k in saved_plan for k in ("take_profit_pct","stop_loss_pct","trailing_activate_pct","trailing_stop_pct"))
                                    else "unverified_plan")
                                st["debug"]["peak_price"] = peak

                                if entry_require_signal_reset and not execution_guard.entry_blocked("CRYPTO", sym):
                                    execution_guard.block_entry("CRYPTO", sym, "existing_position")

                                existing_exit = execution_guard.get_exit("CRYPTO", sym)
                                if existing_exit:
                                    action = execution_guard.advance_exit(
                                        api, orders, market="CRYPTO", symbol=sym, position_qty=float(st["pos_qty"]),
                                        reason=str(existing_exit.get("latest_reason") or existing_exit.get("reason") or "PENDING_EXIT"),
                                    )
                                    st["action"] = action
                                    if action == "EXIT_RECONCILE_REQUIRED":
                                        notes.append(f"ORDER RECONCILE REQUIRED {sym}")
                                    symbols_state[sym] = st
                                    continue

                                exit_reason = ""
                                soft_reason = ""
                                if quote_is_stale:
                                    # A last-bar fallback is not an executable quote. Pending
                                    # exits were reconciled above; time-based exits still apply.
                                    if crypto_max_hold_sec > 0 and held_sec >= crypto_max_hold_sec:
                                        exit_reason = "MAX_HOLD"
                                    else:
                                        st["action"] = "QUOTE_STALE_HOLD"
                                        symbols_state[sym] = st
                                        continue
                                elif tp_pct > 0 and pnl_pct >= tp_pct:
                                    exit_reason = "TAKE_PROFIT"
                                elif sl_pct > 0 and pnl_pct <= -sl_pct:
                                    exit_reason = "STOP_LOSS"
                                elif (trail_stop > 0 and trail_activate > 0
                                      and peak >= avg_entry * (1.0 + trail_activate)
                                      and live_price <= peak * (1.0 - trail_stop)):
                                    exit_reason = "TRAILING_STOP"
                                elif crypto_max_hold_sec > 0 and held_sec >= crypto_max_hold_sec:
                                    exit_reason = "MAX_HOLD"
                                elif not exit_reason:
                                    soft_reason = v7_policy.soft_exit_reason("CRYPTO",intel,sig,intelligence_enabled)

                                soft_key = f"CRYPTO:{sym}"
                                if soft_reason and not exit_reason:
                                    prior = soft_exit_since.get(soft_key)
                                    if not prior or prior[0] != soft_reason:
                                        soft_exit_since[soft_key] = (soft_reason, now_crypto_ts)
                                        prior = soft_exit_since[soft_key]
                                    soft_age = max(0.0, now_crypto_ts - prior[1])
                                    if held_sec >= soft_exit_min_hold_sec and soft_age >= soft_exit_confirm_sec:
                                        exit_reason = soft_reason
                                    else:
                                        st["action"] = f"CONFIRM_EXIT:{soft_reason}"
                                else:
                                    soft_exit_since.pop(soft_key, None)

                                if soft_reason and not exit_reason:
                                    symbols_state[sym] = st
                                    continue

                                if exit_reason:
                                    action = execution_guard.advance_exit(
                                        api, orders, market="CRYPTO", symbol=sym, position_qty=float(st["pos_qty"]),
                                        reason=exit_reason,
                                    )
                                    popup_trade(f"CRYPTO EXIT {sym} ({exit_reason})")
                                    last_trade_ts[k] = now_crypto_ts
                                    st["action"] = action
                                    notes.append(f"CRYPTO EXIT {sym} reason={exit_reason} state={action} pnl={pnl_pct:.4%}")
                                    if intelligence_enabled:
                                        intel_log = intelligence_with_plan(intel, active_plan)
                                        intelligence.record_decision(sym, "CRYPTO", st.get("price"), sig, action, intel_log)
                                    symbols_state[sym] = st
                                    continue

                                if quote_is_stale:
                                    st["action"] = "QUOTE_STALE_HOLD"
                                    symbols_state[sym] = st
                                    continue
                            elif pstate != FLAT:
                                # Same hold as stocks; Alpaca crypto cannot be shorted.
                                hold_non_flat_position(
                                    st, pstate, market="CRYPTO", symbol=sym, guard=execution_guard,
                                    advance_existing_exit=lambda: execution_guard.advance_exit(
                                        api, orders, market="CRYPTO", symbol=sym, position_qty=float(st["pos_qty"]),
                                        reason=str((execution_guard.get_exit("CRYPTO", sym) or {}).get("latest_reason") or "PENDING_EXIT"),
                                    ),
                                )
                                if st["action"] == "EXIT_RECONCILE_REQUIRED":
                                    notes.append(f"ORDER RECONCILE REQUIRED {sym}")
                                symbols_state[sym] = st
                                continue
                            else:
                                position_peak_price.pop(k, None)
                                position_seen_ts.pop(k, None)
                                soft_exit_since.pop(f"CRYPTO:{sym}", None)
                                if execution_guard.get_exit("CRYPTO", sym):
                                    execution_guard.advance_exit(
                                        api, orders, market="CRYPTO", symbol=sym, position_qty=0.0, reason="POSITION_CLOSED",
                                    )
                                if sig <= 0 and entry_require_signal_reset and not has_open_order_for_symbol(orders, sym) and not execution_guard.get_exit("CRYPTO", sym):
                                    execution_guard.rearm_entry("CRYPTO", sym)
                                if k in trade_plans and not has_open_order_for_symbol(orders, sym) and not execution_guard.get_exit("CRYPTO", sym):
                                    trade_plans.pop(k, None)
                                    save_trade_plans(trade_plans)
                                    saved_plan = {}

                            if sig > 0 and entry_position_allowed(pstate):
                                spread_bps = float(st["debug"].get("spread_bps", 0.0) or 0.0)
                                confirmations = 1
                                if crypto_strategy_mode == "scalp":
                                    confirmations = crypto_long_confirmations(
                                        closes, st.get("price"), fast_sma, slow_sma, hype_mom_n,
                                        min_mom_pct, min_move_pct, min_slope_pct, tier_confirm_required,
                                    )
                                st["debug"]["entry_confirmations"] = confirmations
                                st["debug"]["entry_confirmations_required"] = tier_confirm_required

                                if not broker_fresh:
                                    st["action"] = "WAIT_BROKER_DATA"
                                elif quote_is_stale:
                                    st["action"] = "QUOTE_STALE"
                                elif not bh["fresh"]:
                                    st["action"] = "WAIT_FRESH_BARS"
                                elif not broker_history.enabled:
                                    st["action"] = "WAIT_BROKER_ARCHIVE"
                                elif backup_health(STATE_DIR).get("configured") and not backup_health(STATE_DIR).get("restored"):
                                    st["action"] = "WAIT_HISTORY_RESTORE"
                                elif not runtime_audit.summary()["persistent"] and not cfg.paper:
                                    st["action"] = "WAIT_PERSISTENT_STORAGE"
                                elif intelligence_enabled and not bool(intel.get("entry_allowed")):
                                    if bool(intel.get("event_blackout")):
                                        st["action"] = "WAIT_EVENT_BLACKOUT"
                                    elif bool(intel.get("risk_veto")):
                                        st["action"] = "WAIT_RISK_VETO"
                                    elif float(intel.get("score", 0) or 0) < tier_score_threshold:
                                        st["action"] = f"WAIT_SCORE:{float(intel.get('score', 0)):.0f}/{tier_score_threshold:.0f}"
                                    else:
                                        st["action"] = f"WAIT_INTEL:{float(intel.get('score', 0)):.0f}"
                                elif (profit_engine_enabled and profit_plan is not None and crypto_tier == 2
                                      and not (paper_edge_research and profit_plan.entry_policy == "paper_crypto_positive_edge" and profit_plan.allowed)
                                      and float(profit_plan.expected_value_bps or -999.0) < (crypto_min_net_edge_bps + crypto_tier2_ev_bonus_bps)):
                                    st["action"] = f"WAIT_TIER2_EDGE:{profit_plan.expected_value_bps:+.0f}bp"
                                elif profit_engine_enabled and (profit_plan is None or not bool(profit_plan.allowed)):
                                    if profit_plan is None:
                                        st["action"] = "WAIT_EDGE"
                                    else:
                                        _reason = str(profit_plan.reason or "WAIT_EDGE").replace("WAIT_", "")
                                        st["action"] = f"WAIT_EDGE_{_reason}:{profit_plan.probability_tp_before_sl*100:.0f}%/{profit_plan.expected_value_bps:+.0f}bp"
                                elif (not cfg.paper and profit_engine_enabled and profit_plan is not None
                                      and not allow_unvalidated_live and profit_plan.calibration_samples < min_live_calibration_samples):
                                    st["action"] = f"WAIT_VALIDATION:{profit_plan.calibration_samples:.0f}/{min_live_calibration_samples:.0f}"
                                elif entry_require_signal_reset and execution_guard.entry_blocked("CRYPTO", sym):
                                    st["action"] = "WAIT_NEW_SIGNAL"
                                elif quote_is_stale:
                                    st["action"] = "QUOTE_STALE"
                                elif state_disk["new_entries_blocked"]:
                                    st["action"] = "STORAGE_BUDGET_GUARD"
                                elif usage_entry_blocked:
                                    st["action"] = "RENDER_USAGE_GUARD"
                                elif risk_blocked:
                                    st["action"] = "RISK_BLOCKED"
                                elif skip_if_open_order and has_open_order_for_symbol(orders, sym):
                                    st["action"] = "OPEN_ORDER"
                                elif now_crypto_ts - last_trade_ts.get(k, 0) < crypto_cooldown_sec:
                                    st["action"] = "COOLDOWN"
                                elif crypto_strategy_mode == "scalp" and confirmations < tier_confirm_required:
                                    st["action"] = "WAIT_CONFIRM"
                                elif crypto_max_spread_bps > 0 and spread_bps > crypto_max_spread_bps:
                                    st["action"] = "SPREAD_BPS_TOO_WIDE"
                                elif crypto_position_count >= crypto_max_positions:
                                    st["action"] = "MAX_CRYPTO_POSITIONS"
                                else:
                                    if not trend_risk.legacy_entries_enabled():
                                        # Trend is the core strategy: this engine only collects data.
                                        st["action"] = trend_risk.LEGACY_DATA_ONLY_ACTION
                                        symbols_state[sym] = st
                                        continue
                                    if not entry_control_allows(safe_read_json(CONTROL_PATH, {}), "CRYPTO", market_mode, research_entry=profit_plan is not None and profit_plan.entry_policy != "strict"):
                                        st["action"] = "WAIT_CONTROL_CHANGED"
                                        symbols_state[sym] = st
                                        continue
                                    entry_quote_health = quote_health(st.get("bid"), st.get("ask"), st.get("quote_time"), time.time(), max(quote_stale_sec, 30))
                                    if not entry_quote_health["fresh"]:
                                        st["action"] = "QUOTE_STALE"
                                        symbols_state[sym] = st
                                        continue
                                    notional = float(profit_plan.notional_usd) if profit_engine_enabled and profit_plan is not None else crypto_notional_usd
                                    if crypto_tier == 2:
                                        notional *= crypto_tier2_notional_factor
                                    if not math.isfinite(notional) or notional < 10.0:
                                        st["action"] = "SIZE_TOO_SMALL"
                                        symbols_state[sym] = st
                                        continue
                                    from execution_guard import make_client_order_id as _make_cid
                                    entry_cid = _make_cid("tbe-", "CRYPTO", sym)
                                    execution_guard.block_entry("CRYPTO", sym, "entry_submitting", entry_cid)
                                    entry_observed_at = utc_now_iso()
                                    entry_response = api.submit_notional_order(sym, "buy", notional, tif="gtc", order_type="market", client_order_id=entry_cid)
                                    execution_guard.block_entry("CRYPTO", sym, "entry_submitted", entry_cid)
                                    plan_to_save = profit_plan.to_dict() if profit_plan is not None else {
                                        "take_profit_pct": crypto_take_profit_pct, "stop_loss_pct": crypto_stop_loss_pct,
                                        "trailing_activate_pct": crypto_trailing_activate_pct, "trailing_stop_pct": crypto_trailing_stop_pct,
                                        "notional_usd": notional, "expected_value_bps": None, "probability_up_pct": None,
                                    }
                                    plan_to_save["notional_usd"] = notional
                                    plan_to_save["crypto_tier"] = crypto_tier
                                    plan_to_save.update({"broker_bracket": False, "created_at": utc_now_iso(), "strategy": crypto_strategy_mode,
                                                         "entry_client_order_id": entry_cid, "order_id": (entry_response or {}).get("id"),
                                                         "entry_filled_at": (entry_response or {}).get("filled_at")})
                                    trade_plans[k] = plan_to_save
                                    save_trade_plans(trade_plans)
                                    popup_trade(f"CRYPTO BUY {sym} ${notional:.0f}")
                                    last_trade_ts[k] = now_crypto_ts
                                    st["action"] = f"BUY ${notional:.0f}"
                                    notes.append(
                                        f"CRYPTO {crypto_strategy_mode.upper()} BUY {sym} ${notional:.2f} "
                                        f"cost={plan_to_save.get('estimated_cost_bps')}bps ev={plan_to_save.get('expected_value_bps')}bps "
                                        f"p={plan_to_save.get('probability_up_pct')}% intel={float(intel.get('score', 0)):.1f}"
                                    )
                                    if intelligence_enabled:
                                        intel_log = crypto_entry_journal_record(intel, st, plan_to_save, entry_response, entry_cid, entry_quote_health)
                                        intelligence.record_decision(sym, "CRYPTO", st.get("price"), sig, st["action"], intel_log, observed_at=entry_observed_at)
                                    crypto_position_count += 1
                            else:
                                st["action"] = "QUOTE_STALE" if quote_is_stale and entry_position_allowed(pstate) else "HOLD"
                        except Exception as e:
                            st["error"] = str(e)
                        symbols_state[sym] = st

            # Labels are historical completed minute bars, not the current
            # quote. Do not starve older outcomes when an entry/exit branch
            # continues early or a quote is stale. Provenance remains strict.
            # Pace before copying the bounded cache; no extra market requests.
            if (intelligence_enabled and trade_crypto and state_disk['telemetry_allowed']
                    and timeframe.strip().lower() in ('1min','1m','1t')
                    and time.monotonic()-last_crypto_outcomes_submit>=30):
                last_crypto_outcomes_submit=time.monotonic()
                from trade_health import submit_crypto_outcomes
                submit_crypto_outcomes(research,intelligence,crypto_bars_cache,crypto_symbols,limit)
            if (trade_crypto and state_disk['telemetry_allowed']
                    and timeframe.strip().lower() in ('1min','1m','1t')
                    and time.monotonic()-last_crypto_audit_submit>=60):
                last_crypto_audit_submit=time.monotonic()
                research.submit_periodic(('capture_bars','crypto'),60,runtime_audit.capture_bars,
                    {ss:crypto_bars_cache.audit_bars(ss,'crypto') for ss in crypto_symbols},'crypto')
            mark_phase("crypto_execution")
            # Reuse the existing provenance-checked minute cache for the
            # world panel. No extra network requests or changes to trade gates.
            if intelligence_enabled and time.monotonic()-last_crypto_context_update>=30:
                last_crypto_context_update=time.monotonic()
                try:
                    context=intelligence.refresh_crypto_context(crypto_bars_cache.research_bars,quotes=crypto_quotes)
                    print("CRYPTO_WORLD_COVERAGE "+json.dumps({k:context[k] for k in (
                        "configured_count","displayed_count","fresh_quotes","complete_returns")},sort_keys=True),flush=True)
                except Exception as exc:
                    print("CRYPTO_WORLD_DEFERRED "+type(exc).__name__,flush=True)
            # A bounded research companion has no broker or order interface.
            # Sample after execution, without changing the champion's inputs.
            if time.monotonic()-last_market_learning>=5:
                last_market_learning=time.monotonic()
                try:
                    if cfg.paper is True and cfg.trading_base.rstrip('/')=='https://paper-api.alpaca.markets':
                        events=market_learning.tick(time.time(),symbols_state,crypto_bars_cache.research_bars,
                            paper=True,enabled=bool(trade_crypto and timeframe.strip().lower() in ('1min','1m','1t')),
                            storage_allowed=state_disk['telemetry_allowed'])
                        for event in events:
                            print('INDEPENDENT_MARKET_WINDOW '+json.dumps(event,allow_nan=False,separators=(',',':')),flush=True)
                except Exception as exc:
                    print('INDEPENDENT_MARKET_DEFERRED '+type(exc).__name__,flush=True)
            # Don't copy cache rows or enqueue a known storage-deferred task
            # on every execution cycle. Respect minute/feed provenance.
            if ((state_disk['small_research_allowed'] or state_disk['telemetry_allowed'])
                    and trade_crypto and timeframe.strip().lower() in ('1min','1m','1t')
                    and time.monotonic()-last_research_cache_submit>=300):
                last_research_cache_submit=time.monotonic()
                try:
                    research.submit_periodic("persist_candles",300,persist_candles,STATE_DIR,
                        {ss:crypto_bars_cache.research_bars(ss,4096) for ss in RESEARCH_SYMBOLS})
                except (OSError,ValueError):
                    pass

            # V4.4 training journal: persist actionable WAIT/BUY/EXIT states periodically,
            # not only order submissions. This makes EV/score threshold analysis possible.
            if state_disk['telemetry_allowed'] and intelligence_enabled and (time.time() - last_decision_snapshot_ts >= decision_log_interval_sec):
                for _sym, _st in symbols_state.items():
                    try:
                        _action = str(_st.get("action") or "")
                        _sig = _st.get("signal")
                        _posq = float(_st.get("pos_qty") or 0)
                        if _action == "TREND_ENGINE_OWNED":
                            continue  # the trend engine keeps its own compact records
                        actionable = (_sig not in (None, 0, "0")) or _posq > 0 or (_action and _action not in {"NONE", "HOLD", "WAIT_MARKET", "QUOTE_STALE", "QUOTE_STALE_HOLD"})
                        if actionable and _st.get("price"):
                            _candidate_intel = intelligence_from_status(_st)
                            _world_at_decision = dict(intelligence.world)
                            _candidate_intel["context_json"].update({
                                "world_asof": _world_at_decision.get("asof"),
                                "event_ids": [e["id"] for e in _world_at_decision.get("events", [])[:12]],
                            })
                            research.submit(("snapshot", _sym), intelligence.record_decision, _sym, str(_st.get("market") or "STOCK"), _st.get("price"), int(_sig or 0), _action or "OBSERVE", _candidate_intel, force=True, observed_at=utc_now_iso())
                    except Exception:
                        pass
                last_decision_snapshot_ts = time.time()

            if render_usage_policy in {"WARN", "SAVE", "STRONG", "HARD", "OVER"}:
                _pct = render_usage.get("percent") if isinstance(render_usage, dict) else None
                notes.append(
                    f"Render usage guard {render_usage_policy}"
                    + (f" ({float(_pct):.1f}%)" if isinstance(_pct, (int, float)) else "")
                    + (" - gamle motorens nye kjøp blokkert (trendmotorene er ikke berørt)" if usage_entry_blocked else "")
                )

            # Compact blocker telemetry: makes it obvious why positive signals do not trade.
            blocker_counts: Dict[str, int] = {}
            positive_signal_count = 0
            for _st in symbols_state.values():
                try:
                    if int(_st.get("signal") or 0) > 0:
                        positive_signal_count += 1
                        _a = str(_st.get("action") or "NONE")
                        _base = _a.split(":", 1)[0]
                        blocker_counts[_base] = blocker_counts.get(_base, 0) + 1
                except Exception:
                    pass
            blocker_top = sorted(blocker_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            from trade_health import rank_gate_summary
            rank_audit = rank_gate_summary(symbols_state)
            from trade_health import edge_admission_summary
            edge_admission = edge_admission_summary(symbols_state)
            confirmation_audit = {s: dict(st["debug"]["entry_confirmation"]) for s, st in symbols_state.items()
                                  if st.get("action") == "WAIT_ENTRY_CONFIRMATION" and st.get("debug", {}).get("entry_confirmation")}
            crypto_blockers = {}
            for st in symbols_state.values():
                if st.get("market") == "CRYPTO" and int(st.get("signal") or 0) > 0:
                    reason = str(st.get("action") or "NONE").split(":", 1)[0]
                    crypto_blockers[reason] = crypto_blockers.get(reason, 0) + 1
            trade_activity = order_activity(flatten_orders(orders), time.time(), broker_fresh,
                                            history_may_be_capped=len(orders) >= 500)

            # Presentation only: never add historical symbols or P/L to the
            # strategy universe, execution state, or eligibility calculations.
            try:
                display_symbols, symbol_pnl_meta = dashboard_symbol_pnl(
                    symbols_state, broker_history.symbol_pnl_snapshot(), pos_raw,
                    cached_positions.get("ts"),
                    positions_reconciled=not broker_history.reconcile_needed.is_set(),
                    crypto_symbols=crypto_symbols, poll_sec=poll_sec,
                )
            except Exception as exc:
                # A reporting problem must not interrupt existing position exits.
                display_symbols = symbols_state
                symbol_pnl_meta = {"status": "UNAVAILABLE", "asof": None,
                                   "reason": "PRESENTATION_" + type(exc).__name__}

            mark_phase("telemetry_enqueue")
            # Read the existing bounded model slot independently of pilot opt-in.
            # No separate worker, trial, broker request or order authority.
            pilot_status=ai_stock.status(time.time())
            if time.monotonic()-last_heartbeat_ts>=60:
                try:
                    from v7_decision_adapter import read_live_decisions
                    v7_decision_status=read_live_decisions(
                        STATE_DIR,symbols_state,time.time(),control,
                        paper=cfg.paper is True and str(cfg.trading_base).rstrip('/')=='https://paper-api.alpaca.markets')
                except Exception as exc:
                    v7_decision_status={'state':'UNAVAILABLE','error_type':type(exc).__name__,
                                        'order_authority':False,'activation_ready':False}
            out = {
                "cycle_id": cycle_id,
                "phase_seconds": phases,
                "research_worker": research.summary(),
                "research_worker_details": research.details(),
                "version": runtime_bot_version(),
                "build_id": os.getenv("RENDER_GIT_COMMIT", "local")[:12],
                "paper": cfg.paper,
                "auth_ok": True,
                "engine_state": "RUNNING",
                "armed": armed,
                "paused": paused,
                "kill": kill,
                "extended_hours": extended,
                "auto_extended": bool(extended),
                "market_mode": market_mode,
                "activity_profile": activity_profile,
                "control_revision": control.get("control_revision"),
                "stock_session": stock_session,
                "crypto_24_7": bool(trade_crypto),
                "test_mode": test_mode,
                "strategy_mode": strategy_mode,
                "crypto_strategy_mode": crypto_strategy_mode,
                "last_update": utc_now_iso(),
                "day_pnl_usd": round(day_pnl, 2),
                "profit_summary": profit_summary,
                "symbol_pnl": symbol_pnl_meta,
                "risk_blocked": risk_blocked,
                "intelligence": intelligence.summary(crypto_states=symbols_state if trade_crypto else None)
                    if intelligence_enabled else {"enabled": False},
                "paper_ai_stock_pilot":pilot_status,
                "v7_decision_adapter":v7_decision_status,
                "v7_policy_coordinator":v7_policy.status(),
                "independent_market_learning":market_learning.report(),
                "profit_engine": {
                    "enabled": bool(profit_engine_enabled),
                    "version": runtime_bot_version(),
                    "broker_brackets": bool(broker_bracket_enabled),
                    "journal": "learning_v3.sqlite",
                    "calibration": profit_engine.calibration_summary("STOCK"),
                    "crypto_calibration": profit_engine.calibration_summary("CRYPTO"),
                },
                "trade_activity": trade_activity,
                "order_audit": order_audit(flatten_orders(orders), pos_raw, time.time(), broker_fresh),
                "cycle_duration_sec": round(time.time()-loop_start, 2),
                "entry_diagnostics": {
                    "bulk_telemetry_deferred": not state_disk['telemetry_allowed'],
                    "positive_signals": positive_signal_count,
                    "rank_audit": rank_audit,
                    "confirmation_audit": confirmation_audit,
                    "edge_admission": edge_admission,
                    "stock_research_target": stock_research_target,
                    "paper_edge_research": paper_edge_research,
                    "crypto_blockers": crypto_blockers,
                    "effective_config": {"profile": activity_profile, "entry_score": intelligence_entry_score, "exit_score": intelligence_exit_score, "universe_top_n": dynamic_universe_top_n, "spread_bps": max_spread_bps, "spread_usd": max_spread_usd, "quote_age_limit": quote_stale_sec, "profit_engine": profit_engine_enabled, "intelligence": intelligence_enabled, "sector_confirmation": sector_confirmation_enabled, "paper": cfg.paper},
                    "blocker_counts": dict(blocker_top),
                    "active_universe_size": len(active_universe_set) if trade_stocks and stock_ok else 0,
                    "configured_dynamic_top_n": dynamic_universe_top_n,
                    "priority_stock_symbols": len(priority_stock_symbols) if trade_stocks and stock_ok else 0,
                    "qualified_stock_symbols": len(qualified_stock_symbols) if trade_stocks and stock_ok else 0,
                    "eligible_stock_symbols": (len(eligible_stock_symbols) if eligible_stock_symbols is not None else None) if trade_stocks and stock_ok else None,
                    "universe_state": "DISABLED" if not trade_stocks else ("MARKET_CLOSED" if not stock_ok else "SCANNING"),
                    "global_risk": round(float(getattr(intelligence, "global_risk", 0.0) or 0.0), 2) if intelligence_enabled else None,
                },
                "adaptive_edge": {
                    "enabled": True,
                    "router": bool(adaptive_router_enabled),
                    "dynamic_universe": bool(dynamic_universe_enabled),
                    "active_symbols": len(active_universe_set) if trade_stocks and stock_ok else 0,
                    "total_symbols": len(stocks),
                    "sector_confirmation": bool(sector_confirmation_enabled),
                    "shadow": shadow_lab.summary() if champion_challenger_enabled else {"enabled": False},
                },
                "market_data": {
                    "stock_feed": cfg.stock_feed,
                    "sip_active": str(cfg.stock_feed).lower() == "sip",
                    "stock_stream_symbols": len(getattr(intelligence, "stock_stream_symbols", []) or []),
                    "quote_rest_reuse": {"stock":stock_quote_rest.summary(),"crypto":crypto_quote_rest.summary()},
                },
                "market_chart_universe": {
                    "stock_symbols": list(stocks), "crypto_symbols": list(crypto_symbols),
                    **discovery_universe,
                    "asof": utc_now_iso(),
                },
                "execution_guard": execution_guard.summary(),
                "risk_supervision": supervision,
                "audit_health": runtime_audit.summary(),
                "drawdown_guard": drawdown_guard.public_status(STATE_DIR),
                "broker_history": broker_history.summary(),
                "storage_backup": backup_health(STATE_DIR),
                "learning_health": {"enabled": intelligence.journal._enabled,
                                    "last_error": intelligence.journal.last_error,
                                    "last_write_utc": intelligence.journal.last_write},
                "daily_loss_limit_usd_effective": round(effective_daily_loss_limit, 2),
                "minutes_to_regular_close": None if minutes_to_close is None else round(minutes_to_close, 1),
                "entry_close_window": entry_close_window,
                "flatten_close_window": flatten_close_window,
                "storage_budget": state_disk,
                "render_usage": {
                    **(render_usage if isinstance(render_usage, dict) else {}),
                    "guard_enabled": bool(render_usage_guard_enabled),
                    "new_entries_blocked": bool(usage_entry_blocked),
                    "effective_poll_sec": int(poll_sec),
                    "effective_bars_refresh_sec": int(refresh_bars_every_sec),
                },
                "cloud_runtime": {
                    "render": str(os.getenv("RENDER", "")).lower() == "true",
                    "render_cpu_count": os.getenv("RENDER_CPU_COUNT", ""),
                    "always_on_expected": (not str(os.getenv("RENDER", "")).lower() == "true") or float(os.getenv("RENDER_CPU_COUNT", "0") or 0) >= 0.5,
                    "persistent_state_dir": STATE_DIR,
                },
                "notes": " | ".join([n for n in notes if n]).strip(),
                "symbols": display_symbols,
                "orders": orders[:30],
            }
            mark_phase("status_aggregation")
            out["cycle_duration_sec"] = round(time.time()-loop_start, 2)
            safe_write_json(STATUS_PATH, out)

            # Disk status stays current each loop; emit a log summary once/minute.
            if time.monotonic() - last_heartbeat_ts >= 60:
                last_heartbeat_ts = time.monotonic()
                print(
                    f"{utc_now_iso()} | INFO | Heartbeat: market={market_mode} stock_session={stock_session} mode={strategy_mode} symbols={len(symbols_state)} "
                    f"armed={armed} paused={paused} TEST={test_mode} orders={len(orders)} "
                    f"poll={poll_sec}s bars_refresh={refresh_bars_every_sec}s "
                    f"disk_used_mb={state_disk['used_mb']} disk_remaining_mb={state_disk['remaining_mb']} disk_blocked={state_disk['new_entries_blocked']} "
                    f"positive_signals={positive_signal_count} qualified_stock={out['entry_diagnostics']['qualified_stock_symbols']} blockers={dict(blocker_top[:8])} "
                    f"filled_24h={trade_activity['filled_orders_24h']} cycle_sec={out['cycle_duration_sec']} "
                    f"cycle_id={cycle_id} phases={phases} research={research.summary()} "
                    f"confirmation_audit={confirmation_audit} crypto_blockers={crypto_blockers} "
                    f"edge_admission={edge_admission} stock_research_target={stock_research_target} paper_edge_research={paper_edge_research} "
                    f"rank_audit={rank_audit} config={out['entry_diagnostics']['effective_config']} "
                    f"order_audit={out['order_audit']} notes={out['notes']}"
                )
                from trade_health import crypto_entry_audit
                print("CRYPTO_ENTRY_AUDIT "+json.dumps(crypto_entry_audit(symbols_state),
                    allow_nan=False,separators=(",",":")),flush=True)
                print("PAPER_AI_STOCK_PILOT " + json.dumps(out["paper_ai_stock_pilot"]),flush=True)
                print("TRADING_V7_DECISION_ADAPTER "+json.dumps(v7_decision_status,allow_nan=False,sort_keys=True),flush=True)
                print("TRADING_V7_POLICY_COORDINATOR "+json.dumps(out["v7_policy_coordinator"],allow_nan=False,sort_keys=True),flush=True)
                print("REST_QUOTE_REUSE "+json.dumps(out["market_data"]["quote_rest_reuse"],sort_keys=True),flush=True)
                print("SYMBOL_PNL_STATUS " + json.dumps(symbol_pnl_meta), flush=True)
                _learning=out["independent_market_learning"]
                print("INDEPENDENT_MARKET_STATUS " + json.dumps({k:_learning.get(k) for k in (
                    'version','state','storage','started_at','completed_windows','archived_completed_windows','legacy_recovered_windows','legacy_unpaired_slots','archive_error','pending_slot',
                    'skipped_windows','missing_input_symbols','last_window','order_authority')},
                    allow_nan=False,separators=(",",":")),flush=True)

        except Exception as e:
            err = f"{utc_now_iso()} | ERROR | {e}"
            print(err)
            traceback.print_exc()
            try:
                safe_write_json(
                    STATUS_PATH,
                    {
                        "paper": cfg.paper if "cfg" in locals() else True,
                        "auth_ok": True,
                        "engine_state": "ERROR",
                        "armed": bool(locals().get("armed", False)),
                        "paused": bool(locals().get("paused", False)),
                        "kill": bool(locals().get("kill", False)),
                        "extended_hours": bool(locals().get("extended", False)),
                        "test_mode": bool(locals().get("test_mode", False)),
                        "strategy_mode": str(locals().get("strategy_mode", "scalp")),
                        "last_update": utc_now_iso(),
                        "day_pnl_usd": 0,
                        "notes": err,
                        "symbols": {},
                        "orders": [],
                    },
                )
            except Exception:
                pass

        control = safe_read_json(CONTROL_PATH, {})
        poll_sec = 2
        try:
            if isinstance(control, dict):
                poll_sec = max(1, int(control.get("poll_sec", 2)))
            _usage = read_usage(os.path.join(STATE_DIR, "render_usage.json"))
            _policy = str((_usage or {}).get("policy") or "UNMETERED").upper()
            # Keep the final sleep aligned with actual loop logic. Previously
            # the initial throttle was silently overwritten at loop end.
            _has_crypto = bool(locals().get("has_crypto_exposure", False))
            # Broker data failure must not trigger a long idle interval.
            if not bool(locals().get("broker_fresh", False)):
                _has_crypto = True
            usage_sleep_floor, _ = throttle_limits(_policy, has_crypto_position=_has_crypto)
            poll_sec = max(poll_sec, usage_sleep_floor)
        except Exception:
            poll_sec = 2

        elapsed = time.time() - loop_start
        sleep_for = max(0.0, poll_sec - elapsed)
        time.sleep(sleep_for)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(f"{utc_now_iso()} | INFO | Avslutter (Ctrl+C).")
    except Exception as e:
        print(f"{utc_now_iso()} | ERROR | {e}")
        traceback.print_exc()
        raise
