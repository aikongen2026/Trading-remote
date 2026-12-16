#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Saxo SIM / Oslo Bors side engine for TradingBot V4.13.

Safety invariants:
- SIM ONLY. The REST base is hard-coded to Saxo's simulation gateway.
- Never reads/accepts a LIVE base URL.
- Disabled unless SAXO_SIM_ENABLED=true and SIM credentials are present.
- Uses the main TradingBot armed/paused/kill controls.
- Pauses new Norway traffic at 90% Render bandwidth usage.
- Has its own daily/monthly response-byte budget as a second cost guard.

This module is deliberately independent from Alpaca execution. It writes its
status to saxo_sim_status.json so the dashboard can surface it without coupling
the main US/crypto engine to Saxo availability.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests
import trend_risk


log = logging.getLogger(__name__)

SIM_BASE = "https://gateway.saxobank.com/sim/openapi"
SIM_TOKEN_URL = "https://sim.logonvalidation.net/token"
OSLO_TZ = ZoneInfo("Europe/Oslo")
DEFAULT_SYMBOLS = [
    "EQNR", "DNB", "KOG", "AKRBP", "NHY", "MOWI",
    "YAR", "TEL", "ORK", "TOM", "SALM", "SUBC",
]
# Oslo-tickere der Saxo bruker annet symbol eller navn enn Oslo Børs-tickeren.
# Gjelder kun oppslag i referansedata i SIM; ingen ordre eller risiko påvirkes.
SYMBOL_ALIASES: Dict[str, List[str]] = {
    "AKRBP": ["AKERBP", "AKER BP"],
    "SUBC": ["SUBSEA 7", "SUBSEA7"],
}


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on", "y"}


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(float(os.getenv(name, str(default)) or default))
    except Exception:
        value = default
    return max(low, min(high, value))


def _float_env(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)) or default)
    except Exception:
        value = default
    return max(low, min(high, value))


def _read_json(path: Path, default: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def _sma(values: List[float], n: int) -> Optional[float]:
    if len(values) < n or n <= 0:
        return None
    return sum(values[-n:]) / float(n)


def _pct(a: float, b: float) -> float:
    return (b / a - 1.0) if a else 0.0


class SaxoSimError(RuntimeError):
    pass


class SaxoHttpError(SaxoSimError):
    def __init__(self, status, path):
        self.status, self.path = int(status), path
        super().__init__(f"SAXO_SIM_HTTP_{status}: {path}")


class SaxoSimEngine:
    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / "saxo_sim_status.json"
        self.usage_path = self.state_dir / "render_usage.json"
        self.control_path = self.state_dir / "control.json"
        self.cache_path = self.state_dir / "saxo_sim_instruments.json"
        self.trade_log_path = self.state_dir / "saxo_sim_trades.jsonl"
        self.token_state_path = self.state_dir / "saxo_sim_tokens.json"

        self.enabled = _bool_env("SAXO_SIM_ENABLED", False)
        self.app_key = str(os.getenv("SAXO_SIM_APP_KEY") or "").strip()
        self.app_secret = str(os.getenv("SAXO_SIM_APP_SECRET") or "").strip()

        # Saxo rotates refresh tokens: the newly returned token invalidates the old one.
        # Keep the latest token pair on the persistent private Render disk so restarts
        # do not fall back to an invalid bootstrap refresh token from environment vars.
        self.token_store_error = None
        persisted_tokens = _read_json(self.token_state_path, None)
        if self.token_state_path.exists() and (
            not isinstance(persisted_tokens, dict)
            or persisted_tokens.get("environment") != "SIM"
            or not isinstance(persisted_tokens.get("access_token", ""), str)
            or not isinstance(persisted_tokens.get("refresh_token", ""), str)
            or not (persisted_tokens.get("access_token") or persisted_tokens.get("refresh_token"))
        ):
            self.token_store_error = "SAXO_SIM_TOKEN_STORE_INVALID"
        if not isinstance(persisted_tokens, dict):
            persisted_tokens = {}
        env_access = str(os.getenv("SAXO_SIM_ACCESS_TOKEN") or os.getenv("SAXO_SIM_TOKEN") or "").strip()
        env_refresh = str(os.getenv("SAXO_SIM_REFRESH_TOKEN") or "").strip()
        # Never combine one stored token with an unrelated bootstrap token.
        stored = self.token_state_path.exists()
        self.access_token = str(persisted_tokens.get("access_token") or "").strip() if stored else env_access
        self.refresh_token = str(persisted_tokens.get("refresh_token") or "").strip() if stored else env_refresh
        self.token_expires_at = self._expiry(persisted_tokens.get("access_expires_at"))
        self.refresh_expires_at = self._expiry(persisted_tokens.get("refresh_expires_at"))
        self.auth_error = None
        self._tokens_dirty = False
        self.account_connected = False
        self.last_account_poll = None
        self.poll_phase = 'STARTING'
        self.wake_event = threading.Event()
        self.last_successful_poll = None
        self._last_log = None
        self.cooldown_until = 0.0
        self.account_key = str(os.getenv("SAXO_SIM_ACCOUNT_KEY") or "").strip()

        self.poll_sec = _int_env("SAXO_SIM_POLL_SEC", 120, 60, 900)
        self.chart_refresh_sec = _int_env("SAXO_SIM_CHART_REFRESH_SEC", 600, 300, 3600)
        self.daily_budget_mb = _float_env("SAXO_SIM_DAILY_BUDGET_MB", 12.0, 1.0, 100.0)
        self.monthly_budget_mb = _float_env("SAXO_SIM_MONTHLY_BUDGET_MB", 250.0, 25.0, 1000.0)
        self.max_positions = _int_env("SAXO_SIM_MAX_POSITIONS", 3, 1, 10)
        self.qty = _int_env("SAXO_SIM_STOCK_QTY", 1, 1, 100)
        self.take_profit_pct = _float_env("SAXO_SIM_TAKE_PROFIT_PCT", 0.008, 0.002, 0.05)
        self.stop_loss_pct = _float_env("SAXO_SIM_STOP_LOSS_PCT", 0.005, 0.002, 0.05)
        self.min_momentum_pct = _float_env("SAXO_SIM_MIN_MOMENTUM_PCT", 0.003, 0.0005, 0.03)

        raw_symbols = str(os.getenv("SAXO_SIM_SYMBOLS") or "").strip()
        self.symbols = [
            x.strip().upper() for x in raw_symbols.replace(";", ",").split(",") if x.strip()
        ] or list(DEFAULT_SYMBOLS)
        self.symbols = list(dict.fromkeys(self.symbols))[:20]

        self.session = requests.Session()
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.instrument_cache: Dict[str, Dict[str, Any]] = {}
        self.chart_cache: Dict[str, Dict[str, Any]] = {}
        self.last_chart_refresh: Dict[str, float] = {}
        self.chart_denied_until = 0.0
        self.positions: Dict[int, Dict[str, Any]] = {}
        self.bytes_day = 0
        self.bytes_month = 0
        self.day_key = ""
        self.month_key = ""
        saved = _read_json(self.state_dir / "saxo_sim_traffic.json", {})
        self.day_key = saved.get("day_key", "")
        self.month_key = saved.get("month_key", "")
        self.bytes_day = int(saved.get("bytes_day", 0))
        self.bytes_month = int(saved.get("bytes_month", 0))

    @property
    def configured(self) -> bool:
        return bool(self.enabled and not self.token_store_error and (
            self.access_token or (self.refresh_token and self.app_key and self.app_secret)
        ))

    @staticmethod
    def _expiry(value: Any) -> float:
        try:
            value = float(value)
            return value if 0 < value < float("inf") else 0.0
        except (TypeError, ValueError):
            return 0.0

    def _missing_oauth(self) -> List[str]:
        return [name for name, value in (
            ("SAXO_SIM_REFRESH_TOKEN", self.refresh_token),
            ("SAXO_SIM_APP_KEY", self.app_key),
            ("SAXO_SIM_APP_SECRET", self.app_secret),
        ) if not value]

    def _budget_rollover(self) -> None:
        now = datetime.now(OSLO_TZ)
        dkey = now.strftime("%Y-%m-%d")
        mkey = now.strftime("%Y-%m")
        if self.day_key != dkey:
            self.day_key = dkey
            self.bytes_day = 0
        if self.month_key != mkey:
            self.month_key = mkey
            self.bytes_month = 0

    def _budget_ok(self) -> bool:
        self._budget_rollover()
        return (
            self.bytes_day < self.daily_budget_mb * 1024 * 1024
            and self.bytes_month < self.monthly_budget_mb * 1024 * 1024
        )

    def _render_allows_norway(self) -> bool:
        usage = _read_json(self.usage_path, {})
        try:
            pct = float((usage or {}).get("percent"))
        except Exception:
            return True
        # Norway sidecar pauses at 90%; the main engine keeps its own guard.
        return pct < 90.0

    def _record_bytes(self, request_bytes: int, response_bytes: int) -> None:
        self._budget_rollover()
        amount = max(0, request_bytes) + max(0, response_bytes)
        self.bytes_day += amount
        self.bytes_month += amount
        _write_json(self.state_dir / "saxo_sim_traffic.json", {
            "day_key": self.day_key, "month_key": self.month_key,
            "bytes_day": self.bytes_day, "bytes_month": self.bytes_month,
        })

    def _persist_tokens(self) -> None:
        if not (self.access_token or self.refresh_token):
            return
        payload = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "saved_at": _now_iso(),
            "environment": "SIM",
            "access_expires_at": self.token_expires_at,
            "refresh_expires_at": self.refresh_expires_at,
        }
        self.token_state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".saxo-tokens-", dir=self.token_state_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                os.chmod(tmp, 0o600)
                json.dump(payload, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.token_state_path)
            if os.name != "nt":
                dir_fd = os.open(self.token_state_path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            self._tokens_dirty = False
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _refresh_access_token(self) -> bool:
        # Only one refresh may consume the currently valid rotating token.
        with self.lock:
            return self._refresh_access_token_locked()

    def _refresh_access_token_locked(self) -> bool:
        if self._tokens_dirty:
            self._persist_tokens()
        if self.auth_error or self.token_store_error:
            raise SaxoSimError(self.auth_error or self.token_store_error)
        if not self._render_allows_norway() or not self._budget_ok():
            raise SaxoSimError("SAXO_SIM_TOKEN_REFRESH_GUARD")
        if not (self.refresh_token and self.app_key and self.app_secret):
            return False
        if self.refresh_expires_at and time.time() >= self.refresh_expires_at:
            self.auth_error = "SAXO_SIM_REAUTH_REQUIRED"
            raise SaxoSimError(self.auth_error)
        raw = f"{self.app_key}:{self.app_secret}".encode("utf-8")
        auth = base64.b64encode(raw).decode("ascii")
        r = self.session.post(
            SIM_TOKEN_URL,
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
            data={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
            timeout=20, allow_redirects=False,
        )
        if r.status_code >= 300:
            if r.status_code in {400, 401, 403}:
                # No token response bodies or credentials enter public status/logs.
                self.auth_error = "SAXO_SIM_REAUTH_REQUIRED"
            if r.status_code == 429:
                from corporate_backoff import retry_seconds
                self.cooldown_until = time.monotonic() + max(300, retry_seconds(r.headers.get("Retry-After")))
            self._record_bytes(len(str(r.request.body or "")), len(r.content or b""))
            raise SaxoSimError(f"SAXO_SIM_TOKEN_REFRESH_HTTP_{r.status_code}")
        data = r.json()
        token = str(data.get("access_token") or "").strip()
        if not token:
            raise SaxoSimError("SAXO_SIM_INVALID_TOKEN_RESPONSE")
        self.access_token = token
        new_refresh = str(data.get("refresh_token") or "").strip()
        if new_refresh:
            self.refresh_token = new_refresh
        now = time.time()
        ttl = self._expiry(data.get("expires_in"))
        refresh_ttl = self._expiry(data.get("refresh_token_expires_in"))
        self.token_expires_at = now + ttl if ttl else 0.0
        if new_refresh:
            self.refresh_expires_at = now + refresh_ttl if refresh_ttl else 0.0
        elif refresh_ttl:
            self.refresh_expires_at = now + refresh_ttl
        # Critical for Saxo: every refresh may rotate/replace the refresh token.
        self._tokens_dirty = True
        self._persist_tokens()
        # Persist rotated tokens BEFORE unrelated traffic accounting can fail.
        self._record_bytes(len(str(r.request.body or "")), len(r.content or b""))
        return True

    def _request(self, method: str, path: str, *, params: Dict[str, Any] | None = None,
                 body: Dict[str, Any] | None = None, retry_auth: bool = True) -> Any:
        if not path.startswith("/"):
            path = "/" + path
        url = SIM_BASE + path
        if SIM_BASE != "https://gateway.saxobank.com/sim/openapi" or not url.startswith("https://gateway.saxobank.com/sim/openapi/") or "live" in url.lower():
            raise SaxoSimError("SAXO_SIM_ONLY: live endpoint refused")
        if time.monotonic() < self.cooldown_until:
            raise SaxoSimError("SAXO_SIM_RATE_LIMIT: cooldown active")
        if not self._budget_ok():
            raise SaxoSimError("SAXO_TRAFFIC_BUDGET")
        if not self._render_allows_norway():
            raise SaxoSimError("RENDER_NORWAY_PAUSE")
        if self.auth_error or self.token_store_error:
            raise SaxoSimError(self.auth_error or self.token_store_error)
        if self._tokens_dirty:
            self._persist_tokens()
        if retry_auth and self.refresh_token and self.token_expires_at and time.time() >= self.token_expires_at - 60:
            if not self._refresh_access_token():
                raise SaxoSimError("SAXO_SIM_OAUTH_CONFIG_MISSING")
        if not self.access_token and not self._refresh_access_token():
            raise SaxoSimError("SAXO_SIM_TOKEN_MISSING")

        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }
        r = self.session.request(method, url, params=params, json=body, headers=headers, timeout=25, allow_redirects=False)
        req_size = len(json.dumps(body, ensure_ascii=False).encode("utf-8")) if body is not None else 0
        self._record_bytes(req_size, len(r.content or b""))
        if r.status_code == 401 and retry_auth and method.upper() == 'GET':
            if self.refresh_token and self.app_key and self.app_secret:
                if self._refresh_access_token():
                    return self._request(method, path, params=params, body=body, retry_auth=False)
            raise SaxoSimError(
                "SAXO_SIM_ACCESS_TOKEN_EXPIRED: OAuth refresh credentials are missing; "
                "missing: " + ", ".join(self._missing_oauth())
            )
        if r.status_code == 429:
            from corporate_backoff import retry_seconds
            self.cooldown_until = time.monotonic() + max(300, retry_seconds(r.headers.get("Retry-After")))
        if r.status_code >= 300:
            # Redact response bodies, tokens and account identifiers. A 403
            # on a quote endpoint is not a failed OAuth exchange.
            raise SaxoHttpError(r.status_code, path)
        return r.json() if r.content else {}

    def _discover_account(self) -> None:
        self.account_connected = False
        data = self._request("GET", "/port/v1/accounts/me", params={"$top": 50})
        rows = data.get("Data") if isinstance(data, dict) else None
        for row in rows or []:
            if bool(row.get("Active", True)) and row.get("AccountKey"):
                if self.account_key and self.account_key != str(row["AccountKey"]):
                    continue
                self.account_key = str(row["AccountKey"])
                self.account_connected = True
                self.last_account_poll = _now_iso()
                return
        raise SaxoSimError("SAXO_SIM_ACCOUNT_NOT_FOUND: configured account missing or inactive")

    @staticmethod
    def _is_norway_stock(row: Dict[str, Any], wanted: str) -> bool:
        if str(row.get("AssetType") or "").lower() != "stock":
            return False
        symbol = str(row.get("Symbol") or "").upper()
        currency = str(row.get("CurrencyCode") or "").upper()
        country = str(row.get("ExchangeCountry") or "").upper()
        exch = (str(row.get("ExchangeName") or "") + " " + str(row.get("ExchangeId") or "")).upper()
        wanted = wanted.upper()
        names = [wanted] + SYMBOL_ALIASES.get(wanted, [])
        symbol_match = any(symbol == n or symbol.startswith(n + ":") or symbol.startswith(n + " ") for n in names)
        if not symbol_match and wanted in SYMBOL_ALIASES:
            desc = str(row.get("Description") or "").upper()
            symbol_match = any(desc.startswith(n) for n in SYMBOL_ALIASES[wanted])
        norway = currency == "NOK" and (country in {"NO", "NORWAY"} or "OSLO" in exch or "XOSL" in symbol)
        return symbol_match and norway and row.get("Identifier") is not None

    def _discover_instruments(self) -> None:
        cached = _read_json(self.cache_path, {})
        if isinstance(cached, dict):
            self.instrument_cache = {
                str(k).upper(): v for k, v in cached.items() if isinstance(v, dict)
            }
        missing = [s for s in self.symbols if s not in self.instrument_cache]
        for sym in missing:
            selected = None
            for keyword in [sym] + SYMBOL_ALIASES.get(sym, []):
                data = self._request(
                    "GET", "/ref/v1/instruments",
                    params={"$top": 20, "AssetTypes": "Stock", "Keywords": keyword, "IncludeNonTradable": "false"},
                )
                rows = data.get("Data") if isinstance(data, dict) else None
                selected = next((r for r in (rows or []) if self._is_norway_stock(r, sym)), None)
                if selected:
                    break
            if selected:
                self.instrument_cache[sym] = {
                    "symbol": sym,
                    "saxo_symbol": selected.get("Symbol"),
                    "description": selected.get("Description"),
                    "uic": int(selected.get("Identifier")),
                    "asset_type": "Stock",
                    "currency": selected.get("CurrencyCode") or "NOK",
                    "exchange_id": selected.get("ExchangeId") or "",
                    "exchange_name": selected.get("ExchangeName") or "",
                }
        self.instrument_cache = {k: v for k, v in self.instrument_cache.items() if k in self.symbols}
        _write_json(self.cache_path, self.instrument_cache)

    def _prices(self) -> Dict[int, Dict[str, Any]]:
        uics = [str(x.get("uic")) for x in self.instrument_cache.values() if x.get("uic")]
        if not uics:
            return {}
        params: Dict[str, Any] = {
            "AssetType": "Stock",
            "Uics": ",".join(uics),
            "FieldGroups": "Quote,PriceInfo",
        }
        if self.account_key:
            params["AccountKey"] = self.account_key
        data = self._request("GET", "/trade/v1/infoprices/list", params=params)
        rows = data.get("Data") if isinstance(data, dict) else None
        out: Dict[int, Dict[str, Any]] = {}
        for row in rows or []:
            try:
                out[int(row.get("Uic"))] = row
            except Exception:
                pass
        return out

    def _chart(self, uic: int) -> List[float]:
        # Do not reuse cached charts or repeat a denied request during backoff.
        if time.monotonic() < self.chart_denied_until:
            raise SaxoHttpError(403, "/chart/v3/charts")
        key = str(uic)
        now = time.time()
        cached = self.chart_cache.get(key, {})
        if cached and now - self.last_chart_refresh.get(key, 0.0) < self.chart_refresh_sec:
            return list(cached.get("closes") or [])
        params: Dict[str, Any] = {
            "AssetType": "Stock",
            "Uic": int(uic),
            "Horizon": 5,
            "Count": 48,
            "ChartSampleFieldSet": "LastTraded",
            "FieldGroups": "Data,ChartInfo",
        }
        if self.account_key:
            params["AccountKey"] = self.account_key
        try:
            data = self._request("GET", "/chart/v3/charts", params=params)
        except SaxoHttpError as exc:
            if exc.status == 403:
                self.chart_denied_until = time.monotonic() + 1800
                self.chart_cache.clear()
                self.last_chart_refresh.clear()
            raise
        self.chart_denied_until = 0.0
        rows = data.get("Data") if isinstance(data, dict) else None
        closes = []
        for row in rows or []:
            try:
                value = float(row.get("Close"))
                if value > 0:
                    closes.append(value)
            except Exception:
                pass
        if closes:
            self.chart_cache[key] = {"closes": closes}
            self.last_chart_refresh[key] = now
        return closes

    def _load_positions(self) -> Dict[int, Dict[str, Any]]:
        data = self._request("GET", "/port/v1/netpositions/me", params={"$top": 200})
        rows = data.get("Data") if isinstance(data, dict) else None
        found: Dict[int, Dict[str, Any]] = {}
        watched_uics = {int(x["uic"]) for x in self.instrument_cache.values() if x.get("uic")}
        for row in rows or []:
            base = row.get("NetPositionBase") if isinstance(row, dict) else None
            view = row.get("NetPositionView") if isinstance(row, dict) else None
            if not isinstance(base, dict):
                continue
            try:
                uic = int(base.get("Uic"))
                amount = float(base.get("Amount") or 0)
            except Exception:
                continue
            if uic not in watched_uics or amount == 0:
                continue
            found[uic] = {
                "uic": uic,
                "amount": amount,
                "avg": float((view or {}).get("AverageOpenPrice") or 0),
                "current": float((view or {}).get("CurrentPrice") or 0),
                "pnl": float((view or {}).get("ProfitLossOnTrade") or 0),
                "net_position_id": row.get("NetPositionId"),
            }
        self.positions = found
        return found

    def _place_market(self, uic: int, side: str, amount: float) -> Dict[str, Any]:
        if not self.account_key:
            raise SaxoSimError("No Saxo SIM AccountKey")
        if side not in {"Buy", "Sell"}:
            raise SaxoSimError("Invalid side")
        body = {
            "AccountKey": self.account_key,
            "Amount": float(abs(amount)),
            "AssetType": "Stock",
            "BuySell": side,
            "OrderType": "Market",
            "ManualOrder": False,
            "Uic": int(uic),
            "OrderDuration": {"DurationType": "DayOrder"},
        }
        result = self._request("POST", "/trade/v2/orders", body=body)
        event = {
            "ts": _now_iso(), "paper": True, "broker": "SAXO_SIM",
            "uic": int(uic), "side": side, "amount": float(abs(amount)),
            "response": result,
        }
        with self.trade_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return result

    @staticmethod
    def _oslo_open() -> bool:
        now = datetime.now(OSLO_TZ)
        if now.weekday() >= 5:
            return False
        # Standard Euronext Oslo continuous session. Holiday/half-day closures
        # still fail closed because Saxo will not provide a tradable market.
        return dtime(9, 0) <= now.time() < dtime(16, 20)

    def _control_allows_orders(self) -> bool:
        control = _read_json(self.control_path, {})
        if not isinstance(control, dict):
            return False
        return (bool(control.get("armed")) and not bool(control.get("paused"))
                and not bool(control.get("kill")) and not bool(control.get("test_mode"))
                and control.get("market_mode", "auto") in {"auto", "stocks"})

    def _status(self, **extra: Any) -> Dict[str, Any]:
        base = {
            "account_connected": self.account_connected,
            "last_account_poll": self.last_account_poll,
            "poll_phase": self.poll_phase,
            "positions": len(self.positions),
            "last_successful_poll": self.last_successful_poll,
            "enabled": self.enabled,
            "configured": self.configured,
            "auth_mode": "oauth_refresh" if (self.refresh_token and self.app_key and self.app_secret) else "manual_24h_token",
            "oauth_refresh_ready": bool(self.refresh_token and self.app_key and self.app_secret and not self.auth_error and not self.token_store_error),
            "token_persisted": bool(self.token_state_path.is_file() and not self.token_store_error and not self._tokens_dirty),
            "missing_oauth_fields": self._missing_oauth(),
            "paper": True,
            "environment": "SIM",
            "base_url": SIM_BASE,
            "symbols_requested": len(self.symbols),
            "symbols_resolved": len(self.instrument_cache),
            "poll_sec": self.poll_sec,
            "chart_refresh_sec": self.chart_refresh_sec,
            "chart_retry_after_sec": max(0, int(self.chart_denied_until-time.monotonic())),
            "daily_budget_mb": self.daily_budget_mb,
            "monthly_budget_mb": self.monthly_budget_mb,
            "traffic_day_mb": round(self.bytes_day / (1024 * 1024), 4),
            "traffic_month_mb": round(self.bytes_month / (1024 * 1024), 4),
            "render_pause_pct": 90.0,
            "render_gate": "OPEN" if self._render_allows_norway() else "PAUSED_AT_90_PERCENT",
            "oslo_session": "OPEN" if self._oslo_open() else "CLOSED",
            "last_update": _now_iso(),
        }
        base.update(extra)
        return base

    PROBE_TARGETS = (
        ("AAPL", "Stock"), ("MSFT", "Stock"), ("NVDA", "Stock"),
        ("ERIC B", "Stock"), ("Volvo", "Stock"), ("Novo Nordisk", "Stock"),
        ("EURUSD", "FxSpot"),
    )

    def _probe_markets_once(self) -> None:
        """One-time READ-ONLY survey of what the SIM account can see (no orders)."""
        marker = self.state_dir / "saxo_market_probe.json"
        if marker.exists():
            return
        result: Dict[str, Any] = {
            "ts": _now_iso(),
            "oslo_unresolved": [s for s in self.symbols if s not in self.instrument_cache],
            "found": {},
        }
        for keyword, asset_type in self.PROBE_TARGETS:
            entry: Dict[str, Any] = {"asset_type": asset_type}
            try:
                data = self._request("GET", "/ref/v1/instruments", params={
                    "$top": 5, "AssetTypes": asset_type, "Keywords": keyword,
                    "IncludeNonTradable": "false"})
                rows = [r for r in (data.get("Data") or []) if r.get("Identifier") is not None]
                if not rows:
                    entry["status"] = "NOT_FOUND"
                else:
                    row = rows[0]
                    entry.update(status="FOUND", symbol=row.get("Symbol"), exchange=row.get("ExchangeId"),
                                 currency=row.get("CurrencyCode"))
                    q = self._request("GET", "/trade/v1/infoprices", params={
                        "AssetType": asset_type, "Uic": int(row["Identifier"]),
                        "FieldGroups": "Quote,PriceInfo"})
                    quote = q.get("Quote") or {}
                    entry.update(
                        market_state=quote.get("MarketState"),
                        price_type_bid=quote.get("PriceTypeBid"),
                        delayed_minutes=quote.get("DelayedByMinutes"),
                        has_bid_ask=quote.get("Bid") is not None and quote.get("Ask") is not None,
                    )
            except Exception as exc:
                entry["status"] = "ERROR_" + (str(getattr(exc, "status", "")) or type(exc).__name__)
            result["found"][keyword] = entry
        _write_json(marker, result)
        log.warning("SAXO_PROBE %s", json.dumps(result, ensure_ascii=False, separators=(",", ":")))

    def refresh_once(self) -> Dict[str, Any]:
        self._budget_rollover()
        if not self.enabled:
            state = self._status(state="DISABLED", note="Set SAXO_SIM_ENABLED=true to enable Norway SIM.")
            _write_json(self.state_path, state)
            return state
        if self.token_store_error or self.auth_error:
            self.account_connected = False
            state = self._status(state="REAUTH_REQUIRED", error=self.token_store_error or self.auth_error)
            _write_json(self.state_path, state)
            return state
        if not self.configured:
            state = self._status(state="WAITING_FOR_SIM_TOKEN", note="Missing OAuth fields: " + ", ".join(self._missing_oauth()))
            _write_json(self.state_path, state)
            return state
        if not self._render_allows_norway():
            state = self._status(state="RENDER_GUARD", note="Norway SIM paused at Render >=90%.")
            _write_json(self.state_path, state)
            return state
        if not self._budget_ok():
            state = self._status(state="TRAFFIC_BUDGET", note="Norway module byte budget reached.")
            _write_json(self.state_path, state)
            return state

        self.poll_phase = "ACCOUNT"
        self._discover_account()
        self.poll_phase = "INSTRUMENTS"
        self._discover_instruments()
        self.poll_phase = "PROBE"
        try:
            self._probe_markets_once()
        except Exception:
            log.warning("SAXO_PROBE failed")
        self.poll_phase = "FX_SHADOW"
        try:
            from saxo_fx_shadow import FxShadow
            FxShadow(self.state_dir, self._request).run_once_per_day()
        except Exception:
            log.warning("SAXO_FX_SHADOW failed")
        self.poll_phase = "POSITIONS"
        positions = self._load_positions()
        self.poll_phase = "PRICES"
        prices = self._prices() if self._oslo_open() else {}
        log.info("SAXO_SIM account_confirmed=true symbols_resolved=%s positions=%s", len(self.instrument_cache), len(positions))
        rows: Dict[str, Any] = {}

        for symbol, inst in self.instrument_cache.items():
            uic = int(inst["uic"])
            qrow = prices.get(uic, {})
            quote = qrow.get("Quote") if isinstance(qrow, dict) else {}
            delayed = int((quote or {}).get("DelayedByMinutes") or 0) if isinstance(quote, dict) else 0
            price = None
            if isinstance(quote, dict):
                for key in ("Mid", "Ask", "Bid"):
                    try:
                        v = float(quote.get(key))
                        if v > 0:
                            price = v
                            break
                    except Exception:
                        pass
            closes: List[float] = []
            signal = 0
            momentum = 0.0
            if self._oslo_open():
                self.poll_phase = "CHART"
                closes = self._chart(uic)
                fast = _sma(closes, 6)
                slow = _sma(closes, 18)
                if len(closes) >= 7:
                    momentum = _pct(closes[-7], closes[-1])
                if fast and slow and closes:
                    signal = 1 if fast > slow and closes[-1] > fast and momentum >= self.min_momentum_pct else 0

            pos = positions.get(uic)
            action = "HOLD"
            if pos and price:
                avg = float(pos.get("avg") or 0)
                pnl_pct = _pct(avg, price) if avg > 0 else 0.0
                if self._oslo_open() and closes and delayed <= 15 and self._control_allows_orders() and (
                    pnl_pct >= self.take_profit_pct or pnl_pct <= -self.stop_loss_pct or signal <= 0
                ):
                    try:
                        self._place_market(uic, "Sell" if float(pos.get("amount") or 0) > 0 else "Buy", abs(float(pos.get("amount") or 0)))
                        action = "SIM_EXIT"
                    except Exception as exc:
                        action = f"EXIT_ERROR:{type(exc).__name__}"
            elif signal > 0 and not trend_risk.legacy_entries_enabled():
                # Trend is the core strategy: this intraday SIM engine only collects data.
                action = trend_risk.LEGACY_DATA_ONLY_ACTION
            elif (
                signal > 0 and price is not None and closes and self._oslo_open() and self._control_allows_orders()
                and len(positions) < self.max_positions and delayed <= 15
            ):
                try:
                    self._place_market(uic, "Buy", self.qty)
                    positions[uic] = {"uic": uic, "amount": float(self.qty), "avg": price or 0}
                    action = "SIM_BUY"
                except Exception as exc:
                    action = f"BUY_ERROR:{type(exc).__name__}"
            elif delayed > 15:
                action = "WAIT_DELAYED_DATA"
            elif not self._oslo_open():
                action = "WAIT_OSLO"

            rows[symbol] = {
                **inst,
                "price": price,
                "delayed_min": delayed,
                "signal": signal,
                "momentum_pct": round(momentum * 100.0, 3),
                "position": pos,
                "action": action,
            }

        self.poll_phase = "COMPLETE"
        self.last_successful_poll = _now_iso()
        state = self._status(
            state="RUNNING_SIM" if self.instrument_cache else "NO_RESOLVED_SYMBOLS",
            account_connected=self.account_connected,
            positions=len(positions),
            symbols=rows,
            note="Saxo simulation only. LIVE endpoints are hard-blocked.",
        )
        _write_json(self.state_path, state)
        return state

    def _log_status(self, state):
        marker = (state.get("state"), state.get("error"))
        if marker != self._last_log or state.get("state") == "RUNNING_SIM":
            log.warning("SAXO_SIM state=%s account_connected=%s symbols=%s/%s positions=%s traffic_day_mb=%s traffic_month_mb=%s last_poll=%s error=%s oauth_refresh_ready=%s token_persisted=%s missing_oauth_fields=%s",
                        state.get("state"), state.get("account_connected"), state.get("symbols_resolved"),
                        state.get("symbols_requested"), state.get("positions"), state.get("traffic_day_mb"),
                        state.get("traffic_month_mb"), state.get("last_successful_poll"), state.get("error", state.get("note", "")),
                        state.get("oauth_refresh_ready"), state.get("token_persisted"), state.get("missing_oauth_fields"))
            self._last_log = marker

    def run(self) -> None:
        log.warning("SAXO_SIM startup environment=SIM enabled=%s poll_sec=%s render_pause_pct=90", self.enabled, self.poll_sec)
        while not self.stop_event.is_set():
            try:
                state = self.refresh_once()
            except Exception as exc:
                state = self.failure_status(exc)
                _write_json(self.state_path, state)
            self._log_status(state)
            self.wake_event.wait(self.poll_sec)
            self.wake_event.clear()

    def failure_status(self, exc):
        # Preserve only a freshly verified account state for downstream
        # failures. The worker never places further orders on a failed poll.
        if self.poll_phase == "ACCOUNT" or self.auth_error or self.token_store_error:
            self.account_connected = False
        status = "REAUTH_REQUIRED" if self.auth_error or self.token_store_error else (
            "DATA_ACCESS_DENIED" if isinstance(exc, SaxoHttpError) and exc.status == 403 and self.account_connected
            else "ACCOUNT_ACCESS_DENIED" if isinstance(exc, SaxoHttpError) and exc.status == 403 else "ERROR")
        return self._status(state=status, error=str(exc) if isinstance(exc, SaxoHttpError) else type(exc).__name__,
                            http_status=exc.status if isinstance(exc, SaxoHttpError) else None,
                            failed_endpoint=exc.path if isinstance(exc, SaxoHttpError) else None,
                            note="SIM-poll avbrutt; Alpaca PAPER er uavhengig.")

    def start(self) -> None:
        threading.Thread(target=self.run, name="saxo-sim-norway", daemon=True).start()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()

