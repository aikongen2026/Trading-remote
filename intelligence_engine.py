#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TradingBot Intelligence V4.

Purpose:
- Combine technical context with real-time Alpaca news, world-event monitoring (GDELT),
  official macro feeds (Fed/BLS/EIA), cross-market regime and relative strength.
- Produce bounded, explainable per-symbol confidence scores.
- Never submit orders directly. The deterministic trading/risk engine remains the final gate.

No additional API keys are required beyond the existing Alpaca key/secret.
"""
from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import sqlite3
from contextlib import closing
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

import requests

try:
    import websocket  # websocket-client
except Exception:  # optional; REST polling remains available
    websocket = None

from global_intelligence import PUBLIC_FEEDS, PUBLIC_METADATA_SOURCES, WORLD_INTERVAL, PROXIES, classify, cluster_events, world_snapshot, origin, canonical_url

UTC = timezone.utc


def utc_now() -> datetime:
    return datetime.now(UTC)


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except Exception:
        return default


def parse_ts(v: Any) -> Optional[datetime]:
    """Parse ISO-8601 plus RFC-2822 dates used by RSS feeds."""
    if not v:
        return None
    s = str(v).strip()
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        d = datetime.fromisoformat(iso)
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return d.astimezone(UTC)
    except Exception:
        pass
    try:
        d = parsedate_to_datetime(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return d.astimezone(UTC)
    except Exception:
        pass
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%d%H%M%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except Exception:
            pass
    return None


def pct(a: float, b: float) -> float:
    if not a:
        return 0.0
    return (b - a) / a


def normalize_symbol(s: str) -> str:
    return str(s or "").upper().replace("/", "").replace("-", "").strip()


def compact_alpaca_news(message, *, received_at=None):
    """Keep bounded article metadata and publisher time, never a recovery time.

    Both local consumers use this shape. Full HTML, images and arbitrary provider
    fields are deliberately excluded from the hot cache and the news journal.
    """
    if not isinstance(message, dict):
        return None
    received = received_at or utc_now()
    created = parse_ts(message.get("created_at"))
    updated = parse_ts(message.get("updated_at")) if message.get("updated_at") else created
    if (created is None or updated is None
            or not -120 <= (received-created).total_seconds() <= 48*3600
            or updated < created or updated > received+timedelta(seconds=120)):
        return None
    headline = str(message.get("headline") or "")[:500].strip()
    if not headline:
        return None
    url = str(message.get("url") or "")[:2048]
    article_id = message.get("id")
    if article_id is None or str(article_id).strip() == "":
        article_id = "derived:"+hashlib.sha256((url or headline).encode()).hexdigest()
    symbols = message.get("symbols")
    symbols = symbols if isinstance(symbols, (list, tuple)) else []
    return {"T": "n", "id": str(article_id)[:128], "headline": headline,
            "summary": str(message.get("summary") or "")[:1000], "url": url,
            "symbols": list(dict.fromkeys(normalize_symbol(s)[:32] for s in symbols[:128]
                                          if isinstance(s, str) and normalize_symbol(s))),
            "source": str(message.get("source") or "")[:80],
            "created_at": created.isoformat(), "updated_at": updated.isoformat(),
            "received_at": received.isoformat()}


def raise_alpaca_news_stream_error(message):
    code = message.get("code")
    error = (PermissionError("news_stream_access_denied") if code in {401, 402, 409}
             else RuntimeError("news_stream_provider_error"))
    error.provider_code = code if isinstance(code, int) else None
    raise error


def alpaca_news_handshake(ws):
    """Connected, authenticated and subscribed are separate provider states."""
    for stage in ("authenticated", "subscribed"):
        if stage == "subscribed":
            ws.send(json.dumps({"action": "subscribe", "news": ["*"]}))
        confirmed = False
        for _ in range(6):
            raw = ws.recv()
            messages = json.loads(raw) if raw else []
            for message in messages if isinstance(messages, list) else [messages]:
                if not isinstance(message, dict):
                    continue
                if message.get("T") == "error":
                    raise_alpaca_news_stream_error(message)
                confirmed |= ((stage == "authenticated" and message.get("T") == "success"
                               and message.get("msg") == "authenticated")
                              or (stage == "subscribed" and message.get("T") == "subscription"
                                  and "*" in (message.get("news") or [])))
            if confirmed:
                break
        if not confirmed:
            error = PermissionError if stage == "authenticated" else RuntimeError
            raise error("news_stream_"+stage+"_not_confirmed")


# ---- Market groups / impact graph -------------------------------------------------
TECH = {
    "AAPL", "MSFT", "NVDA", "AMD", "AVGO", "AMZN", "META", "GOOGL", "GOOG", "TSLA",
    "NFLX", "INTC", "QCOM", "TXN", "AMAT", "MU", "IBM", "ORCL", "ADBE", "CRM", "CSCO",
    "INTU", "NOW", "SNOW", "PLTR", "CRWD", "PANW", "ZS", "SNPS", "CDNS", "QQQ", "SMH", "XLK",
}
ENERGY = {"XOM", "CVX", "COP", "OXY", "SLB", "HAL", "MPC", "VLO", "XLE", "USO"}
DEFENSE = {"LMT", "NOC", "RTX", "GD", "LHX"}
INDUSTRIAL = {"XLI"}
AIRLINES = {"AAL", "UAL", "DAL", "LUV"}
BANKS = {"JPM", "BAC", "WFC", "C", "GS", "MS", "V", "MA", "AXP", "XLF"}
CONSUMER_DISCRETIONARY = {"HD", "ABNB", "BKNG", "UBER", "XLY"}
CONSUMER_STAPLES = {"KO", "PEP", "COST", "WMT", "XLP"}
HEALTH = {"UNH", "LLY", "XLV"}
COMMUNICATION = {"XLC"}
UTILITIES = {"XLU"}
MATERIALS = {"XLB"}
BROAD_MARKET = {"SPY", "IWM", "DIA"}
RATES = {"TLT"}
GOLD = {"GLD"}
# GDELT answers slowly (often >20 s) from shared cloud IPs; ReadTimeout every poll.
GDELT_READ_TIMEOUT = 45
CRYPTO_QUOTE_QUIET_SEC = 180  # display-health tolerance for a quiet coin's last quote
CRYPTO = {"BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "DOGEUSD", "LINKUSD", "AVAXUSD"}

BENCHMARK_BY_GROUP = {
    "TECH": "XLK",
    "ENERGY": "XLE",
    "BANKS": "XLF",
    "CONSUMER_DISCRETIONARY": "XLY",
    "CONSUMER_STAPLES": "XLP",
    "HEALTH": "XLV",
    "INDUSTRIAL": "XLI",
    "DEFENSE": "XLI",
    "AIRLINES": "XLI",
    "COMMUNICATION": "XLC",
    "UTILITIES": "XLU",
    "MATERIALS": "XLB",
    "BROAD_MARKET": "SPY",
    "RATES": "TLT",
    "GOLD": "GLD",
    "DEFAULT": "SPY",
}


def group_for_symbol(symbol: str) -> str:
    s = normalize_symbol(symbol)
    if s in TECH:
        return "TECH"
    if s in ENERGY:
        return "ENERGY"
    if s in DEFENSE:
        return "DEFENSE"
    if s in INDUSTRIAL:
        return "INDUSTRIAL"
    if s in AIRLINES:
        return "AIRLINES"
    if s in BANKS:
        return "BANKS"
    if s in CONSUMER_DISCRETIONARY:
        return "CONSUMER_DISCRETIONARY"
    if s in CONSUMER_STAPLES:
        return "CONSUMER_STAPLES"
    if s in HEALTH:
        return "HEALTH"
    if s in COMMUNICATION:
        return "COMMUNICATION"
    if s in UTILITIES:
        return "UTILITIES"
    if s in MATERIALS:
        return "MATERIALS"
    if s in BROAD_MARKET:
        return "BROAD_MARKET"
    if s in RATES:
        return "RATES"
    if s in GOLD:
        return "GOLD"
    if s in CRYPTO:
        return "CRYPTO"
    return "DEFAULT"


# Conservative lexical layer. Scores are hypotheses, not direct orders.
POSITIVE_TERMS: Dict[str, float] = {
    "beats estimates": 15, "beat estimates": 15, "above estimates": 10, "tops estimates": 12,
    "raises guidance": 18, "raised guidance": 18, "guidance raised": 18, "raises outlook": 16,
    "record revenue": 12, "record profit": 12, "record sales": 10, "strong demand": 10,
    "accelerating growth": 10, "margin expansion": 8, "free cash flow rises": 8,
    "upgrade": 9, "upgraded": 9, "price target raised": 7, "initiated with buy": 10,
    "buyback": 8, "share repurchase": 8, "dividend increase": 7, "special dividend": 6,
    "approval": 10, "approved": 10, "fda approval": 18, "contract award": 9, "wins contract": 9,
    "backlog growth": 7, "partnership": 6, "strategic partnership": 7, "acquisition": 5,
    "rate cut": 9, "dovish": 8, "inflation cools": 9, "inflation slows": 8,
    "ceasefire": 7, "peace deal": 8, "settlement reached": 5, "debt reduced": 6,
}
NEGATIVE_TERMS: Dict[str, float] = {
    "misses estimates": -15, "missed estimates": -15, "below estimates": -10,
    "cuts guidance": -18, "cut guidance": -18, "guidance cut": -18, "lowers outlook": -16,
    "profit warning": -18, "revenue warning": -15, "margin pressure": -8, "weak demand": -10,
    "downgrade": -9, "downgraded": -9, "price target cut": -7, "initiated with sell": -10,
    "recall": -12, "investigation": -10, "probe": -9, "lawsuit": -8, "fraud": -18,
    "accounting issue": -16, "restatement": -14, "sec investigation": -15,
    "bankruptcy": -28, "default": -20, "delisting": -18, "going concern": -18,
    "data breach": -12, "cyberattack": -14, "cyber attack": -14, "ransomware": -14,
    "share offering": -10, "secondary offering": -9, "dilution": -12, "convertible offering": -8,
    "sanction": -10, "tariff": -8, "embargo": -12, "rate hike": -10, "hawkish": -8,
    "inflation accelerates": -10, "inflation rises": -8, "recession": -12, "layoffs": -6, "layoff": -6,
    "factory shutdown": -10, "production halt": -12, "supply disruption": -6,
}

GEOPOLITICAL_HIGH = {
    "war", "missile", "airstrike", "air strike", "invasion", "attack", "explosion", "drone strike",
    "nuclear", "mobilization", "mobilisation", "blockade", "strait of hormuz", "red sea",
    "iran", "israel", "russia", "ukraine", "taiwan", "china military", "north korea",
}
ENERGY_TERMS = {"opec", "oil", "crude", "pipeline", "refinery", "petroleum", "natural gas", "lng", "hormuz"}
MACRO_TERMS = {"federal reserve", "fed", "fomc", "cpi", "inflation", "payroll", "unemployment", "jobs report", "ppi", "interest rate", "rate decision"}

# GDELT is broad; give modest extra weight to established primary/financial sources.
SOURCE_QUALITY = {
    "reuters.com": 1.35, "apnews.com": 1.25, "bloomberg.com": 1.30,
    "ft.com": 1.25, "wsj.com": 1.25, "cnbc.com": 1.15,
    "bbc.com": 1.10, "economist.com": 1.15, "marketwatch.com": 1.10,
}


@dataclass
class NewsItem:
    uid: str
    ts: str
    source: str
    headline: str
    summary: str = ""
    url: str = ""
    symbols: List[str] = None
    base_score: float = 0.0
    risk: float = 0.0
    category: str = "general"
    importance: float = 1.0
    received_at: str = ""
    market_observation: Dict[str, Any] = None
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.symbols is None:
            self.symbols = []


class SignalJournal:
    """Lightweight local/persistent SQLite journal for later validation."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._enabled = True
        self.last_error = ""
        self.last_write = None
        self._last_outcome_check: Dict[str, float] = {}
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(path, timeout=3)) as db, db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute(
                    """CREATE TABLE IF NOT EXISTS decisions(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    market TEXT,
                    price REAL,
                    technical REAL,
                    mtf REAL,
                    relative REAL,
                    news REAL,
                    regime REAL,
                    global_risk REAL,
                    composite REAL,
                    signal INTEGER,
                    action TEXT,
                    reason TEXT,
                    probability_up REAL,
                    expected_value_bps REAL,
                    take_profit_pct REAL,
                    stop_loss_pct REAL,
                    estimated_cost_bps REAL,
                    outcome_5m REAL,
                    outcome_15m REAL,
                    outcome_60m REAL,
                    bot_version TEXT,
                    event_type TEXT,
                    exit_reason TEXT,
                    client_order_id TEXT,
                    entry_client_order_id TEXT,
                    group_id TEXT,
                    group_role TEXT,
                    order_id TEXT,
                    position_qty REAL,
                    avg_entry REAL,
                    held_sec REAL,
                    peak_price REAL,
                    spread_bps REAL,
                    quote_age_sec REAL
                    )"""
                )
                db.execute("CREATE INDEX IF NOT EXISTS idx_decisions_sym_ts ON decisions(symbol, ts)")
                cols = {r[1] for r in db.execute("PRAGMA table_info(decisions)")}
                real_cols = (
                    "probability_up", "expected_value_bps", "take_profit_pct", "stop_loss_pct",
                    "estimated_cost_bps", "outcome_5m", "outcome_15m", "outcome_60m", "outcome_240m", "outcome_1440m",
                    "position_qty", "avg_entry", "held_sec", "peak_price", "spread_bps", "quote_age_sec"
                )
                text_cols = (
                    "bot_version", "event_type", "exit_reason", "client_order_id",
                    "entry_client_order_id", "group_id", "group_role", "order_id", "context_json"
                )
                for col in real_cols:
                    if col not in cols:
                        db.execute(f"ALTER TABLE decisions ADD COLUMN {col} REAL")
                for col in text_cols:
                    if col not in cols:
                        db.execute(f"ALTER TABLE decisions ADD COLUMN {col} TEXT")
                db.execute("CREATE TABLE IF NOT EXISTS world_analysis(ts TEXT PRIMARY KEY, snapshot_json TEXT NOT NULL)")
                # The calibration queries select a tiny subset of real entry
                # events from a much larger decision journal. Avoid full scans.
                db.execute("CREATE INDEX IF NOT EXISTS idx_entry_calibration ON decisions(market,id DESC) WHERE signal>0 AND event_type='ENTRY'")
                db.commit()
        except Exception as exc:
            self._enabled = False
            self.last_error = type(exc).__name__ + ': ' + str(exc)

    def log(self, row: Dict[str, Any]):
        if not self._enabled:
            return 'skipped_disabled'
        if row.get("event_type") == "SNAPSHOT":
            from resource_policy import telemetry_allowed
            if not telemetry_allowed(Path(self.path).parent):
                return 'skipped_budget'
        try:
            with self._lock, closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                db.execute(
                    """INSERT INTO decisions(
                    ts,symbol,market,price,technical,mtf,relative,news,regime,global_risk,composite,signal,action,reason,
                    probability_up,expected_value_bps,take_profit_pct,stop_loss_pct,estimated_cost_bps,
                    bot_version,event_type,exit_reason,client_order_id,entry_client_order_id,group_id,group_role,order_id,
                    position_qty,avg_entry,held_sec,peak_price,spread_bps,quote_age_sec,context_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row.get("ts") or utc_now().isoformat(), row.get("symbol"), row.get("market"),
                        row.get("price"), row.get("technical"), row.get("mtf"), row.get("relative"),
                        row.get("news"), row.get("regime"), row.get("global_risk"), row.get("composite"),
                        row.get("signal"), row.get("action"), row.get("reason"),
                        row.get("probability_up"), row.get("expected_value_bps"), row.get("take_profit_pct"),
                        row.get("stop_loss_pct"), row.get("estimated_cost_bps"),
                        row.get("bot_version"), row.get("event_type"), row.get("exit_reason"),
                        row.get("client_order_id"), row.get("entry_client_order_id"),
                        row.get("group_id"), row.get("group_role"), row.get("order_id"), row.get("position_qty"),
                        row.get("avg_entry"), row.get("held_sec"), row.get("peak_price"),
                        row.get("spread_bps"), row.get("quote_age_sec"),
                        json.dumps(row.get("context_json"), ensure_ascii=False, default=str),
                    ),
                )
                db.commit()
                self.last_write = utc_now().isoformat()
                self.last_error = ""
        except Exception as exc:
            self.last_error = type(exc).__name__ + ': ' + str(exc)

    def update_outcomes(self, symbol: str, current_price: float, bars=None) -> None:
        """Settle 5/15/60-minute outcomes using timestamped completed bars.

        The old narrow 3-minute polling window silently lost many labels.
        A missing historical candle remains NULL; it is never guessed using
        the current price long after a signal was generated.
        """
        if not self._enabled or current_price <= 0:
            return
        from outcome_marking import bar_marks, horizon_price
        now = utc_now()
        now_sec = now.timestamp()
        key = str(symbol).upper()
        if now_sec - self._last_outcome_check.get(key, 0) < 30:
            return
        self._last_outcome_check[key] = now_sec
        marks = bar_marks(bars, now)
        if not marks:
            return
        try:
            with self._lock, closing(sqlite3.connect(self.path, timeout=3)) as db, db:
                # Each horizon has its own indexed time range: recent snapshots
                # cannot starve yesterday's 24-hour labels. Missing bars stay NULL.
                for minutes in (5, 15, 60, 240, 1440):
                    column = f"outcome_{minutes}m"
                    low = datetime.fromtimestamp(marks[0][0]-minutes*60-120, UTC).isoformat()
                    high = datetime.fromtimestamp(marks[-1][0]-minutes*60, UTC).isoformat()
                    rows = db.execute(f"SELECT id,ts,price FROM decisions WHERE symbol=? AND ts>=? AND ts<=? AND price>0 AND {column} IS NULL ORDER BY ts LIMIT 1200", (key, low, high)).fetchall()
                    for rid, ts, entry in rows:
                        close = horizon_price(ts, minutes, marks)
                        if close is not None:
                            db.execute(f"UPDATE decisions SET {column}=? WHERE id=?", (pct(float(entry), close), rid))
        except Exception as exc:
            self.last_error = type(exc).__name__

class IntelligenceEngine:
    def __init__(self, api: Any, cfg: Any, state_dir: str, stock_symbols: Iterable[str], crypto_symbols: Iterable[str], *, news_sink=None, news_resolver=None) -> None:
        self.api = api
        self.cfg = cfg
        self.state_dir = state_dir
        self.stock_symbols = [str(s).upper() for s in stock_symbols]
        self.crypto_symbols = [str(s).upper() for s in crypto_symbols]
        self.lock = threading.RLock()
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "TradingBot-Intelligence-V5.1/1.0"})

        self.world = {}
        self.extra_calendar = []
        self.market_asof = ""
        self.market_times = {}
        self.market_windows = {}
        self.world_http_cache = {}
        self.world_retry = {}
        self.source_diagnostics = {}
        self._source_publication_times = {}
        self._dated_context_seen = set()
        self.items: Deque[NewsItem] = deque(maxlen=600)
        self.seen: Dict[str, float] = {}
        self.symbol_news_score: Dict[str, float] = defaultdict(float)
        self.symbol_news_count: Dict[str, int] = defaultdict(int)
        self.global_risk = 0.0
        self.global_sentiment = 0.0
        self.regime_score = 50.0
        self.regime_label = "NEUTRAL"
        self.regime_returns: Dict[str, float] = {}
        self.daily_factor_score: Dict[str, float] = defaultdict(float)
        self.daily_factor_debug: Dict[str, Dict[str, Any]] = {}
        self.group_momentum: Dict[str, float] = {}
        self.momentum_crash_risk = False
        self.momentum_crash_debug: Dict[str, Any] = {}
        self.last_headline = ""
        self.last_source = ""
        self.last_update = ""
        self.source_health: Dict[str, str] = {
            "alpaca_news": "STARTING",
            "stock_stream": "STARTING",
            "crypto_stream": "STARTING",
            "gdelt": "STARTING",
            "ecb": "STARTING",
            "norges_bank": "STARTING",
            "alpaca_news_rest": "STARTING",
            "fed": "STARTING",
            "bls": "STARTING",
            "eia": "STARTING",
            "sec": "STARTING",
            "market_regime": "STARTING",
            "daily_factors": "STARTING",
            "bls_calendar": "STARTING",
        }
        self.last_run = defaultdict(float)
        self._refresh_lock = threading.Lock()
        self._external_lock = threading.Lock()
        self._external_running = set()
        self._news_score_lock = threading.Lock()
        self.news_source_last_success = {}
        self.context_news = {}
        self._provider_local = threading.local()
        self.rest_news_interval = 45.0
        # DOC requests overlap a >=15-minute window; the polling cadence is 10 minutes.
        self.gdelt_interval = float(WORLD_INTERVAL)
        self.official_interval = 4.0 * 60.0
        self.regime_interval = 60.0
        self.factor_interval = 30.0 * 60.0
        # SEC often rate-limits cloud IPs; do not hammer it every three minutes.
        self.sec_interval = 30.0 * 60.0
        self.external_retry_after: Dict[str, float] = {}
        self.persist_interval = 30.0
        self.calendar_interval = 6.0 * 3600.0
        self.decay_half_life_min = 45.0
        self.macro_events: List[Tuple[datetime, str]] = []
        self.event_blackout = False
        self.next_macro_event = ""
        self.next_macro_event_ts = ""
        # Live market streams are *confirmation* data. The risk/execution engine
        # remains deterministic and has REST fallback. Basic Alpaca accounts
        # have a limited stock stream symbol count, so subscribe to a liquid core.
        preferred = [
            "SPY","QQQ","AAPL","MSFT","NVDA","AMZN","GOOGL","META","TSLA","AVGO",
            "AMD","NFLX","QCOM","AMAT","MU","PLTR","ORCL","CRM","UBER","JPM",
            "BAC","WFC","GS","V","MA","COST","WMT","XOM","CVX","XLE"
        ]
        stock_set = {str(x).upper() for x in self.stock_symbols}
        # Algo Trader Plus/SIP permits an unlimited stock WebSocket universe;
        # Basic/IEX is limited to 30 symbols. REST still covers the full universe.
        if str(getattr(self.cfg, "stock_feed", "iex") or "iex").lower() == "sip":
            self.stock_stream_symbols = [x for x in self.stock_symbols if x in stock_set]
        else:
            self.stock_stream_symbols = [x for x in preferred if x in stock_set][:30]
        self.live_quotes: Dict[str, Dict[str, Any]] = {}
        self.live_bars: Dict[str, Dict[str, Any]] = {}
        self.stream_bar_history = defaultdict(lambda: deque(maxlen=180))
        # Read-only world context, separate from execution/stream caches.
        self._crypto_context_bars = {}
        self._crypto_context_quotes = {}
        self._market_delayed_context = {}
        self.quote_history: Dict[str, Deque[Dict[str, Any]]] = defaultdict(lambda: deque(maxlen=30))
        self.journal = SignalJournal(os.path.join(state_dir, "learning_v3.sqlite"))
        self.sec_company_names: Dict[str, str] = {}
        self.sec_map_loaded_ts = 0.0
        self._news_reconnect_after = 0.0
        self._alpaca_news_sink = news_sink
        self._alpaca_news_resolver = news_resolver
        self._news_delivery_lock = threading.RLock()
        self._news_socket_lock = threading.Lock()
        self._news_socket = None
        self._news_stream_confirmed_at = 0.0
        self._news_stream_live_at = 0.0
        self._news_thread: Optional[threading.Thread] = None
        self._stock_thread: Optional[threading.Thread] = None
        self._crypto_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._load_state()
        self._start_news_stream()
        self._start_market_streams()

    def close(self) -> None:
        with self._news_delivery_lock:
            self._stop.set()
        with self._news_socket_lock:
            ws = self._news_socket
        if ws is not None:
            try:
                ws.abort()
            except Exception:
                pass
            try:
                ws.close(timeout=1)
            except Exception:
                pass
        self.source_health["alpaca_news"] = "STOPPED"

    # -------------------- persistence --------------------
    @property
    def state_path(self) -> str:
        return os.path.join(self.state_dir, "intelligence_v3.json")

    def _load_state(self) -> None:
        try:
            data = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
            self.global_risk = safe_float(data.get("global_risk"), 0.0)
            self.global_sentiment = safe_float(data.get("global_sentiment"), 0.0)
            self.regime_score = safe_float(data.get("regime_score"), 50.0)
            self.regime_label = str(data.get("regime_label") or "NEUTRAL")
            self.last_headline = str(data.get("last_headline") or "")
        except Exception:
            pass

    def _persist(self) -> None:
        try:
            Path(self.state_dir).mkdir(parents=True, exist_ok=True)
            tmp = self.state_path + ".tmp"
            payload = self.summary()
            Path(tmp).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_path)
        except Exception:
            pass

    # -------------------- news classification --------------------
    def _classify_text(self, headline: str, summary: str = "", source: str = "") -> Tuple[float, float, str, float]:
        text = html.unescape((headline + " " + summary).lower())
        score = 0.0
        for term, weight in POSITIVE_TERMS.items():
            if term in text:
                score += weight
        for term, weight in NEGATIVE_TERMS.items():
            if term in text:
                score += weight

        category = "general"
        risk = 0.0
        importance = 1.0
        if any(t in text for t in GEOPOLITICAL_HIGH):
            category = "geopolitics"
            risk = 75.0
            importance = 1.45
            # escalation is broadly risk-off unless later mapped to a beneficiary sector
            score -= 8.0
        if any(t in text for t in ENERGY_TERMS):
            category = "energy" if category == "general" else category + "+energy"
            importance = max(importance, 1.25)
        if any(t in text for t in MACRO_TERMS):
            category = "macro" if category == "general" else category + "+macro"
            risk = max(risk, 45.0)
            importance = max(importance, 1.35)
        if "earnings" in text or "guidance" in text or "quarter" in text:
            category = "earnings" if category == "general" else category
            importance = max(importance, 1.30)
        if any(x in text for x in ("form 8-k", "form 10-q", "form 10-k", "8-k", "10-q", "10-k")):
            category = "filing" if category == "general" else category
            risk = max(risk, 20.0)
            importance = max(importance, 1.35)
        if any(x in text for x in ("breaking", "urgent", "unexpected", "emergency", "halted", "suspended")):
            risk = max(risk, 60.0)
            importance *= 1.15
        src = source.lower()
        if src in {"federal reserve", "fed", "bls", "eia", "sec"}:
            importance *= 1.20
        for domain, mult in SOURCE_QUALITY.items():
            if domain in src:
                importance *= mult
                break
        event = classify(headline)
        if event["kind"] != "context":
            risk, category = event["risk"], event["kind"]
        elif category.startswith("geopolitics"):
            risk, score, importance = 0.0, 0.0, 0.5
        return clamp(score, -60, 60), clamp(risk, 0, 100), category, clamp(importance, 0.5, 2.0)

    def _uid(self, source: str, headline: str, url: str = "", raw_id: Any = None) -> str:
        if raw_id is not None:
            return f"{source}:{raw_id}"
        raw = f"{source}|{headline}|{url}".encode("utf-8", errors="ignore")
        return hashlib.sha1(raw).hexdigest()

    def ingest(self, source: str, headline: str, summary: str = "", url: str = "", symbols: Optional[List[str]] = None,
               ts: Optional[str] = None, raw_id: Any = None, recompute: bool = True,
               *, updated_at: Optional[str] = None, received_at: Optional[str] = None) -> bool:
        headline = re.sub(r"\s+", " ", html.unescape(headline or "")).strip()
        summary = re.sub(r"\s+", " ", html.unescape(summary or "")).strip()
        if not headline:
            return False
        headline = headline[:500]
        summary = summary[:1000]
        parsed = parse_ts(ts) if ts else None
        if parsed is None or not -120 <= (utc_now() - parsed).total_seconds() <= 48 * 3600:
            return False
        ts = parsed.isoformat()
        uid = self._uid(source, headline, url, raw_id)
        now = time.time()
        with self.lock:
            previous = next((item for item in self.items if item.uid == uid), None) if source == "alpaca" else None
            revision = parse_ts(updated_at) if updated_at else parsed
            replacing = previous is not None and revision is not None
            if replacing and revision <= (parse_ts(previous.updated_at) or parse_ts(previous.ts)):
                return False
            # A syndicated copy must not amplify the same item across sources.
            title_key = "title:" + origin(source, url) + ":" + hashlib.sha1(re.sub(r"[^\w]+", " ", headline.casefold()).strip().encode()).hexdigest()
            if not replacing and (uid in self.seen or title_key in self.seen):
                return False
            self.seen[uid] = now
            self.seen[title_key] = now
            # trim dedupe table
            if len(self.seen) > 4000:
                cutoff = now - 24 * 3600
                recent = [(k, v) for k, v in self.seen.items() if v >= cutoff]
                self.seen = dict(recent[-4000:])

            base, risk, category, importance = self._classify_text(headline, summary, source)
            if replacing:
                # A revision replaces the old evidence; it is not a second story
                # and cannot turn the original publication into a fresh event.
                ts = min(parsed, parse_ts(previous.ts)).isoformat()
            item = NewsItem(
                uid=uid, received_at=received_at or utc_now().isoformat(),
                ts=ts or utc_now().isoformat(), source=source, headline=headline, summary=summary,
                url=url, symbols=[normalize_symbol(s) for s in (symbols or []) if s],
                base_score=base, risk=risk, category=category, importance=importance,
                updated_at=revision.isoformat() if source == "alpaca" and revision else "",
            )
            # Capture only quotes that were actually available on receipt.
            # Missing first-observation prices remain explicitly unavailable.
            item.market_observation = {}
            receipt = parse_ts(item.received_at)
            current_receipt = receipt is not None and abs((utc_now()-receipt).total_seconds()) <= 30
            for key in {normalize_symbol(s) for s in (symbols or [])} | {"XLE", "SPY", "BTCUSD", "ETHUSD"}:
                quote = self.live_quotes.get(key) or {}
                when = parse_ts(quote.get("ts"))
                if current_receipt and when and 0 <= (utc_now()-when).total_seconds() <= 30:
                    item.market_observation[key] = {k: quote.get(k) for k in ("bid", "ask", "ts", "market")}
            if replacing:
                item.received_at = previous.received_at
                item.market_observation = previous.market_observation
                self.items.remove(previous)
            self.items.appendleft(item)
            newest = max(self.items, key=lambda x: x.ts)
            self.last_headline = newest.headline[:240]
            self.last_source = newest.source
            self.last_update = utc_now().isoformat()
        if recompute:
            self._recompute_news_scores()
        return True

    def _mark_live_source(self, source: str, **extra) -> None:
        """Record a successful read for a non-news source (display only)."""
        row = self.source_diagnostics.setdefault(source, {})
        row.update(kind="LIVE_DATA", last_success_at=utc_now().isoformat(), error=None, **extra)

    def _source_attempt(self, source: str) -> None:
        with self.lock:
            row = self.source_diagnostics.setdefault(source, {})
            row["last_attempt_at"] = utc_now().isoformat()

    def _source_success(self, source: str, rows=None, accepted: int = 0,
                        http_status: int = 200, cached: bool = False) -> None:
        """Fetch success and article freshness are distinct, including on HTTP 304."""
        now = utc_now()
        with self.lock:
            row = self.source_diagnostics.setdefault(source, {})
            row.update(last_success_at=now.isoformat(), http_status=http_status,
                       accepted_items=accepted, cached=cached, error=None,
                       next_retry_at=None)
            row.pop("provider_code", None)
            row.pop("error_code",None)
            self.news_source_last_success[source] = now.isoformat()
            self.__dict__.setdefault("_source_fail_streak", {}).pop(source, None)
            if not cached:
                rows = list(rows or [])
                dates = [parse_ts(x.get("ts")) for x in rows]
                self._source_publication_times[source] = [date.isoformat() if date else None for date in dates[:400]]
                valid = [d for d in dates if d is not None]
                fresh = [d for d in valid if -120 <= (now-d).total_seconds() <= 48*3600]
                # Never let a future feed entry define the current news age.
                past = [d for d in valid if (now-d).total_seconds() >= -120]
                row.update(fetched_items=len(rows), fresh_items=len(fresh),
                           fresh_window_hours=48,
                           rejected_date_items=len(dates)-len(fresh),
                           latest_published_at=max(past).isoformat() if past else None,
                           state="OK" if fresh else ("NO_RECENT_ITEMS" if valid else "EMPTY"))
            else:
                # An unchanged feed does not create newer articles or replace its dates.
                row["state"] = "UNCHANGED"
                if source in self._source_publication_times:
                    row.update(self._sample_age_counts(row, self._source_publication_times[source], now))

    TRANSIENT_GRACE_SEC = 3600

    def _transient_retry(self, source: str, exc) -> bool:
        """One timeout or dropped connection right after a recent success is a
        blip, not a fault: show RETRYING instead of DEGRADED. A second failure
        in a row, or no success in the last hour, is still DEGRADED."""
        streaks = self.__dict__.setdefault("_source_fail_streak", {})
        streaks[source] = streaks.get(source, 0) + 1
        name = type(exc).__name__
        if streaks[source] != 1 or not ("Timeout" in name or "Connection" in name):
            return False
        last = parse_ts(self.news_source_last_success.get(source))
        return last is not None and 0 <= (utc_now() - last).total_seconds() <= self.TRANSIENT_GRACE_SEC

    def _source_failure(self, source: str, exc, retry_at=None,
                        state: str = "DEGRADED") -> None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        with self.lock:
            row = self.source_diagnostics.setdefault(source, {})
            row.update(state=state, error=type(exc).__name__, http_status=status,
                       cached=False, next_retry_at=datetime.fromtimestamp(retry_at, UTC).isoformat() if retry_at else None)
            row.pop('error_code',None)
            # Only fixed parser/budget codes, never raw exception messages.
            if isinstance(exc,ValueError) and str(exc) in {
                'TREASURY_LISTING_UNVERIFIED','TREASURY_MARKUP_DEPTH_BUDGET',
                'TREASURY_RECORD_BUDGET','TREASURY_RESPONSE_BUDGET',
                'USGS_FEED_UNVERIFIED','USGS_FEED_INVALID_XML','USGS_FEED_RESPONSE_BUDGET',
                'rss_no_valid_publication_dates','invalid_rss','rss_response_budget',
                'gdelt_invalid_article_response','gdelt_response_budget',
            }:
                row['error_code']=str(exc)
            if hasattr(exc, "provider_code"):
                row["provider_code"] = exc.provider_code
            # Do not erase or refresh the last successful payload on a failure.

    def _source_diagnostics_snapshot(self):
        now = utc_now()
        with self.lock:
            result = {key: dict(value) for key, value in self.source_diagnostics.items()}
            publication_times = {key: list(value) for key, value in self._source_publication_times.items()}
        for source, row in result.items():
            published = None if row.get("publication_precision") == "DATE" else parse_ts(row.get("latest_published_at"))
            row["latest_item_age_sec"] = max(0, round((now-published).total_seconds())) if published else None
            if source in publication_times:
                row.update(self._sample_age_counts(row, publication_times[source], now))
        return result

    @staticmethod
    def _sample_age_counts(row, publication_times, now):
        if row.get("publication_precision") == "DATE":
            today = now.astimezone(ZoneInfo(row.get("publication_timezone", "UTC"))).date()
            lower, upper = (today-timedelta(days=1)).isoformat(), today.isoformat()
            fresh = sum(bool(value) and lower <= value <= upper for value in publication_times)
        else:
            dates = [parse_ts(value) for value in publication_times]
            fresh = sum(date is not None and -120 <= (now-date).total_seconds() <= 48*3600 for date in dates)
        return {"fresh_items": fresh, "rejected_date_items": max(0, row.get("fetched_items", 0)-fresh)}

    def _ingest_rows(self, rows):
        """Bounded batches: preserve publication order and recompute scores once."""
        accepted = 0
        minimum = datetime.min.replace(tzinfo=UTC)
        for row in sorted(rows, key=lambda x: parse_ts(x.get("ts")) or minimum):
            if self.ingest(row["source"], row.get("headline", ""), row.get("summary", ""),
                           row.get("url", ""), row.get("symbols", []), row.get("ts"),
                           row.get("raw_id"), recompute=False):
                accepted += 1
        if accepted:
            self._recompute_news_scores()
        return accepted

    def _event_symbol_adjustment(self, symbol: str, text: str) -> float:
        event = classify(text)
        return float(event["impacts"].get(group_for_symbol(symbol), 0.0))

    def _recompute_news_scores(self) -> None:
        # Serialize calculations: an older snapshot must not overwrite a newer score.
        with self._news_score_lock:
            self._compute_news_scores()

    def _compute_news_scores(self) -> None:
        now = utc_now()
        sym_score: Dict[str, float] = defaultdict(float)
        sym_count: Dict[str, int] = defaultdict(int)
        global_weighted = 0.0
        global_w = 0.0
        risk_peak = 0.0
        with self.lock:
            items = list(self.items)
        clusters = cluster_events([asdict(x) for x in items], now)
        # Corroboration belongs to the cluster's actual representative article.
        # Matching a headline alone lets a conflicting-URL copy borrow another
        # publisher's evidence and inject its own symbols or summary into scores.
        representatives = {(canonical_url(item.url), item.headline[:300], item.ts): item
                           for item in items}
        seen_events = set()
        for event in clusters:
            if not event.get("usable_evidence", True) or event["id"] in seen_events:
                continue
            item = representatives.get((canonical_url(event.get("url")), event["headline"],
                                        event["published_at"]))
            if item is None:
                continue
            seen_events.add(event["id"])
            ts = parse_ts(item.ts) or now
            age_min = max(0.0, (now - ts).total_seconds() / 60.0)
            half_life = self.decay_half_life_min
            cat = str(item.category or "general").lower()
            # Empirical event effects have very different horizons. Earnings/filings
            # persist much longer than a generic headline; macro/geopolitical shocks
            # sit between those extremes. This avoids treating every article as a
            # 45-minute signal.
            if "earnings" in cat:
                half_life = 6.0 * 60.0
            elif "filing" in cat:
                half_life = 8.0 * 60.0
            elif "macro" in cat:
                half_life = 2.0 * 60.0
            elif "geopolitics" in cat or "energy" in cat:
                half_life = 3.0 * 60.0
            decay = math.exp(-math.log(2) * age_min / max(5.0, half_life))
            w = decay * item.importance * (1.0 if event["corroborated"] else 0.25)
            if w < 0.03:
                continue
            positive_evidence = bool(event.get("corroborated") and event.get("confidence", 0) >= .6
                                     and event.get("freshness", 0) >= .5)
            # An unsupported world hypothesis must not pass an entry threshold
            # indirectly through composite scoring when the event route rejects it.
            # Uncertain negative evidence may still contribute bounded caution.
            val = item.base_score * w
            if val > 0 and not positive_evidence:
                val = 0.0
            global_weighted += val
            global_w += w
            risk_peak = max(risk_peak, item.risk * min(1.0, w))
            targets = item.symbols
            if targets:
                for sym in targets:
                    adjustment = float(event.get("impacts", {}).get(group_for_symbol(sym), 0.0)) * w
                    if adjustment > 0 and not positive_evidence:
                        adjustment = 0.0
                    sym_score[sym] += val + adjustment
                    sym_count[sym] += 1
            else:
                # World events are mapped to sector baskets rather than blindly to every ticker.
                for sym in self.stock_symbols + self.crypto_symbols:
                    a = float(event.get("impacts", {}).get(group_for_symbol(sym), 0.0))
                    if a > 0 and not positive_evidence:
                        a = 0.0
                    if a:
                        ns = normalize_symbol(sym)
                        sym_score[ns] += a * w
                        sym_count[ns] += 1
        with self.lock:
            self.symbol_news_score = defaultdict(float, {k: clamp(v, -40, 40) for k, v in sym_score.items()})
            self.symbol_news_count = defaultdict(int, sym_count)
            self.global_sentiment = clamp(global_weighted / max(1.0, global_w), -30, 30)
            self.global_risk = clamp(max(risk_peak, abs(self.global_sentiment) * 1.2), 0, 100)

    # -------------------- Alpaca news stream + REST fallback --------------------
    def _ingest_alpaca_news(self, messages, *, transport):
        """Fan out one transport locally, serializing stream/REST revisions."""
        received = utc_now()
        compact = [row for message in messages[:50]
                   if (row := compact_alpaca_news(message, received_at=received)) is not None]
        accepted = 0
        with self._news_delivery_lock:
            for row in sorted(compact, key=lambda item: item["created_at"]):
                if self._stop.is_set():
                    break
                if callable(self._alpaca_news_resolver):
                    try:
                        resolved = self._alpaca_news_resolver(row)
                    except Exception as exc:
                        self.source_health["alpaca_news_resolver"] = "ERR:"+type(exc).__name__
                        resolved = None
                    if resolved is False:
                        continue
                    if isinstance(resolved, dict):
                        row.update(resolved)
                accepted += int(self.ingest("alpaca", row["headline"], row["summary"], row["url"],
                                            row["symbols"], row["created_at"], row["id"], recompute=False,
                                            updated_at=row["updated_at"], received_at=row["received_at"]))
                if callable(self._alpaca_news_sink):
                    try:
                        self._alpaca_news_sink(row, transport=transport)
                    except Exception as exc:
                        # The additional score/journal must not break the main
                        # news source or take ownership of its socket.
                        self.source_health["alpaca_news_sink"] = "ERR:"+type(exc).__name__
            if accepted:
                self._recompute_news_scores()
        rows = [{"source": "alpaca", "ts": row["created_at"], "headline": row["headline"]}
                for row in compact]
        return rows, accepted

    def _news_rest_interval(self):
        # Quiet streams are legitimate. Lack of an acknowledged/lively stream
        # restores bounded polling instead of trusting CONNECTED indefinitely.
        live = self._news_stream_confirmed_at and 0 <= time.time()-self._news_stream_live_at <= 120
        return max(300.0, self.rest_news_interval) if live else self.rest_news_interval

    def _start_news_stream(self) -> None:
        if websocket is None:
            self.source_health["alpaca_news"] = "REST_FALLBACK"
            return
        if self._news_thread and self._news_thread.is_alive():
            return
        self._news_thread = threading.Thread(target=self._news_stream_loop, name="alpaca-news-v3", daemon=True)
        self._news_thread.start()

    def _news_stream_loop(self) -> None:
        url = "wss://stream.data.alpaca.markets/v1beta1/news"
        while not self._stop.is_set():
            if time.time() < self._news_reconnect_after:
                self._stop.wait(min(60, self._news_reconnect_after - time.time()))
                continue
            ws = None
            self._source_attempt("alpaca_news")
            try:
                headers = [
                    f"APCA-API-KEY-ID: {self.cfg.key}",
                    f"APCA-API-SECRET-KEY: {self.cfg.secret}",
                ]
                ws = websocket.create_connection(url, header=headers, timeout=20)
                with self._news_socket_lock:
                    if self._stop.is_set():
                        break
                    self._news_socket = ws
                self._news_stream_handshake(ws)
                if self._stop.is_set():
                    break
                self._news_stream_confirmed_at = time.time()
                self._news_stream_live_at = self._news_stream_confirmed_at
                self.source_health["alpaca_news"] = "CONNECTED"
                with self.lock:
                    self.source_diagnostics["alpaca_news"]["state"] = "CONNECTED_WAITING_DATA"
                ws.settimeout(30)
                while not self._stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        ws.ping()
                        continue
                    if not raw:
                        raise RuntimeError("news_stream_closed")
                    self._news_stream_live_at = time.time()
                    msgs = json.loads(raw)
                    if isinstance(msgs, dict):
                        msgs = [msgs]
                    for m in msgs if isinstance(msgs, list) else []:
                        if not isinstance(m, dict):
                            continue
                        if m.get("T") == "error":
                            self._raise_news_stream_error(m)
                        if m.get("T") != "n":
                            continue
                        rows, accepted = self._ingest_alpaca_news([m], transport="stream")
                        self._source_success("alpaca_news", rows, accepted)
                self.source_health["alpaca_news"] = "RECONNECTING"
            except Exception as exc:
                if self._stop.is_set():
                    break
                # Unavailable news entitlements are not fixed by reconnecting every 10s.
                if isinstance(exc, PermissionError):
                    self._news_reconnect_after = time.time() + 3600
                    self.source_health["alpaca_news"] = "REST_FALLBACK:STREAM_AUTH_DENIED"
                else:
                    self.source_health["alpaca_news"] = f"STREAM_ERR:{type(exc).__name__}"
                self._source_failure("alpaca_news", exc,
                                     self._news_reconnect_after if isinstance(exc, PermissionError) else time.time()+10)
            finally:
                self._news_stream_confirmed_at = 0.0
                with self._news_socket_lock:
                    if self._news_socket is ws:
                        self._news_socket = None
                try:
                    if ws:
                        ws.close(timeout=1)
                except Exception:
                    pass
            self._stop.wait(10)
    def _news_stream_handshake(self, ws) -> None:
        """A socket connection alone is not news authentication or subscription."""
        alpaca_news_handshake(ws)

    @staticmethod
    def _raise_news_stream_error(message) -> None:
        # 401/402 are authentication failures; 409 is insufficient entitlement.
        # Server errors and connection limits must not receive the one-hour
        # permission cooldown used for credentials/subscription failures.
        raise_alpaca_news_stream_error(message)

    def _poll_alpaca_news(self) -> None:
        if self._stop.is_set():
            return
        self._source_attempt("alpaca_news_rest")
        try:
            data = self.api._req(
                "GET", f"{self.cfg.data_base}/v1beta1/news",
                params={"sort": "desc", "limit": 50, "include_content": "false",
                        "start": (utc_now()-timedelta(hours=48)).isoformat()},
                timeout=(4, 15),
            ) or {}
            if self._stop.is_set():
                return
            arr = data.get("news")
            if not isinstance(arr, list):
                raise ValueError("alpaca_invalid_news_response")
            rows, n = self._ingest_alpaca_news(arr, transport="rest")
            if arr and not rows:
                raise ValueError("alpaca_news_no_valid_publication_dates")
            self.source_health["alpaca_news_rest"] = f"OK:{n}"
            self._source_success("alpaca_news_rest", rows, n)
            with self.lock:
                self.source_diagnostics["alpaca_news_rest"]["history_complete"] = not bool(data.get("next_page_token"))
                self.source_diagnostics["alpaca_news_rest"]["page_limit"] = 50
            if not self.source_health.get("alpaca_news", "").startswith("CONNECTED"):
                self.source_health["alpaca_news"] = f"REST_OK:{n}"
        except Exception as exc:
            self._source_failure("alpaca_news_rest", exc)
            self.source_health["alpaca_news_rest"] = f"ERR:{type(exc).__name__}"
            if not str(self.source_health.get("alpaca_news", "")).startswith("CONNECTED"):
                self.source_health["alpaca_news"] = f"ERR:{type(exc).__name__}"

    # -------------------- live market confirmation streams --------------------
    def _start_market_streams(self) -> None:
        if websocket is None:
            self.source_health["stock_stream"] = "REST_ONLY"
            self.source_health["crypto_stream"] = "REST_ONLY"
            return
        if self.stock_stream_symbols:
            self._stock_thread = threading.Thread(target=self._stock_stream_loop, name="stock-stream-v3", daemon=True)
            self._stock_thread.start()
        if self.crypto_symbols:
            self._crypto_thread = threading.Thread(target=self._crypto_stream_loop, name="crypto-stream-v3", daemon=True)
            self._crypto_thread.start()

    def _consume_stream_message(self, m: Dict[str, Any], market: str, *, feed=None) -> None:
        typ = m.get("T")
        sym = str(m.get("S") or "").upper()
        if not sym:
            return
        if typ in {"q", "b", "u"} and not parse_ts(m.get("t")):
            return  # a missing broker timestamp must never become a fresh quote
        key = normalize_symbol(sym)
        if typ == "q":
            snap = {
                "bid": safe_float(m.get("bp")), "ask": safe_float(m.get("ap")),
                "bid_size": safe_float(m.get("bs")), "ask_size": safe_float(m.get("as")),
                "ts": str(m.get("t") or utc_now().isoformat()), "market": market,
            }
            if feed is not None:
                snap["feed"] = feed
            # An invalid/out-of-order packet must not displace a newer good quote.
            if not (math.isfinite(snap["bid"]) and math.isfinite(snap["ask"]) and 0 < snap["bid"] <= snap["ask"]):
                return
            incoming_ts = parse_ts(snap["ts"])
            if incoming_ts is None or incoming_ts > utc_now() + timedelta(seconds=2):
                return
            with self.lock:
                previous_ts = parse_ts((self.live_quotes.get(key) or {}).get("ts"))
                if previous_ts is not None and incoming_ts < previous_ts:
                    return
                self.live_quotes[key] = snap
                self.quote_history[key].append(dict(snap))
        elif typ in {"b", "u"}:  # minute bar / updated bar
            with self.lock:
                self.live_bars[key] = {
                    "open": safe_float(m.get("o")), "high": safe_float(m.get("h")),
                    "low": safe_float(m.get("l")), "close": safe_float(m.get("c")),
                    "volume": safe_float(m.get("v")), "ts": str(m.get("t") or utc_now().isoformat()),
                    "market": market,
                }
                bar = {"t": str(m.get("t") or ""), "o": safe_float(m.get("o")),
                       "h": safe_float(m.get("h")), "l": safe_float(m.get("l")),
                       "c": safe_float(m.get("c")), "v": safe_float(m.get("v"))}
                if feed is not None:
                    self.live_bars[key]["feed"] = feed
                    bar.update(feed=feed, market=market)
                if bar["t"] and bar["c"] > 0:
                    self.stream_bar_history[key].append(bar)

    @staticmethod
    def _raise_stock_stream_error(message):
        code = message.get("code")
        error = (PermissionError("stock_stream_access_denied") if type(code) is int and code in {401, 402, 409}
                 else RuntimeError("stock_stream_provider_error"))
        error.provider_code = code if type(code) is int and 400 <= code <= 599 else None
        raise error

    def _stock_stream_quotes_on(self) -> bool:
        """Quote ticks are ~90 % of the stock stream traffic and feed only the data-only legacy engine
        and learning; off unless control.json has stock_stream_quotes_enabled=true. Minute bars stay on."""
        try:
            import feature_flags
            return feature_flags.explicitly_on(os.path.join(self.state_dir, "control.json"), "stock_stream_quotes_enabled")
        except Exception:
            return False

    def _stock_stream_handshake(self, ws, symbols, feed, quotes_on=True):
        """Require authentication and actual quote/bar subscriptions before reporting coverage."""
        for _ in range(3):
            messages = self._crypto_stream_messages(ws.recv())
            for message in messages:
                if message.get("T") == "error":
                    self._raise_stock_stream_error(message)
            if any(m.get("T") == "success" and m.get("msg") == "authenticated" for m in messages):
                break
        else:
            raise PermissionError("stock_stream_auth_not_confirmed")
        sub = {"action": "subscribe", "bars": symbols}
        if quotes_on:
            sub["quotes"] = symbols
        ws.send(json.dumps(sub))
        expected = set(symbols)
        for _ in range(3):
            messages = self._crypto_stream_messages(ws.recv())
            for message in messages:
                if message.get("T") == "error":
                    self._raise_stock_stream_error(message)
            for message in messages:
                if message.get("T") == "subscription":
                    quotes = expected.intersection(message.get("quotes") or [])
                    bars = expected.intersection(message.get("bars") or [])
                    if not quotes and not bars:
                        raise RuntimeError("stock_stream_empty_subscription")
                    # Only count confirmed symbols; partial coverage is not a full connection.
                    if bars == expected and (quotes == expected or not quotes_on):
                        return f"CONNECTED:{len(expected)}:{feed.upper()}" + ("" if quotes_on else ":BARS_ONLY")
                    return (f"DEGRADED:PARTIAL_SUBSCRIPTION:{len(quotes)}/{len(expected)}:"
                            f"{len(bars)}/{len(expected)}:{feed.upper()}")
        raise RuntimeError("stock_stream_subscription_not_confirmed")

    def _stock_stream_loop(self) -> None:
        feed = str(getattr(self.cfg, "stock_feed", "iex") or "iex").lower()
        if feed not in {"iex", "sip", "delayed_sip"}:
            feed = "iex"
        url = f"wss://stream.data.alpaca.markets/v2/{feed}"
        symbols = list(self.stock_stream_symbols)
        while not self._stop.is_set():
            ws = None
            try:
                headers = [f"APCA-API-KEY-ID: {self.cfg.key}", f"APCA-API-SECRET-KEY: {self.cfg.secret}"]
                ws = websocket.create_connection(url, header=headers, timeout=20)
                self.source_health["stock_stream"] = self._stock_stream_handshake(ws, symbols, feed, self._stock_stream_quotes_on())
                ws.settimeout(30)
                while not self._stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        # A quiet market is not a disconnect. Freshness is checked on the quotes.
                        ws.ping()
                        continue
                    if not raw:
                        raise ConnectionError("stock_stream_closed")
                    messages = self._crypto_stream_messages(raw)
                    for message in messages:
                        if message.get("T") == "error":
                            self._raise_stock_stream_error(message)
                        if message.get("T") in {"q", "b", "u"}:
                            self._consume_stream_message(message, "STOCK", feed=feed)
                self.source_health["stock_stream"] = "RECONNECTING"
            except Exception as exc:
                code = getattr(exc, "provider_code", None)
                suffix = f":{code}" if type(code) is int and 400 <= code <= 599 else ""
                self.source_health["stock_stream"] = f"ERR:{type(exc).__name__}{suffix}"
            finally:
                try:
                    if ws: ws.close()
                except Exception: pass
            self._stop.wait(10)

    @staticmethod
    def _crypto_stream_messages(raw: Any) -> List[Dict[str, Any]]:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, dict):
            return [parsed]
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []

    def _crypto_stream_handshake(self, ws: Any, symbols: List[str]) -> int:
        """Alpaca crypto v1beta3 requires JSON auth, then subscription ACK.

        HTTP-style API key headers alone do not authenticate this WebSocket.
        Do not report CONNECTED until the quote subscription is acknowledged.
        """
        ws.settimeout(20)
        connected = False
        for _ in range(3):
            messages = self._crypto_stream_messages(ws.recv())
            if any(m.get("T") == "error" for m in messages):
                raise PermissionError("Crypto stream connection refused")
            if any(m.get("T") == "success" and m.get("msg") == "connected" for m in messages):
                connected = True
                break
        if not connected:
            raise ConnectionError("Crypto stream connection not acknowledged")

        ws.send(json.dumps({"action": "auth", "key": self.cfg.key, "secret": self.cfg.secret}))
        authenticated = False
        for _ in range(3):
            messages = self._crypto_stream_messages(ws.recv())
            if any(m.get("T") == "error" for m in messages):
                raise PermissionError("Crypto stream authentication rejected")
            if any(m.get("T") == "success" and m.get("msg") == "authenticated" for m in messages):
                authenticated = True
                break
        if not authenticated:
            raise PermissionError("Crypto stream authentication not acknowledged")

        ws.send(json.dumps({"action": "subscribe", "quotes": symbols, "bars": symbols}))
        expected = set(symbols)
        for _ in range(3):
            messages = self._crypto_stream_messages(ws.recv())
            if any(m.get("T") == "error" for m in messages):
                raise RuntimeError("Crypto stream subscription rejected")
            for message in messages:
                if message.get("T") == "subscription":
                    accepted = expected.intersection(str(s).upper() for s in message.get("quotes", []))
                    if not accepted:
                        raise RuntimeError("Crypto stream has no active quote subscription")
                    return len(accepted)
        raise RuntimeError("Crypto stream subscription not acknowledged")

    def _crypto_stream_loop(self) -> None:
        url = "wss://stream.data.alpaca.markets/v1beta3/crypto/us"
        symbols = list(self.crypto_symbols)
        while not self._stop.is_set():
            ws = None
            try:
                ws = websocket.create_connection(url, timeout=20)
                accepted_count = self._crypto_stream_handshake(ws, symbols)
                self.source_health["crypto_stream"] = f"CONNECTED:{accepted_count}/{len(symbols)}"
                stream_marked = 0.0
                ws.settimeout(30)
                while not self._stop.is_set():
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        # Quiet symbols should not force repeated authentications.
                        ws.ping()
                        continue
                    if not raw:
                        continue
                    for message in self._crypto_stream_messages(raw):
                        if message.get("T") == "error":
                            raise RuntimeError("Crypto stream server rejected request")
                        self._consume_stream_message(message, "CRYPTO", feed="crypto")
                        if time.monotonic() - stream_marked >= 15:
                            stream_marked = time.monotonic()
                            self._mark_live_source("crypto_stream", covered_symbols=accepted_count,
                                                   requested_symbols=len(symbols))
                self.source_health["crypto_stream"] = "RECONNECTING"
            except Exception as exc:
                # Only error categories: never put credentials or server responses in status.
                self.source_health["crypto_stream"] = f"ERR:{type(exc).__name__}"
            finally:
                try:
                    if ws:
                        ws.close()
                except Exception:
                    pass
            self._stop.wait(10)

    def microstructure_score(self, symbol: str, market: str) -> Tuple[float, Dict[str, Any]]:
        """Bounded order-flow / quote-pressure confirmation.

        Research on order-flow imbalance shows that short-horizon price changes
        are related to imbalances at the best bid/ask. We use only top-of-book
        information available from the subscribed feed and keep the score small.
        """
        key = normalize_symbol(symbol)
        with self.lock:
            q = dict(self.live_quotes.get(key) or {})
            b = dict(self.live_bars.get(key) or {})
            hist = list(self.quote_history.get(key) or [])
        if not q:
            return 0.0, {"live": False}
        ts = parse_ts(q.get("ts"))
        age = (utc_now() - ts).total_seconds() if ts else 9999.0
        if age > 20:
            return 0.0, {"live": False, "age_sec": round(age, 1)}
        bid, ask = safe_float(q.get("bid")), safe_float(q.get("ask"))
        if bid <= 0 or ask <= 0 or ask < bid:
            return 0.0, {"live": False}
        mid = (bid + ask) / 2.0
        spread_bps = (ask - bid) / max(mid, 1e-12) * 10000.0
        bs, ass = safe_float(q.get("bid_size")), safe_float(q.get("ask_size"))
        imbalance = (bs - ass) / max(bs + ass, 1e-12) if (bs + ass) > 0 else 0.0

        recent_imbalances: List[float] = []
        mids: List[float] = []
        clean: List[Tuple[float,float,float,float]] = []
        for h in hist[-24:]:
            hb, ha = safe_float(h.get("bid")), safe_float(h.get("ask"))
            hbs, has = safe_float(h.get("bid_size")), safe_float(h.get("ask_size"))
            if hb > 0 and ha >= hb:
                mids.append((hb + ha) / 2.0)
                clean.append((hb, ha, max(0.0,hbs), max(0.0,has)))
            if hbs + has > 0:
                recent_imbalances.append((hbs - has) / max(hbs + has, 1e-12))
        avg_imb = sum(recent_imbalances) / len(recent_imbalances) if recent_imbalances else imbalance
        quote_mom = pct(mids[0], mids[-1]) if len(mids) >= 4 else 0.0

        # Cont/Kukanov/Stoikov-style top-of-book order-flow imbalance.
        # Normalize by displayed depth so the measure is comparable across tickers.
        ofi_vals: List[float] = []
        depth_vals: List[float] = []
        for prev, cur in zip(clean[:-1], clean[1:]):
            pb, pa, pbs, pas = prev
            cb, ca, cbs, cas = cur
            e = (cbs if cb >= pb else 0.0) - (pbs if cb <= pb else 0.0) \
                - (cas if ca <= pa else 0.0) + (pas if ca >= pa else 0.0)
            depth = max(1.0, 0.5 * (pbs + pas + cbs + cas))
            ofi_vals.append(e / depth)
            depth_vals.append(depth)
        ofi = sum(ofi_vals[-12:]) / max(1, len(ofi_vals[-12:])) if ofi_vals else 0.0
        ofi_accel = 0.0
        if len(ofi_vals) >= 6:
            old = sum(ofi_vals[-6:-3]) / 3.0
            newv = sum(ofi_vals[-3:]) / 3.0
            ofi_accel = newv - old

        score = clamp(imbalance * 2.0 + avg_imb * 2.0, -4.0, 4.0)
        score += clamp(ofi * 5.0, -4.0, 4.0)
        score += clamp(ofi_accel * 3.0, -2.0, 2.0)
        score += clamp(quote_mom * 1600.0, -2.5, 2.5)
        close = safe_float(b.get("close"))
        opn = safe_float(b.get("open"))
        if close > 0 and opn > 0:
            score += clamp(pct(opn, close) * 650.0, -2.5, 2.5)
        max_spread = 12.0 if market.upper() == "STOCK" else 30.0
        if spread_bps > max_spread:
            score -= clamp((spread_bps - max_spread) / 8.0, 0.0, 5.0)
        return clamp(score, -10.0, 10.0), {
            "live": True, "age_sec": round(age, 2), "spread_bps": round(spread_bps, 2),
            "imbalance": round(imbalance, 3), "avg_imbalance": round(avg_imb, 3),
            "ofi": round(ofi, 4), "ofi_accel": round(ofi_accel, 4),
            "quote_momentum": round(quote_mom, 6), "quote_samples": len(hist),
        }

    # -------------------- GDELT world radar --------------------
    def _provider_get(self, url, **kwargs):
        # Separate HTTP sessions for parallel external providers.
        session = getattr(self._provider_local, 'session', None)
        if session is None:
            return self.session.get(url, **kwargs)
        return session.get(url, **kwargs)

    @staticmethod
    def _provider_backoff(exc,minimum=1800):
        from email.utils import parsedate_to_datetime
        response=getattr(exc,"response",None)
        if response is None:
            return minimum
        raw=str(getattr(response,"headers",{}).get("Retry-After","")).strip()
        try:
            seconds=float(raw) if raw.isascii() and raw.isdecimal() else (
                parsedate_to_datetime(raw).timestamp()-time.time())
            # Honor normal server retry windows, never retry sooner than
            # the existing 30-minute cooldown. Reject malformed values.
            if math.isfinite(seconds) and 0<=seconds<=30*86400:
                return max(minimum,math.ceil(seconds))
        except (ValueError,TypeError,OverflowError,OSError):
            pass
        return minimum

    def _poll_gdelt(self) -> None:
        query = '("Federal Reserve" OR OPEC OR sanctions OR tariffs OR "Strait of Hormuz" OR airstrike OR ceasefire OR diesel OR "oil demand" OR bitcoin OR ethereum OR "crypto hack" OR "supply disruption")'
        params = {
            "query": query,
            "mode": "artlist",
            "format": "json",
            "maxrecords": 75,
            "timespan": "30min",
            "sort": "datedesc",
        }
        self._source_attempt("gdelt")
        try:
            r = self._provider_get("https://api.gdeltproject.org/api/v2/doc/doc", params=params, timeout=(5, GDELT_READ_TIMEOUT),stream=True)
            try:
                r.raise_for_status()
                body=bytearray()
                deadline=time.monotonic()+GDELT_READ_TIMEOUT+10
                for chunk in r.iter_content(16384):
                    if len(body)+len(chunk)>512*1024:
                        raise ValueError("gdelt_response_budget")
                    if time.monotonic()>deadline:
                        raise TimeoutError("gdelt_elapsed_budget")
                    body.extend(chunk)
                data=json.loads(body)
            finally:
                r.close()
            if not isinstance(data, dict) or not isinstance(data.get("articles"), list):
                raise ValueError("gdelt_invalid_article_response")
            arr = data["articles"]
            rows = []
            for a in arr[:75]:
                if not isinstance(a, dict):
                    continue
                title = str(a.get("title") or "")
                domain = str(a.get("domain") or "").lower().strip()
                src = f"gdelt:{domain}" if domain else "gdelt"
                context = " ".join(str(a.get(k) or "") for k in ("sourcecountry", "language")).strip()
                rows.append({"source": src, "headline": title, "summary": context,
                             "url": str(a.get("url") or ""),
                             "ts": str(a.get("seendate") or a.get("date") or "")})
            n = self._ingest_rows(rows)
            self.external_retry_after.pop("gdelt", None)
            self.source_health["gdelt"] = f"OK:{n}"
            self._source_success("gdelt", rows, n)
        except Exception as exc:
            delay=self._provider_backoff(exc,1800)
            self.external_retry_after["gdelt"] = time.time() + delay
            state = "RETRYING" if self._transient_retry("gdelt", exc) else "DEGRADED"
            self._source_failure("gdelt", exc, self.external_retry_after["gdelt"], state=state)
            status = getattr(getattr(exc, "response", None), "status_code", None)
            detail = f":{status}" if status is not None else ""
            self.source_health["gdelt"] = f"{state}:{type(exc).__name__}{detail}:BACKOFF_{math.ceil(delay/60)}M"

    # -------------------- official sources --------------------
    def _crypto_context_symbols(self):
        # Keep configured order; normalized aliases only for read-only lookup.
        result={}
        for raw in list(self.crypto_symbols):
            symbol=normalize_symbol(raw)
            if re.fullmatch(r'[A-Z0-9]{2,30}',symbol):
                result.setdefault(symbol,raw)
        return result

    def _crypto_market_context(self, now):
        from outcome_marking import bar_marks
        configured=self._crypto_context_symbols()
        market={}
        # Fixed-size context only; never subscribe, trade or fetch here.
        for symbol,raw in list(configured.items())[:64]:
            # Choose the newest real observation from the existing execution
            # snapshot or stream. Never write this display cache into live_quotes.
            candidates=[]
            for source,q0 in (('ENGINE_CACHE',self._crypto_context_quotes.get(symbol) or {}),
                              ('STREAM',self.live_quotes.get(symbol) or {})):
                ts0=parse_ts(q0.get('ts'))
                b,a=safe_float(q0.get('bid')),safe_float(q0.get('ask'))
                if (ts0 and ts0<=now and 0<b<=a and math.isfinite(b) and math.isfinite(a)
                        and q0.get('market')=='CRYPTO'):
                    candidates.append((ts0,source,q0,b,a))
            if candidates:
                ts,quote_source,q,bid,ask=max(candidates,key=lambda x:(x[0],x[1]=='STREAM'))
                age_s=(now-ts).total_seconds()
                valid=0<=age_s<=30
                quiet_ok=0<=age_s<=CRYPTO_QUOTE_QUIET_SEC
            else:
                q,quote_source,bid,ask,valid,quiet_ok={},None,0.,0.,False,False
            # REST-backed minute cache warms the display after restart. Stream
            # revisions win for matching completed timestamps from the same feed.
            marks=dict(bar_marks(self._crypto_context_bars.get(symbol,()),now))
            marks.update(bar_marks(self.stream_bar_history.get(symbol,()),now))
            end=int(now.timestamp()//60)*60
            recent=[(t,p) for t,p in marks.items() if end-17*60<=t<=end and t%60==0]
            latest=max((t for t,p in recent),default=None)
            complete=(latest is not None and end-latest<=60
                      and all(latest-i*60 in marks for i in range(16)))
            # 16 consecutive closes represent exactly 15 minutes. Never
            # substitute a shorter window or bridge a gap.
            value=pct(marks[latest-900],marks[latest]) if complete else None
            if value is not None and not math.isfinite(value):
                complete=False;value=None
            market[symbol]={"quote_asof":q.get("ts"),"quote_source":quote_source,"fresh":valid,"recent":quiet_ok,
                "spread_bps":(ask-bid)/((ask+bid)/2)*10000 if valid else None,
                "return_15m":value,"return_state":"OK" if complete else "MISSING_BARS",
                "return_asof":datetime.fromtimestamp(latest,UTC).isoformat() if complete else None,
                "completed_bars":min(16,len(recent)),
                "feed":"Alpaca crypto US minute cache + stream"}
        return {"asof":now.isoformat(),"market":market,"configured_count":len(configured),
                "displayed_count":len(market),"fresh_quotes":sum(x["fresh"] for x in market.values()),
                "recent_quotes":sum(x["recent"] for x in market.values()),
                "complete_returns":sum(x["return_state"]=="OK" for x in market.values())}

    def _set_crypto_health(self, crypto):
        count=crypto["configured_count"]
        # Alpaca sends a crypto quote only when bid/ask changes, so a quiet coin can
        # be silent for >30 s while the stream is healthy. Coverage health (display
        # only) counts a quote up to CRYPTO_QUOTE_QUIET_SEC old; the 30 s gate on
        # `fresh` and all trading checks are unchanged.
        fresh=crypto.get("recent_quotes",crypto["fresh_quotes"]);complete=crypto["complete_returns"]
        if not count:
            state="DEGRADED:NO_CONFIGURED_SYMBOLS"
        elif fresh!=count:
            state=f"DEGRADED:QUOTE_COVERAGE:{fresh}/{count}"
        elif complete!=count:
            state=f"DEGRADED:BAR_COVERAGE:{complete}/{count}"
        else:
            state="OK"
        self.source_health["crypto_analysis"]=state
        if fresh:
            self._mark_live_source("crypto_analysis",covered_symbols=fresh,requested_symbols=count)

    def refresh_crypto_context(self, bar_reader, *, quotes=None):
        """Reuse existing engine bars/quotes, no API calls or order authority."""
        configured=self._crypto_context_symbols()
        snapshot={key:list(bar_reader(raw,20))[-20:] for key,raw in list(configured.items())[:64]}
        quote_snapshot={}
        now=utc_now()
        for key,raw in list(configured.items())[:64]:
            q=(quotes.get(raw) or quotes.get(str(raw).upper()) or quotes.get(key)) if isinstance(quotes,dict) else None
            if not isinstance(q,dict):
                continue
            stamp=q.get('t') or q.get('timestamp')
            ts=parse_ts(stamp) if isinstance(stamp,str) and len(stamp)<=80 else None
            b,a=safe_float(q.get('bp')),safe_float(q.get('ap'))
            if ts and ts<=now and 0<b<=a and math.isfinite(b) and math.isfinite(a):
                quote_snapshot[key]={'ts':stamp,'bid':b,'ask':a,'market':'CRYPTO'}
        with self.lock:
            self._crypto_context_bars=snapshot
            self._crypto_context_quotes=quote_snapshot
            crypto=self._crypto_market_context(now)
            self.world={**self.world,"crypto":{**(self.world.get("crypto") or {}),**crypto}}
            self._set_crypto_health(crypto)
        return crypto

    def _crypto_analysis(self):
        now=utc_now()
        with self.lock:
            crypto=self._crypto_market_context(now)
            events=cluster_events([asdict(x) for x in self.items],now)
        return {**crypto,"events":[e for e in events if "CRYPTO" in e["impacts"]][:10],
                "note":"Read-only price context; independent quote/spread/cost/risk gates remain required"}

    def _refresh_crypto_world(self):
        with self.lock:
            crypto=self._crypto_analysis()
            self.world={**self.world,"crypto":crypto}
            self._set_crypto_health(crypto)

    def _refresh_market_display_context(self):
        """Ten-minute optional display-only SIP fallback; no trade input changes."""
        from world_market_context import display_context,context_cutoff,delayed_rows
        now=utc_now()
        with self.lock:
            current=display_context(self.regime_returns,self.market_times,self.market_windows,
                                    self._market_delayed_context,now,self.cfg.stock_feed)
        wanted=[s for s,row in current['rows'].items() if row['state']!='CURRENT']
        source='market_context_sip'
        if not wanted:
            self.source_health[source]='OK:CURRENT_SUFFICIENT'
            return
        fetch=getattr(self.api,'delayed_context_bars',None)
        if not callable(fetch):
            return
        self._source_attempt(source)
        try:
            cut=context_cutoff(now)
            raw=fetch(wanted,(cut-timedelta(minutes=90)).isoformat(),cut.isoformat())
            rows=delayed_rows(raw,cut,wanted)
            with self.lock:
                # Preserve the last real measurement on a partial/empty response.
                for sym,row in rows.items():
                    if row['asof']>=(self._market_delayed_context.get(sym) or {}).get('asof',''):
                        self._market_delayed_context[sym]=row
                self.source_health[source]=('OK_DELAYED:'+str(len(rows))+'/'+str(len(wanted))
                    if rows else 'DEGRADED:NO_CONTEXT_BARS')
                d=self.source_diagnostics.setdefault(source,{})
                d.update(kind='MARKET_CONTEXT',state='OK' if rows else 'EMPTY',
                         last_success_at=utc_now().isoformat(),covered_symbols=len(rows),
                         requested_symbols=len(wanted),error=None,next_retry_at=None,
                         http_status=200,cached=False)
                d.pop('error_code',None)
        except Exception as exc:
            self.source_health[source]='DEGRADED:'+type(exc).__name__
            self._source_failure(source,exc)

    def _poll_world(self):
        """One bounded background worker, ten-minute cadence, per-source backoff."""
        for key, url in PUBLIC_FEEDS.items():
            if self._stop.is_set():
                return
            if time.time() < self.world_retry.get(key, 0):
                continue
            self._source_attempt(key)
            try:
                count = self._poll_rss(key, url)
                self.source_health[key] = ("OK_CONTEXT_DATE_ONLY:" if key in {"treasury","usgs"} else "OK_METADATA:") + str(count)
                self.world_retry.pop(key, None)
            except Exception as exc:
                self.world_retry[key] = time.time() + self._provider_backoff(exc,1800)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                state = "RETRYING" if self._transient_retry(key, exc) else "DEGRADED"
                self.source_health[key] = state + ":" + type(exc).__name__ + (":"+str(status) if status else "")
                self._source_failure(key, exc, self.world_retry[key], state=state)
        self._refresh_market_display_context()
        self._recompute_news_scores()
        from world_market_context import display_context,upcoming_calendar
        with self.lock:
            self.world = world_snapshot([asdict(x) for x in self.items],
                                        dict(self.regime_returns), self.market_asof,
                                        self.source_health, market_times=dict(self.market_times),
                                        market_windows=dict(self.market_windows))
            self.world["market_context"]=display_context(
                self.regime_returns,self.market_times,self.market_windows,
                self._market_delayed_context,utc_now(),self.cfg.stock_feed)
            self.world["source_diagnostics"] = self._source_diagnostics_snapshot()
            self.world["dated_context"] = sorted(
                list(self.context_news.get("treasury", []))[:5]+list(self.context_news.get("usgs", []))[:5],
                key=lambda row:(row["published_at"],row["url"]),reverse=True)[:10]
            self.world["calendar"] = upcoming_calendar(
                [{"at": d.isoformat(), "name": n, "source": "BLS"} for d, n in self.macro_events]
                + list(self.extra_calendar),utc_now())
            self.world["calendar_status"] = self.source_health.get("bls_calendar", "UNKNOWN")
            self.world["calendar_coverage"] = "BLS + official FOMC dates + EIA schedule; earnings unavailable"
            self.world["crypto"] = self._crypto_analysis()
            self._set_crypto_health(self.world["crypto"])
        if self.journal._enabled:
            from resource_policy import telemetry_allowed
            if telemetry_allowed(self.state_dir):
                try:
                    with self.journal._lock, closing(sqlite3.connect(self.journal.path, timeout=3)) as db, db:
                        db.execute("INSERT OR IGNORE INTO world_analysis VALUES(?,?)", (self.world["asof"], json.dumps(self.world)))
                        # Retain as-observed world analyses. The existing disk
                        # admission guard bounds further writes, never erases history.
                except sqlite3.Error:
                    pass
        print("GLOBAL_MARKET_INTELLIGENCE_V5 " + json.dumps({
            "asof": self.world["asof"], "events": len(self.world["events"]),
            "market_fresh": self.world["market_fresh"],
            "market_context_coverage":self.world["market_context"]["coverage"],
            "sources": self.world["source_health"], "mode": "PAPER/SIM",
            "coverage": self.world.get("coverage", {}),
            "sector_hypotheses": {k: v.get("hypothesis", 0)
                                  for k, v in self.world.get("sectors", {}).items()
                                  if v.get("hypothesis", 0)},
            "source_counts": {key: {field: value for field, value in row.items()
                                    if field in {"state", "fetched_items", "fresh_items", "accepted_items",
                                                 "last_success_at", "latest_published_at", "publication_precision"}}
                              for key, row in self.world["source_diagnostics"].items()
                              if key in PUBLIC_METADATA_SOURCES or key in {"treasury","usgs"}},
            "dated_context_items": len(self.world["dated_context"]),
            "dated_context_sample": [{field: row.get(field) for field in
                                      ("published_at", "title", "url", "publication_precision")}
                                     for row in self.world["dated_context"][:2]]}), flush=True)

    def _poll_rss(self, source: str, url: str) -> int:
        if source == "treasury":
            return self._poll_treasury_context(url)
        if source == "usgs":
            from treasury_source import parse_usgs_listing,parse_usgs_feed,USGS_FEED_URL
            # Only a verified format mismatch triggers one alternate official
            # request; respect provider backoff on HTTP or transport failure.
            if getattr(self,'_usgs_context_transport',None)!='OFFICIAL_RSS':
                try:
                    return self._poll_dated_context('usgs',url,parse_usgs_listing,
                                                    transport='OFFICIAL_HTML')
                except ValueError as exc:
                    if str(exc) not in {'TREASURY_LISTING_UNVERIFIED','TREASURY_MARKUP_DEPTH_BUDGET',
                                        'TREASURY_RECORD_BUDGET','TREASURY_RESPONSE_BUDGET'}:
                        raise
            try:
                result=self._poll_dated_context('usgs',USGS_FEED_URL,parse_usgs_feed,
                                                 cache_key='usgs_rss',transport='OFFICIAL_RSS')
            except Exception:
                # The feed now redirects to a blocked address; never stick to a
                # failing fallback, so the next poll tries the listing again.
                self._usgs_context_transport=None
                raise
            self._usgs_context_transport='OFFICIAL_RSS'
            return result
        cache = self.world_http_cache
        headers = cache.get(source, {})
        r = self._provider_get(url, timeout=(4, 10), headers=headers, stream=True)
        if r.status_code == 304:
            r.close()
            if not headers:
                raise ValueError("rss_unexpected_304")
            self._source_success(source, http_status=304, cached=True)
            return 0
        try:
            r.raise_for_status()
            body = bytearray()
            deadline = time.monotonic() + 20
            for chunk in r.iter_content(16384):
                body.extend(chunk)
                if len(body) > 512 * 1024:
                    raise ValueError("rss_response_budget")
                if time.monotonic() > deadline:
                    raise TimeoutError("rss_elapsed_budget")
            root = ET.fromstring(body)
        finally:
            r.close()
        if root.tag.split("}")[-1].lower() not in {"rss", "feed", "rdf"}:
            raise ValueError("invalid_rss")
        rows = []
        # Atom can contain several link elements. Prefer the article's alternate
        # link, never the Atom self link, and handle XHTML titles/DC dates.
        for node in [n for n in root.iter() if n.tag.split("}")[-1].lower() in {"item", "entry"}][:200]:
            fields = {c.tag.split("}")[-1].lower(): c for c in node}
            def value(*keys):
                return next(("".join(fields[k].itertext()).strip() for k in keys
                             if k in fields and "".join(fields[k].itertext()).strip()), "")
            title = value("title")
            desc = "" if source in PUBLIC_METADATA_SOURCES else value("description", "summary")
            links = [c for c in node if c.tag.split("}")[-1].lower() == "link"]
            link_node = next((c for c in links if c.attrib.get("rel", "alternate") == "alternate"), None)
            link = ((link_node.text or "").strip() or link_node.attrib.get("href", "")) if link_node is not None else ""
            stamp = value("pubdate", "published", "updated", "date")
            rows.append({"source": source, "headline": re.sub("<[^>]+>", " ", title),
                         "summary": re.sub("<[^>]+>", " ", desc), "url": link, "ts": stamp})
        if rows and not any(parse_ts(row["ts"]) for row in rows):
            raise ValueError("rss_no_valid_publication_dates")
        minimum = datetime.min.replace(tzinfo=UTC)
        # Publisher front-page feeds are often editorially ordered, not chronological.
        rows.sort(key=lambda row: parse_ts(row["ts"]) or minimum, reverse=True)
        selected = rows[:40]
        count = self._ingest_rows(selected)
        self._source_success(source, selected, count, http_status=r.status_code)
        # Cache validators only after validating and parsing the full response.
        cache[source] = {k: v for k, v in {
            "If-None-Match": r.headers.get("ETag"),
            "If-Modified-Since": r.headers.get("Last-Modified")}.items() if v}
        return count

    def _poll_treasury_context(self, url: str) -> int:
        """Treasury listing dates have no verified time: context only, no scores."""
        from treasury_source import parse_treasury_listing
        return self._poll_dated_context("treasury",url,parse_treasury_listing)

    def _poll_dated_context(self,source,url,parser,*,cache_key=None,transport=None):
        """Retain official calendar dates without scoring them as timed news."""
        cache_key=cache_key or source
        headers=self.world_http_cache.get(cache_key,{})
        response = self._provider_get(url, timeout=(4, 10), headers=headers, stream=True)
        try:
            if response.status_code == 304:
                if not headers:
                    raise ValueError("treasury_unexpected_304")
                self._source_success(source, http_status=304, cached=True)
                return 0
            response.raise_for_status()
            body = bytearray()
            deadline = time.monotonic() + 20
            for chunk in response.iter_content(16384):
                body.extend(chunk)
                if len(body) > 512*1024:
                    raise ValueError("treasury_response_budget")
                if time.monotonic() > deadline:
                    raise TimeoutError("treasury_elapsed_budget")
            now = utc_now()
            rows = parser(bytes(body), now=now, limit=20)
        finally:
            response.close()
        today = now.astimezone(ZoneInfo("America/New_York")).date()
        # Only today and yesterday are unambiguously inside 48 hours when no
        # time is published. Expose this as a two-calendar-day window, not an
        # invented midnight publication timestamp or exact article age.
        recent = [row for row in rows if (today-timedelta(days=1)).isoformat() <= row["published_at"] <= today.isoformat()]
        identities = {row["published_at"] + "|" + row["url"] for row in rows}
        new_items = len({row["published_at"] + "|" + row["url"] for row in recent} - self._dated_context_seen)
        with self.lock:
            self.context_news[source] = rows[:10]
            self._dated_context_seen = set(sorted(self._dated_context_seen | identities)[-400:])
            self.news_source_last_success[source] = now.isoformat()
            self._source_publication_times[source] = [row["published_at"] for row in rows]
            diagnostic = self.source_diagnostics.setdefault(source, {})
            diagnostic.update(state="OK_CONTEXT_DATE_ONLY", last_success_at=now.isoformat(),
                              http_status=response.status_code, fetched_items=len(rows), fresh_items=len(recent),
                              accepted_items=new_items, fresh_window_days=2, publication_precision="DATE",
                              publication_timezone="America/New_York",
                              latest_published_at=max(row["published_at"] for row in rows),
                              rejected_date_items=len(rows)-len(recent), cached=False, error=None, next_retry_at=None)
            diagnostic.pop("provider_code", None)
            diagnostic.pop("error_code",None)
            if transport is not None:
                diagnostic["transport"]=transport
            self.world_http_cache[cache_key] = {key: value for key, value in {
                "If-None-Match": response.headers.get("ETag"),
                "If-Modified-Since": response.headers.get("Last-Modified")}.items() if value}
        return new_items

    def _poll_official(self) -> None:
        # Federal Reserve monetary-policy RSS; BLS latest releases; EIA What's New RSS.
        # EIA What's New is preferable to editorial articles because it announces data products
        # (including energy releases) as they are published.
        sources = [
            ("fed", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
            ("bls", "https://www.bls.gov/feed/bls_latest.rss"),
            ("eia", "https://www.eia.gov/about/new/WNtest3.php"),
        ]
        for key, url in sources:
            self._source_attempt(key)
            try:
                n = self._poll_rss(key, url)
                self.source_health[key] = f"OK:{n}"
            except Exception as exc:
                self.source_health[key] = f"ERR:{type(exc).__name__}"
                self._source_failure(key, exc)

    # -------------------- scheduled macro-event radar --------------------
    def _calendar_success(self,source,rows):
        from world_market_context import upcoming_calendar
        now=utc_now()
        upcoming=upcoming_calendar(rows,now)
        with self.lock:
            d=self.source_diagnostics.setdefault(source,{})
            d.update(kind='CALENDAR',state='OK',last_success_at=now.isoformat(),
                     calendar_events=len(rows),next_event_at=upcoming[0]['at'] if upcoming else None,
                     http_status=200,error=None,cached=False,next_retry_at=None)
            d.pop('error_code',None)

    def _poll_extra_calendar(self):
        from economic_calendar import FED_CALENDAR, EIA_CALENDAR, fomc_events, eia_events
        events = []
        for key, url, parser in (("fomc_calendar", FED_CALENDAR, fomc_events), ("eia_calendar", EIA_CALENDAR, eia_events)):
            self._source_attempt(key)
            try:
                response = self._provider_get(url, timeout=(4, 10))
                response.raise_for_status()
                if len(response.content) > 1024*1024:
                    raise ValueError("CALENDAR_BUDGET")
                rows = parser(response.text, utc_now())
                if not rows:
                    raise ValueError("NO_VERIFIED_FUTURE_EVENTS")
                events.extend(rows)
                self.source_health[key] = "OK:"+str(len(rows))
                self._calendar_success(key,rows)
            except Exception as exc:
                self.source_health[key] = "DEGRADED:"+type(exc).__name__
                self._source_failure(key,exc)
        self.extra_calendar = events

    def _poll_bls_calendar(self) -> None:
        """Read the official BLS calendar. No API key required.

        We only use the schedule as a *risk veto* around releases. The bot never
        guesses the number before publication.
        """
        url = "https://www.bls.gov/schedule/news_release/bls.ics"
        self._source_attempt('bls_calendar')
        try:
            r = self.session.get(url, timeout=(5, 20))
            r.raise_for_status()
            text = r.text.replace("\r\n ", "").replace("\n ", "")
            events: List[Tuple[datetime, str]] = []
            current: Dict[str, str] = {}
            for raw in text.splitlines():
                line = raw.strip()
                if line == "BEGIN:VEVENT":
                    current = {}
                elif line == "END:VEVENT":
                    dt_raw = current.get("dtstart", "")
                    summary = current.get("summary", "BLS release")
                    m = re.search(r"(\d{8})T(\d{6})", dt_raw)
                    if m:
                        try:
                            naive = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
                            if "TZID=America/New_York" in dt_raw or "TZID=US/Eastern" in dt_raw:
                                d = naive.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
                            elif dt_raw.endswith("Z"):
                                d = naive.replace(tzinfo=UTC)
                            else:
                                d = naive.replace(tzinfo=ZoneInfo("America/New_York")).astimezone(UTC)
                            if d >= utc_now() - timedelta(days=1):
                                events.append((d, summary))
                        except Exception:
                            pass
                    current = {}
                elif line.startswith("DTSTART"):
                    current["dtstart"] = line
                elif line.startswith("SUMMARY:"):
                    current["summary"] = line.split(":", 1)[1].replace("\\,", ",")
            events.sort(key=lambda x: x[0])
            self.macro_events = events[:80]
            self.source_health["bls_calendar"] = f"OK:{len(self.macro_events)}"
            self._calendar_success('bls_calendar',[{'at':d.isoformat(),'name':n,'source':'BLS'}
                                                  for d,n in self.macro_events])
        except Exception as exc:
            self.source_health["bls_calendar"] = f"ERR:{type(exc).__name__}"
            self._source_failure('bls_calendar',exc)

    def _update_event_blackout(self) -> None:
        """Block new entries near major scheduled BLS releases.

        Window: 12 minutes before through 3 minutes after. Existing protective
        exits keep working; only new entries are vetoed.
        """
        now = utc_now()
        self.event_blackout = False
        self.next_macro_event = ""
        self.next_macro_event_ts = ""
        important = ("consumer price", "employment situation", "producer price", "job openings", "employment cost")
        for d, name in self.macro_events:
            low = name.lower()
            if not any(k in low for k in important):
                continue
            if d >= now - timedelta(minutes=3):
                self.next_macro_event = name
                self.next_macro_event_ts = d.isoformat()
                if d - timedelta(minutes=12) <= now <= d + timedelta(minutes=3):
                    self.event_blackout = True
                    self.global_risk = max(self.global_risk, 72.0)
                break

    # -------------------- SEC current filings --------------------
    def _load_sec_company_map(self) -> None:
        if self.sec_company_names and (time.time() - self.sec_map_loaded_ts) < 12 * 3600:
            return
        headers = {"User-Agent": os.getenv("SEC_USER_AGENT", "TradingBot-Intelligence-V4 github.com/aikongen2026/Trading-remote")}
        r = self._provider_get("https://www.sec.gov/files/company_tickers.json", headers=headers, timeout=(5, 20))
        r.raise_for_status()
        data = r.json()
        wanted = {normalize_symbol(x) for x in self.stock_symbols}
        out: Dict[str, str] = {}
        for row in data.values() if isinstance(data, dict) else []:
            if not isinstance(row, dict):
                continue
            t = normalize_symbol(row.get("ticker", ""))
            if t in wanted:
                out[t] = str(row.get("title") or "").strip().lower()
        self.sec_company_names = out
        self.sec_map_loaded_ts = time.time()

    def _poll_sec(self) -> None:
        # SEC fair-access requires a declared real operator and contact. Do not
        # invent one or rotate hosts/identities to get around a 403.
        agent = os.getenv("SEC_USER_AGENT", "").strip()
        self._source_attempt("sec")
        if not re.search(r"[^\s@]+@[^\s@]+\.[^\s@]+", agent):
            self.source_health["sec"] = "CONFIG_REQUIRED:CONTACT_REQUIRED"
            self._source_failure("sec", ValueError("CONTACT_REQUIRED"), state="CONFIG_REQUIRED")
            self.source_diagnostics["sec"]["error"] = "CONTACT_REQUIRED"
            self.external_retry_after["sec"] = time.time() + 24 * 3600
            return
        try:
            self._load_sec_company_map()
            headers = {"User-Agent": os.getenv("SEC_USER_AGENT", "TradingBot-Intelligence-V4 github.com/aikongen2026/Trading-remote")}
            rows = []
            for form in ("8-k", "10-q", "10-k"):
                url = "https://www.sec.gov/cgi-bin/browse-edgar"
                params = {"action": "getcurrent", "type": form, "company": "", "dateb": "", "owner": "include", "start": 0, "count": 100, "output": "atom"}
                r = self._provider_get(url, params=params, headers=headers, timeout=(5, 20))
                r.raise_for_status()
                root = ET.fromstring(r.content)
                ns = {"a": "http://www.w3.org/2005/Atom"}
                for e in root.findall(".//a:entry", ns):
                    title = (e.findtext("a:title", default="", namespaces=ns) or "").strip()
                    summary = (e.findtext("a:summary", default="", namespaces=ns) or "").strip()
                    updated = e.findtext("a:updated", default="", namespaces=ns)
                    link = ""
                    ln = e.find("a:link", ns)
                    if ln is not None:
                        link = ln.attrib.get("href", "")
                    low = title.lower()
                    syms: List[str] = []
                    for ticker, company in self.sec_company_names.items():
                        if company and company[:20] in low:
                            syms.append(ticker)
                    if not syms:
                        continue
                    rows.append({"source": "sec", "headline": f"Form {form.upper()} - {title}",
                                 "summary": summary, "url": link, "symbols": syms, "ts": updated})
            count = self._ingest_rows(rows)
            self.external_retry_after.pop("sec", None)
            self.source_health["sec"] = f"OK:{count}"
            self._source_success("sec", rows, count)
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            delay = 24 * 3600 if status == 403 else 3600
            self.external_retry_after["sec"] = time.time() + delay
            self._source_failure("sec", exc, self.external_retry_after["sec"])
            detail = f":{status}" if status is not None else ""
            self.source_health["sec"] = f"DEGRADED:{type(exc).__name__}{detail}:BACKOFF_{delay//60}M"

    # -------------------- cross-market regime --------------------
    def _market_regime(self) -> None:
        proxies = ["SPY", "QQQ", "IWM", "DIA", "SMH", "XLK", "XLF", "XLI", "XLV", "XLY", "XLP", "XLC", "XLU", "XLB", "XLE", "GLD", "TLT", "HYG", "USO", "UUP", "VIXY", "BNO", "UNG", "SLV", "CPER"]
        try:
            end = utc_now()
            start = end - timedelta(days=3)
            bars = self.api.bars(proxies, "5Min", 50, start.isoformat(), end.isoformat(), self.cfg.stock_feed)
            ret: Dict[str, float] = {}
            market_times = {}
            market_windows = {}
            for sym in proxies:
                arr = bars.get(sym) or []
                valid = {}
                for row in arr:
                    at = parse_ts(row.get("t"))
                    close = safe_float(row.get("c"))
                    if at and at + timedelta(minutes=5) <= end and math.isfinite(close) and close > 0:
                        valid[at] = close
                selected = sorted(valid.items())[-13:]
                vals = [close for _, close in selected]
                if len(vals) >= 2:
                    ret[sym] = pct(vals[0], vals[-1])
                    start_at = selected[0][0] + timedelta(minutes=5)
                    end_at = selected[-1][0] + timedelta(minutes=5)
                    market_times[sym] = end_at.isoformat()
                    market_windows[sym] = {"start": start_at.isoformat(), "end": end_at.isoformat(),
                                           "minutes": round((end_at-start_at).total_seconds()/60, 2),
                                           "bars": len(selected)}
            score = 50.0
            score += clamp(ret.get("SPY", 0) * 1600, -10, 10)
            score += clamp(ret.get("QQQ", 0) * 1200, -8, 8)
            score += clamp(ret.get("IWM", 0) * 900, -5, 5)
            score += clamp(ret.get("HYG", 0) * 1500, -5, 5)
            score -= clamp(ret.get("VIXY", 0) * 500, -6, 6)
            score -= clamp(ret.get("UUP", 0) * 350, -3, 3)
            # gold + bonds rising while equities fall often coincides with defensive/risk-off flow
            if ret.get("SPY", 0) < 0 and ret.get("GLD", 0) > 0:
                score -= 4
            if ret.get("SPY", 0) < 0 and ret.get("TLT", 0) > 0:
                score -= 3
            # abrupt oil move increases event risk; direction handled per sector separately
            oil_move = max(abs(ret.get("USO", 0)), abs(ret.get("XLE", 0)))
            if oil_move > 0.012:
                self.global_risk = max(self.global_risk, clamp(oil_move * 2600, 20, 75))
            self.regime_score = clamp(score, 0, 100)
            if self.regime_score >= 62:
                self.regime_label = "RISK_ON"
            elif self.regime_score <= 38:
                self.regime_label = "RISK_OFF"
            else:
                self.regime_label = "NEUTRAL"
            with self.lock:
                self.regime_returns = ret
                self.market_times = market_times
                self.market_windows = market_windows
                self.market_asof = max(market_times.values(), default="")
            self.source_health["market_regime"] = "OK"
        except Exception as exc:
            self.source_health["market_regime"] = f"ERR:{type(exc).__name__}"

    # -------------------- research factors / momentum regime --------------------
    @staticmethod
    def _rank_percentiles(values: Dict[str, float]) -> Dict[str, float]:
        if not values:
            return {}
        ordered = sorted(values.items(), key=lambda kv: kv[1])
        n = max(1, len(ordered) - 1)
        return {sym: i / n for i, (sym, _v) in enumerate(ordered)}

    def _daily_factor_model(self) -> None:
        """Slow-moving daily prior: residual/industry momentum + crash guard.

        Intraday execution remains driven by live data. The daily factor is only a
        directional prior so a one-minute signal does not fight a strong medium-
        horizon trend without extra evidence.
        """
        universe = list(dict.fromkeys(self.stock_symbols + ["SPY", "QQQ", "XLE"]))
        try:
            end = utc_now()
            start = end - timedelta(days=230)
            bars = self.api.bars(universe, "1Day", 150, start.isoformat(), end.isoformat(), self.cfg.stock_feed)
            raw: Dict[str, Dict[str, float]] = {}
            for sym in universe:
                arr = bars.get(sym) or []
                vals = [safe_float(x.get("c")) for x in arr if safe_float(x.get("c")) > 0]
                if len(vals) < 22:
                    continue
                r20 = pct(vals[-min(21, len(vals))], vals[-1])
                r60 = pct(vals[-min(61, len(vals))], vals[-1]) if len(vals) >= 30 else r20
                r120 = pct(vals[-min(121, len(vals))], vals[-1]) if len(vals) >= 70 else r60
                # Medium-horizon realised daily volatility, annualised.
                rets = [pct(a, b) for a, b in zip(vals[-21:-1], vals[-20:]) if a > 0]
                vol20 = (sum(x*x for x in rets) / max(1, len(rets))) ** 0.5 * math.sqrt(252.0) if rets else 0.0
                raw[sym] = {"r20": r20, "r60": r60, "r120": r120, "vol20": vol20}

            group_vals: Dict[str, List[float]] = defaultdict(list)
            for sym, d in raw.items():
                if sym in {"SPY", "QQQ", "XLE"}:
                    continue
                group_vals[group_for_symbol(sym)].append(d.get("r60", 0.0))
            group_avg = {g: sum(v)/len(v) for g, v in group_vals.items() if v}
            residual = {sym: d.get("r60", 0.0) - group_avg.get(group_for_symbol(sym), 0.0)
                        for sym, d in raw.items() if sym not in {"SPY", "QQQ", "XLE"}}
            res_rank = self._rank_percentiles(residual)
            r120_rank = self._rank_percentiles({s:d.get("r120",0.0) for s,d in raw.items() if s not in {"SPY","QQQ","XLE"}})
            group_rank = self._rank_percentiles(group_avg)

            scores: Dict[str, float] = {}
            debug: Dict[str, Dict[str, Any]] = {}
            for sym in self.stock_symbols:
                d = raw.get(sym)
                if not d:
                    continue
                g = group_for_symbol(sym)
                rp = res_rank.get(sym, 0.5)
                lp = r120_rank.get(sym, 0.5)
                gp = group_rank.get(g, 0.5)
                score = (rp - 0.5) * 14.0 + (lp - 0.5) * 8.0 + (gp - 0.5) * 8.0
                if d.get("r20", 0.0) > 0 and d.get("r60", 0.0) > 0:
                    score += 2.0
                elif d.get("r20", 0.0) < 0 and d.get("r60", 0.0) < 0:
                    score -= 2.0
                scores[normalize_symbol(sym)] = clamp(score, -16.0, 16.0)
                debug[normalize_symbol(sym)] = {
                    "r20": round(d.get("r20",0.0), 5), "r60": round(d.get("r60",0.0),5),
                    "r120": round(d.get("r120",0.0),5), "residual60": round(residual.get(sym,0.0),5),
                    "residual_rank": round(rp,3), "long_rank": round(lp,3),
                    "group": g, "group_momentum": round(group_avg.get(g,0.0),5),
                    "group_rank": round(gp,3), "vol20_ann": round(d.get("vol20",0.0),4),
                }

            # Daniel & Moskowitz style crash guard proxy: a sharp prior market decline,
            # high volatility, and a fast rebound are hazardous for static momentum.
            spy = raw.get("SPY") or {}
            spy_vals = [safe_float(x.get("c")) for x in (bars.get("SPY") or []) if safe_float(x.get("c")) > 0]
            r5 = pct(spy_vals[-min(6,len(spy_vals))], spy_vals[-1]) if len(spy_vals) >= 6 else 0.0
            r20 = safe_float(spy.get("r20"), 0.0)
            vol20 = safe_float(spy.get("vol20"), 0.0)
            crash = bool(r20 <= -0.05 and r5 >= 0.025 and vol20 >= 0.22)
            with self.lock:
                self.daily_factor_score = defaultdict(float, scores)
                self.daily_factor_debug = debug
                self.group_momentum = group_avg
                self.momentum_crash_risk = crash
                self.momentum_crash_debug = {
                    "spy_r5": round(r5,5), "spy_r20": round(r20,5),
                    "spy_vol20_ann": round(vol20,4), "active": crash,
                }
            self.source_health["daily_factors"] = f"OK:{len(scores)}"
            self._mark_live_source("daily_factors", covered_symbols=len(scores),
                                   requested_symbols=len(scores))
        except Exception as exc:
            self.source_health["daily_factors"] = f"ERR:{type(exc).__name__}"

    # -------------------- scheduling / scoring --------------------
    def refresh_if_due(self) -> None:
        """Kick due network refreshes in a background worker; never block trading decisions."""
        now = time.time()
        self._schedule_external_news(now)
        due = (
            now - self.last_run["alpaca_rest"] >= self._news_rest_interval()
            or now - self.last_run["calendar"] >= self.calendar_interval
            or now - self.last_run["regime"] >= self.regime_interval
            or now - self.last_run["factors"] >= self.factor_interval
            or now - self.last_run["persist"] >= self.persist_interval
        )
        if not due or not self._refresh_lock.acquire(blocking=False):
            return
        def worker() -> None:
            try:
                self._refresh_due_blocking()
            finally:
                self._refresh_lock.release()
        threading.Thread(target=worker, name="intel-refresh-v4", daemon=True).start()

    def _schedule_external_news(self, now):
        # Each slow provider has one bounded worker, separate from Alpaca REST,
        # regime and scoring. A failing provider cannot starve the news feed.
        jobs = (("gdelt", self.gdelt_interval, self._poll_gdelt),
                ("official", self.official_interval, self._poll_official),
                ("sec", self.sec_interval, self._poll_sec),
                ("context", 900, self._poll_context_news),
                ("world", WORLD_INTERVAL, self._poll_world),
                ("crypto_context", 300, self._refresh_crypto_world))
        discovery=getattr(self,"crypto_universe_research",None)
        if discovery is not None and discovery.should_run(now):
            jobs += (("crypto_discovery", 15, lambda: discovery.run(list(self.crypto_symbols))),)
        for key, interval, fn in jobs:
            if self._stop.is_set():
                return
            with self._external_lock:
                if key in self._external_running or now-self.last_run[key] < interval or now < self.external_retry_after.get(key,0):
                    continue
                self._external_running.add(key)
                self.last_run[key] = now
            def worker(k=key, task=fn):
                try:
                    with requests.Session() as session:
                        session.headers.update({'User-Agent':'TradingBot-Intelligence-V5.1/1.0'})
                        self._provider_local.session = session
                        task()
                    print('NEWS_SOURCE_REFRESH '+k+' '+json.dumps({s:self.source_health.get(s) for s in ({'gdelt':['gdelt'],'sec':['sec'],'official':['fed','bls','eia'],'context':['ecb','norges_bank'],'world':list(PUBLIC_FEEDS),'crypto_context':['crypto_analysis'],'crypto_discovery':[]}[k])}),flush=True)
                except Exception as exc:
                    print('NEWS_SOURCE_ERROR '+k+' '+type(exc).__name__,flush=True)
                finally:
                    self._provider_local.session = None
                    with self._external_lock:
                        self._external_running.discard(k)
            threading.Thread(target=worker, name="intel-"+key, daemon=True).start()

    def _poll_context_news(self):
        # Additional official macro context stays out of order scoring until
        # separately validated. No paid data sources or API keys.
        sources = (("ecb","https://www.ecb.europa.eu/rss/press.html"),
                   ("norges_bank","https://www.norges-bank.no/RSS/Pressemeldinger---Norges-Bank/"))
        for key,url in sources:
            try:
                r = requests.get(url, timeout=(4,10), headers={"Accept":"application/rss+xml, application/xml, text/xml"})
                r.raise_for_status()
                if len(r.content)>1024*1024:
                    raise ValueError("context_rss_budget")
                root=ET.fromstring(r.content)
                if root.tag.split("}")[-1].lower() not in {"rss","feed","rdf"}:
                    raise ValueError("invalid_context_rss")
                rows=[]
                for item in root.findall(".//item")[:30]:
                    dt=parse_ts(item.findtext("pubDate"))
                    title=html.unescape(item.findtext("title") or "").strip()
                    if dt is None or not title or not -120 <= (utc_now()-dt).total_seconds() <= 7*86400:
                        continue
                    rows.append({"title":title[:240],"published_at":dt.isoformat(),"source":key})
                with self.lock:
                    self.context_news[key]=rows[:5]
                    self.news_source_last_success[key]=utc_now().isoformat()
                    self.source_health[key]="OK_CONTEXT:"+str(len(rows))
                    d=self.source_diagnostics.setdefault(key,{})
                    d.update(last_success_at=utc_now().isoformat(),fetched_items=len(rows),
                             fresh_items=len(rows),fresh_window_days=7,error=None,
                             latest_published_at=max((r["published_at"] for r in rows),default=None))
            except Exception as exc:
                self.source_health[key]="DEGRADED:"+type(exc).__name__

    def _refresh_due_blocking(self) -> None:
        now = time.time()
        if now - self.last_run["alpaca_rest"] >= self._news_rest_interval():
            self.last_run["alpaca_rest"] = now
            self._poll_alpaca_news()
        if now - self.last_run["calendar"] >= self.calendar_interval:
            self.last_run["calendar"] = now
            self._poll_bls_calendar()
            self._poll_extra_calendar()
        self._update_event_blackout()
        for e in self.extra_calendar:
            when = parse_ts(e["at"]) if e.get("precision") == "TIME" else None
            if when and when-timedelta(minutes=12) <= utc_now() <= when+timedelta(minutes=3):
                self.event_blackout = True
        if now - self.last_run["regime"] >= self.regime_interval:
            self.last_run["regime"] = now
            self._market_regime()
        if now - self.last_run["factors"] >= self.factor_interval:
            self.last_run["factors"] = now
            self._daily_factor_model()
        self._recompute_news_scores()
        if now - self.last_run["persist"] >= self.persist_interval:
            self.last_run["persist"] = now
            self._persist()

    def news_score(self, symbol: str) -> float:
        return clamp(self.symbol_news_score.get(normalize_symbol(symbol), 0.0), -40, 40)

    def relative_strength(self, symbol: str, closes: List[float], lookback: int = 15) -> float:
        if len(closes) < 2:
            return 0.0
        n = min(max(2, lookback), len(closes))
        sym_ret = pct(closes[-n], closes[-1])
        grp = group_for_symbol(symbol)
        benchmark = BENCHMARK_BY_GROUP.get(grp, "SPY")
        bench_ret = self.regime_returns.get(benchmark, self.regime_returns.get("SPY", 0.0))
        diff = sym_ret - bench_ret
        return clamp(diff * 1600.0, -12, 12)

    def multi_timeframe_score(self, closes: List[float]) -> float:
        if len(closes) < 8:
            return 0.0
        score = 0.0
        for n, weight in ((5, 3.0), (15, 5.0), (60, 7.0)):
            if len(closes) >= n + 1:
                r = pct(closes[-n - 1], closes[-1])
                score += clamp(r * (450 / max(1, math.sqrt(n))), -weight, weight)
        # trend alignment between short/medium averages
        if len(closes) >= 30:
            ma8 = sum(closes[-8:]) / 8
            ma20 = sum(closes[-20:]) / 20
            ma30 = sum(closes[-30:]) / 30
            if ma8 > ma20 > ma30:
                score += 4
            elif ma8 < ma20 < ma30:
                score -= 4
        return clamp(score, -15, 15)

    def technical_strength(self, signal: int, debug: Dict[str, Any]) -> float:
        out = 0.0
        if signal > 0:
            out += 12
        elif signal < 0:
            out -= 12
        mom = safe_float(debug.get("mom"), 0.0)
        slope = safe_float(debug.get("slope_pct"), safe_float(debug.get("slope_fast_sma"), 0.0))
        last = safe_float(debug.get("last_move_pct"), 0.0)
        out += clamp(mom * 1800, -8, 8)
        out += clamp(slope * 3200, -6, 6)
        out += clamp(last * 1800, -5, 5)
        return clamp(out, -25, 25)

    def score_symbol(self, symbol: str, market: str, closes: List[float], signal: int,
                     debug: Dict[str, Any], profile: str = "active") -> Dict[str, Any]:
        # refresh_if_due() is called once per engine loop, not once per symbol.
        # This keeps 60+ symbol scans cheap while retaining the same current state.
        tech = self.technical_strength(signal, debug)
        mtf = self.multi_timeframe_score(closes)
        rel = self.relative_strength(symbol, closes) if market.upper() == "STOCK" else 0.0
        micro, micro_debug = self.microstructure_score(symbol, market)
        news = self.news_score(symbol)
        # V4.10 data-confidence: external news/macro sources are useful context, but
        # a timeout/reconnect must never be interpreted as "neutral news".
        # Down-weight only the external-data contribution while technical/price
        # signals continue to operate normally.
        source_keys = ("alpaca_news", "gdelt", "fed", "bls", "eia", "sec", "market_regime", "daily_factors")
        source_weights = {
            "alpaca_news": 1.25, "gdelt": 0.75, "fed": 0.75, "bls": 0.75,
            "eia": 0.50, "sec": 0.75, "market_regime": 1.25, "daily_factors": 1.00,
        }
        def _source_quality(v: Any) -> float:
            s = str(v or "").upper()
            if s.startswith(("OK", "CONNECTED", "REST_OK")):
                return 1.0
            if s.startswith(("REST_FALLBACK", "REST_ONLY", "RECONNECTING")):
                return 0.55
            if s.startswith("STARTING"):
                return 0.35
            return 0.0
        quality_den = sum(source_weights[k] for k in source_keys)
        quality_num = sum(source_weights[k] * _source_quality(self.source_health.get(k)) for k in source_keys)
        data_confidence = clamp(quality_num / max(quality_den, 1e-9), 0.0, 1.0)
        external_scale = 0.25 + 0.75 * data_confidence

        long_factor = self.daily_factor_score.get(normalize_symbol(symbol), 0.0) if market.upper() == "STOCK" else 0.0
        regime_component = (self.regime_score - 50.0) * 0.20 if market.upper() == "STOCK" else 0.0
        if market.upper() == "CRYPTO":
            # crypto is more sensitive to risk appetite, but cap the effect.
            regime_component = (self.regime_score - 50.0) * 0.10
        # Only external-data terms are damped when sources are degraded.
        news *= external_scale
        long_factor *= external_scale
        regime_component *= max(0.45, external_scale)
        risk_penalty = max(0.0, self.global_risk - 55.0) * 0.22
        g = group_for_symbol(symbol)
        if g in {"ENERGY", "DEFENSE"} and self.global_risk > 65:
            risk_penalty *= 0.35
        crash_penalty = 0.0
        if market.upper() == "STOCK" and self.momentum_crash_risk and g not in {"ENERGY", "DEFENSE"}:
            crash_penalty = 5.0
        composite = 50.0 + tech + mtf + rel + micro + news * 0.65 + long_factor * 0.70 + regime_component - risk_penalty - crash_penalty
        composite = clamp(composite, 0, 100)
        entry_threshold = 60.0 if profile == "active" else 67.0
        exit_threshold = 38.0 if profile == "active" else 42.0
        hard_risk_veto = bool(self.global_risk >= 88.0 and g not in {"ENERGY", "DEFENSE"})
        confidence = abs(composite - 50.0) * 2.0
        reason = (
            f"score={composite:.1f} tech={tech:+.1f} mtf={mtf:+.1f} rel={rel:+.1f} micro={micro:+.1f} "
            f"news={news:+.1f} long={long_factor:+.1f} regime={self.regime_score:.1f} risk={self.global_risk:.1f} "
            f"data_conf={data_confidence:.2f} crash_guard={self.momentum_crash_risk} "
            f"event_blackout={self.event_blackout} risk_veto={hard_risk_veto}"
        )
        return {
            "score": round(composite, 1),
            "confidence": round(clamp(confidence, 0, 100), 1),
            "data_confidence": round(data_confidence * 100.0, 1),
            "data_confidence_raw": round(data_confidence, 4),
            "entry_allowed": bool(signal > 0 and composite >= entry_threshold and not self.event_blackout and not hard_risk_veto),
            "exit_bias": bool(composite <= exit_threshold),
            "entry_threshold": entry_threshold,
            "exit_threshold": exit_threshold,
            "event_blackout": bool(self.event_blackout),
            "risk_veto": hard_risk_veto,
            "technical": round(tech, 2),
            "mtf": round(mtf, 2),
            "relative": round(rel, 2),
            "micro": round(micro, 2),
            "micro_debug": micro_debug,
            "news": round(news, 2),
            "long_factor": round(long_factor, 2),
            "long_factor_debug": self.daily_factor_debug.get(normalize_symbol(symbol), {}),
            "momentum_crash_risk": bool(self.momentum_crash_risk),
            "momentum_crash_debug": dict(self.momentum_crash_debug),
            "regime": round(self.regime_score, 2),
            "global_risk": round(self.global_risk, 2),
            "reason": reason,
        }

    def update_learning_outcomes(self, symbol: str, price: Any, bars=None) -> None:
        self.journal.update_outcomes(symbol, safe_float(price, 0.0), bars=bars)

    def record_decision(self, symbol: str, market: str, price: Any, signal: int, action: str, intelligence: Dict[str, Any], force: bool = False, observed_at: Optional[str] = None) -> None:
        # Normal trade-event calls remain sparse. V4.4 can force periodic candidate
        # snapshots so WAIT/blocked states become trainable data too.
        if not force and (not action or action in {"NONE", "HOLD"} and signal == 0):
            return
        context = dict(intelligence.get("context_json") or {})
        if "world_asof" not in context:
            world = dict(self.world)
            stamp = world.get("asof", "")
            if stamp and stamp <= (observed_at or utc_now().isoformat()):
                context.update(world_asof=stamp, event_ids=[e["id"] for e in world.get("events", [])[:12]])
        context["outcome_horizons_min"] = [5, 15, 60, 240, 1440]
        return self.journal.log({
            "ts": observed_at or utc_now().isoformat(), "symbol": symbol, "market": market,
            "price": safe_float(price, 0.0), "technical": intelligence.get("technical"),
            "mtf": intelligence.get("mtf"), "relative": intelligence.get("relative"),
            "news": intelligence.get("news"), "regime": intelligence.get("regime"),
            "global_risk": intelligence.get("global_risk"), "composite": intelligence.get("score"),
            "signal": signal, "action": action, "reason": intelligence.get("reason"),
            "probability_up": intelligence.get("probability_up"),
            "expected_value_bps": intelligence.get("expected_value_bps"),
            "take_profit_pct": intelligence.get("take_profit_pct"),
            "stop_loss_pct": intelligence.get("stop_loss_pct"),
            "estimated_cost_bps": intelligence.get("estimated_cost_bps"),
            "bot_version": intelligence.get("bot_version"),
            "event_type": intelligence.get("event_type"),
            "exit_reason": intelligence.get("exit_reason"),
            "client_order_id": intelligence.get("client_order_id"),
            "entry_client_order_id": intelligence.get("entry_client_order_id"),
            "group_id": intelligence.get("group_id"),
            "group_role": intelligence.get("group_role"),
            "order_id": intelligence.get("order_id"),
            "position_qty": intelligence.get("position_qty"),
            "avg_entry": intelligence.get("avg_entry"),
            "held_sec": intelligence.get("held_sec"),
            "peak_price": intelligence.get("peak_price"),
            "spread_bps": intelligence.get("spread_bps"),
            "quote_age_sec": intelligence.get("quote_age_sec"),
            "context_json": context,
        })

    def summary(self, *, crypto_states=None) -> Dict[str, Any]:
        from trade_health import crypto_display_snapshot
        with self.lock:
            world, source_health = crypto_display_snapshot(self.world, self.source_health,
                                                          crypto_states, utc_now().timestamp())
            latest = [asdict(x) for x in sorted(self.items, key=lambda item: item.ts, reverse=True)[:8]]
            return {
                "enabled": True,
                "version": "5.1-global-market-intelligence",
                "world": {**world, "crypto_discovery": self.crypto_universe_research.report()}
                    if getattr(self,"crypto_universe_research",None) is not None else dict(world),
                "regime_score": round(self.regime_score, 1),
                "regime_label": self.regime_label,
                "global_risk": round(self.global_risk, 1),
                "global_sentiment": round(self.global_sentiment, 1),
                "last_headline": self.last_headline,
                "last_source": self.last_source,
                "last_update": self.last_update,
                "source_health": dict(source_health),
                "news_source_last_success": dict(self.news_source_last_success),
                "source_diagnostics": self._source_diagnostics_snapshot(),
                "context_news": dict(self.context_news),
                "event_blackout": bool(self.event_blackout),
                "momentum_crash_risk": bool(self.momentum_crash_risk),
                "momentum_crash_debug": dict(self.momentum_crash_debug),
                "next_macro_event": self.next_macro_event,
                "next_macro_event_ts": self.next_macro_event_ts,
                "latest_news": latest,
            }
