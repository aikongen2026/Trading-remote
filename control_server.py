#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Secure responsive dashboard / PWA for the trading bot.

Local mode:
  python control_server.py
  http://127.0.0.1:5050

Cloud mode is started by cloud_app.py. In public/cloud mode, set
DASHBOARD_PASSWORD and DASHBOARD_SECRET_KEY as environment secrets.
"""
from __future__ import annotations

import hmac
import math
import re
import json
import os
import secrets
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict
from state_storage import resolve_state_dir
from resource_policy import register_compact_responses, compact_status, disk_budget
from memory_runtime import HEAVY_WORK_LOCK, export_memory_status, memory_snapshot

from flask import Flask, Response, g, jsonify, redirect, render_template_string, request, session, url_for, send_file
from werkzeug.middleware.proxy_fix import ProxyFix

HERE = Path(__file__).resolve().parent
STATE_DIR = resolve_state_dir(HERE)
STATE_DIR.mkdir(parents=True, exist_ok=True)
CONTROL_PATH = STATE_DIR / "control.json"
STATUS_PATH = STATE_DIR / "status.json"
VERSION_PATH = HERE / "VERSION.txt"
MARKET_TERMINAL_HTML = (HERE / "templates" / "market-terminal.html").read_text(encoding="utf-8")
PERFORMANCE_VIEW_HTML = (HERE / "templates" / "performance-view.html").read_text(encoding="utf-8")
from app_version import runtime_version
BOT_VERSION = runtime_version()
BUILD_ID = os.getenv("RENDER_GIT_COMMIT", "local")[:12]
STARTED_AT = datetime.now(timezone.utc).isoformat()

app = Flask(__name__, static_folder=str(HERE / "static"), static_url_path="/static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
register_compact_responses(app)

PUBLIC_MODE = str(os.getenv("PUBLIC_MODE") or os.getenv("RENDER") or "").lower() in {"1", "true", "yes", "on"}
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "").strip()
AUTH_REQUIRED = PUBLIC_MODE or bool(DASHBOARD_PASSWORD)
if AUTH_REQUIRED and not DASHBOARD_PASSWORD:
    # Fail closed. A public dashboard without a password is not allowed.
    DASHBOARD_PASSWORD = secrets.token_urlsafe(32)
    print("WARNING: DASHBOARD_PASSWORD missing in public mode; generated temporary password for this boot:")

app.secret_key = os.getenv("DASHBOARD_SECRET_KEY") or secrets.token_urlsafe(48)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    SESSION_COOKIE_SECURE=PUBLIC_MODE or str(os.getenv("COOKIE_SECURE", "")).lower() in {"1", "true", "yes"},
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=64 * 1024,
)

_LOGIN_ATTEMPTS: Dict[str, list[float]] = {}
_PROFIT_TRADES_CACHE: Dict[int, tuple[float, Dict[str, Any]]] = {}
_EXPORT_LOCK = HEAVY_WORK_LOCK
_EVIDENCE_EXPORT_LOCK = threading.Lock()
_CONTROL_LOCK = threading.RLock()  # Serialize dashboard control changes


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def safe_read_json(path: os.PathLike[str] | str, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def safe_write_json(path: os.PathLike[str] | str, data: Any) -> None:
    path = str(path)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


class ControlStateUnavailable(RuntimeError):
    pass


def patch_control(patch: Dict[str, Any]) -> Dict[str, Any]:
    with _CONTROL_LOCK:
        control = safe_read_json(CONTROL_PATH, None)
        if not isinstance(control, dict):
            raise ControlStateUnavailable("control_unavailable")
        control.update(patch)
        control['control_revision'] = secrets.token_hex(12)
        safe_write_json(CONTROL_PATH, control)
        return control


def is_authed() -> bool:
    return (not AUTH_REQUIRED) or bool(session.get("auth"))


def login_rate_limited(ip: str) -> bool:
    now = time.time()
    arr = [t for t in _LOGIN_ATTEMPTS.get(ip, []) if now - t < 600]
    _LOGIN_ATTEMPTS[ip] = arr
    return len(arr) >= 8


def record_login_failure(ip: str) -> None:
    _LOGIN_ATTEMPTS.setdefault(ip, []).append(time.time())


@app.before_request
def require_login():
    p = request.path
    # The SIM OAuth callback validates one-time state and a dedicated browser
    # cookie. Keep the dashboard session cookie Strict, including during OAuth.
    public = p in {"/login", "/healthz", "/manifest.webmanifest", "/service-worker.js", "/saxo/oauth/callback", "/saxo/oauth/result", "/onedrive/oauth/callback", "/onedrive/oauth/result", "/api/onedrive/pair", "/api/google-drive/pair", "/api/kildestatus", "/api/kontroll", "/api/historikk", "/api/regnskap"} or p.startswith("/static/")
    from archive_relay import PATHS as archive_relay_paths
    if p in archive_relay_paths:
        # Exact routes authenticate GitHub OIDC themselves, never the dashboard.
        return None
    if public or is_authed():
        return None
    if viewer_request_allowed(p):
        g.read_only_viewer = True
        return None
    if p.startswith("/api/"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    return redirect(url_for("login", next=p))


# Read-only viewer for monitoring screenshots. Enabled only when
# STATUS_READ_TOKEN (32+ characters) is set. It covers GET on the dashboard
# page and the read APIs it polls; exports, downloads and every POST stay
# behind the dashboard login. No session or cookie is created.
VIEWER_HEADER = "X-Status-Token"
VIEWER_PATHS = frozenset({
    "/", "/api/status", "/api/control", "/api/profit_trades", "/api/analysis/status",
    "/api/report-storage", "/api/evidence-backup/status", "/api/market-discovery",
    "/api/market-chart", "/api/research",
})


def viewer_request_allowed(path: str) -> bool:
    given = request.headers.get(VIEWER_HEADER)
    if given is None or request.method not in ("GET", "HEAD") or path not in VIEWER_PATHS:
        return False
    expected = os.getenv("STATUS_READ_TOKEN", "").strip()
    if len(expected) < 32:
        return False
    key = "viewer:" + str(request.remote_addr or "?")
    if login_rate_limited(key):
        return False
    if hmac.compare_digest(str(given).encode(), expected.encode()):
        return True
    record_login_failure(key)
    return False


VIEWER_HTML = r"""
<style>#readOnlyBanner{position:fixed;top:0;left:0;right:0;z-index:99999;background:#5a4300;color:#fff;
font:700 13px system-ui;text-align:center;padding:4px}body{padding-top:22px}</style>
<div id="readOnlyBanner">KUN LESING – kontroller er låst</div>
<script>(function(){window.READ_ONLY_VIEW=true;const f=window.fetch;
window.fetch=function(u,o){const m=String((o&&o.method)||'GET').toUpperCase();
if(m!=='GET'&&m!=='HEAD')return Promise.reject(new Error('read_only_view'));return f(u,o)};
function lock(){document.querySelectorAll('button,input,select,textarea').forEach(e=>{e.disabled=true})}
document.addEventListener('DOMContentLoaded',lock);new MutationObserver(lock).observe(document.documentElement,{subtree:true,childList:true})})();</script>
"""


LOGIN_HTML = r"""
<!doctype html><html lang="no"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<link rel="manifest" href="/manifest.webmanifest"/>
<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png"/>
<link rel="apple-touch-icon" href="/static/icon-192.png"/>
<title>Trading Bot – innlogging</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:#08101d;color:#eef4ff;font-family:system-ui,-apple-system,Segoe UI,Roboto,Arial;padding:20px}
.card{width:min(420px,100%);background:#0f1a33;border:1px solid #24365a;border-radius:18px;padding:24px;box-shadow:0 20px 50px #0008}h1{font-size:24px;margin:0 0 8px}.muted{color:#9fb0cf;font-size:14px;margin-bottom:20px}input{width:100%;padding:14px 15px;border-radius:12px;border:1px solid #30466f;background:#081327;color:#fff;font-size:16px;margin:8px 0 14px}button{width:100%;padding:14px;border:0;border-radius:12px;background:#0f6f4e;color:#fff;font-weight:800;font-size:16px}.err{background:#4a1420;border:1px solid #8c2f49;padding:10px;border-radius:10px;margin-bottom:12px}.logo{width:54px;height:54px;border-radius:14px;background:#12264c;display:grid;place-items:center;font-size:28px;margin-bottom:14px}

    /* ===== NEON BOOST V2 - ONLY VISUAL ===== */
    :root{
      --line:#1697ff;
      --line2:#33d6ff;
      --line3:#7af7ff;
      --blue:#1f8fff;
      --cyan:#3de3ff;
      --cyan2:#a6fbff;
      --shadow:0 24px 70px rgba(0,0,0,.52);
      --glow:0 0 0 1px rgba(51,185,255,.26),0 0 24px rgba(0,153,255,.22);
      --glow-strong:0 0 0 1px rgba(92,220,255,.42),0 0 22px rgba(0,163,255,.32),0 0 56px rgba(0,108,255,.20);
    }
    body{
      background:
        radial-gradient(1200px 580px at 50% -80px,rgba(0,140,255,.32),transparent 62%),
        radial-gradient(760px 420px at 98% 10%,rgba(0,120,255,.16),transparent 58%),
        radial-gradient(880px 500px at 0% 55%,rgba(0,220,255,.10),transparent 60%),
        linear-gradient(180deg,#020912 0%,#020b16 42%,#01060d 100%);
    }
    body:before{
      opacity:.42;
      background-image:
        linear-gradient(rgba(66,160,220,.10) 1px,transparent 1px),
        linear-gradient(90deg,rgba(66,160,220,.08) 1px,transparent 1px);
      background-size:40px 40px;
    }
    body:after{
      width:980px;
      height:430px;
      top:-235px;
      border:1px solid rgba(73,211,255,.20);
      box-shadow:
        0 0 110px rgba(0,140,255,.22),
        inset 0 0 100px rgba(25,170,255,.08);
      background:
        repeating-radial-gradient(circle at 50% 100%,rgba(53,191,255,.12) 0 1px,transparent 1px 26px),
        repeating-linear-gradient(90deg,transparent 0 39px,rgba(55,178,255,.07) 40px 41px);
    }
    .topbar{
      border:1px solid rgba(42,157,255,.42);
      background:
        linear-gradient(180deg,rgba(2,15,30,.98),rgba(3,19,38,.90)),
        radial-gradient(760px 160px at 50% 0%,rgba(0,135,255,.18),transparent 72%);
      box-shadow:
        0 20px 48px rgba(0,0,0,.32),
        inset 0 -1px 0 rgba(80,220,255,.16),
        0 0 28px rgba(0,120,255,.12);
    }
    .topbar:before{
      inset:auto 20% 0 14%;
      height:72px;
      opacity:.55;
      background:
        linear-gradient(
          165deg,
          transparent 0 10%,
          rgba(66,220,255,.95) 11% 12%,
          transparent 13% 20%,
          rgba(40,154,255,.88) 21% 22%,
          transparent 23% 34%,
          rgba(102,235,255,.88) 35% 36%,
          transparent 37% 48%,
          rgba(60,165,255,.72) 49% 50%,
          transparent 51% 62%,
          rgba(86,231,255,.86) 63% 64%,
          transparent 65%
        );
      filter:drop-shadow(0 0 10px rgba(56,206,255,.65));
    }
    .wrap::before{
      content:"";
      position:absolute;
      top:58px;
      left:140px;
      right:140px;
      height:180px;
      pointer-events:none;
      opacity:.15;
      background:
        radial-gradient(circle at 50% 10%,rgba(90,220,255,.65),transparent 42%),
        linear-gradient(90deg,transparent 0 6%,rgba(74,214,255,.18) 7%,transparent 8% 17%,rgba(28,146,255,.16) 18%,transparent 19% 29%,rgba(68,228,255,.14) 30%,transparent 31%);
      clip-path:ellipse(50% 100% at 50% 0%);
      filter:blur(4px);
    }
    .brandMark{
      border:1px solid #37beff;
      background:linear-gradient(145deg,rgba(16,108,170,.92),rgba(5,29,55,.98));
      box-shadow:
        inset 0 0 30px rgba(80,236,255,.18),
        0 0 0 1px rgba(65,220,255,.18),
        0 0 24px rgba(0,165,255,.24),
        0 0 42px rgba(0,98,255,.14);
      color:#a5f6ff;
      text-shadow:0 0 20px rgba(100,231,255,.92);
    }
    h1{
      text-shadow:
        0 0 16px rgba(73,182,255,.18),
        0 0 28px rgba(0,140,255,.14);
    }
    .revBadge,
    .runChip.on,
    .systemBox,
    .btn.active,
    .filterBtn.active{
      box-shadow:
        0 0 0 1px rgba(79,216,255,.20),
        0 0 18px rgba(41,188,255,.20),
        0 0 34px rgba(0,110,255,.10);
    }
    .card,
    .sideCard,
    .kpiCard,
    .tableCard,
    .ordersDetails{
      border-color:rgba(35,145,214,.92) !important;
      box-shadow:
        0 18px 40px rgba(0,0,0,.28),
        0 0 0 1px rgba(22,133,212,.08),
        0 0 26px rgba(0,132,255,.12),
        inset 0 1px 0 rgba(255,255,255,.04),
        inset 0 0 38px rgba(0,146,255,.05);
    }
    .card:after,
    .sideCard:before{
      box-shadow:
        inset 0 0 0 1px rgba(81,221,255,.08),
        inset 0 0 24px rgba(51,164,255,.04);
    }
    .card:hover,
    .sideCard:hover,
    .kpiCard:hover{
      border-color:#39cbff !important;
      box-shadow:
        0 20px 44px rgba(0,0,0,.32),
        0 0 0 1px rgba(86,224,255,.14),
        0 0 30px rgba(40,196,255,.22),
        0 0 54px rgba(0,114,255,.12),
        inset 0 0 30px rgba(55,180,255,.05);
    }
    .cardHead,
    .tableHead{position:relative}
    .cardHead::after,
    .tableHead::after{
      content:"";
      position:absolute;
      left:0;
      right:0;
      bottom:-8px;
      height:1px;
      background:linear-gradient(90deg,transparent,rgba(65,218,255,.7),transparent);
      box-shadow:0 0 10px rgba(53,204,255,.4);
      opacity:.7;
    }
    .kpiCard{
      background:
        linear-gradient(145deg,rgba(7,37,68,.97),rgba(3,18,35,.94)),
        radial-gradient(220px 80px at 100% 0%,rgba(45,187,255,.18),transparent 70%);
    }
    .kpiCard:before{
      content:"";
      position:absolute;
      inset:0;
      pointer-events:none;
      background:linear-gradient(90deg,transparent 0 75%,rgba(98,233,255,.08) 100%);
      opacity:.7;
    }
    .kpiValue{
      text-shadow:
        0 0 14px rgba(79,221,255,.10),
        0 0 26px rgba(0,123,255,.08);
    }
    .kpiValue.pos{
      text-shadow:
        0 0 14px rgba(61,242,193,.22),
        0 0 28px rgba(0,170,255,.08);
    }
    .btn{
      border-color:#2d78aa;
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.05),
        0 5px 18px rgba(0,0,0,.14),
        0 0 0 1px rgba(28,114,178,.06);
    }
    .btn:hover{
      border-color:#48d7ff;
      box-shadow:
        0 10px 26px rgba(0,0,0,.24),
        0 0 16px rgba(58,210,255,.18),
        0 0 30px rgba(0,122,255,.10);
    }
    .heroControls .start{
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.09),
        0 0 20px rgba(6,225,150,.20),
        0 0 34px rgba(0,145,255,.08);
    }
    .heroControls .stop{
      box-shadow:
        0 0 18px rgba(244,174,33,.14),
        0 0 30px rgba(0,120,255,.05);
    }
    .heroControls .danger{
      box-shadow:
        0 0 20px rgba(255,44,91,.16),
        0 0 34px rgba(0,125,255,.06),
        inset 0 1px 0 rgba(255,255,255,.05);
    }
    .banner.good{
      box-shadow:
        0 0 18px rgba(24,220,162,.10),
        0 0 30px rgba(0,130,255,.08),
        inset 0 0 18px rgba(41,255,194,.04);
    }
    .banner.warn{
      box-shadow:
        0 0 18px rgba(255,189,61,.08),
        0 0 26px rgba(0,120,255,.05);
    }
    .banner.bad{
      box-shadow:
        0 0 18px rgba(255,72,110,.10),
        0 0 28px rgba(0,100,255,.04);
    }
    table{border-top:1px solid rgba(58,196,255,.10)}
    th{
      background:linear-gradient(180deg,#06253d,#04192b);
      box-shadow:inset 0 -1px 0 rgba(54,196,255,.10);
    }
    tbody tr:hover{
      background:linear-gradient(90deg,rgba(10,88,132,.42),rgba(4,36,61,.22));
      box-shadow:
        inset 3px 0 0 rgba(58,214,255,.46),
        0 0 16px rgba(0,120,255,.08);
    }
    .marketBadge.stock{box-shadow:0 0 12px rgba(52,196,255,.08)}
    .marketBadge.crypto{box-shadow:0 0 12px rgba(255,197,50,.06)}
    input, select{
      border-color:#2e759f;
      box-shadow:
        inset 0 0 14px rgba(0,98,164,.05),
        0 0 0 1px rgba(15,96,148,.03);
    }
    input:focus, select:focus{
      box-shadow:
        0 0 0 2px rgba(39,223,255,.14),
        0 0 16px rgba(39,223,255,.14),
        0 0 28px rgba(0,114,255,.08);
    }

    /* ===== FORSLAG 4 MATCH V3 - VISUAL ONLY ===== */
    /* Full-width command-center composition */
    .wrap{
      width:100%;
      max-width:none;
      margin:0;
      padding:14px 22px 42px 84px;
    }

    /* Decorative left HUD rail matching the concept image */
    .wrap::after{
      content:"⌂\A↗\A▥\A⚙\A◉\A▤\A↗";
      white-space:pre;
      position:fixed;
      z-index:12;
      left:16px;
      top:112px;
      width:48px;
      padding:12px 0 10px;
      text-align:center;
      color:#71ddff;
      font-size:17px;
      font-weight:900;
      line-height:52px;
      border:1px solid rgba(27,153,226,.72);
      border-radius:15px;
      background:
        linear-gradient(180deg,rgba(4,29,53,.95),rgba(2,16,32,.96)),
        radial-gradient(circle at 50% 0%,rgba(0,156,255,.18),transparent 48%);
      box-shadow:
        inset 0 0 24px rgba(15,161,255,.08),
        0 0 0 1px rgba(38,198,255,.08),
        0 0 28px rgba(0,133,255,.16),
        0 22px 45px rgba(0,0,0,.28);
      text-shadow:0 0 12px rgba(64,215,255,.72);
      pointer-events:none;
    }

    /* More cinematic background depth */
    body{
      background:
        radial-gradient(1000px 440px at 57% -60px,rgba(0,141,255,.34),transparent 62%),
        radial-gradient(900px 500px at 100% 28%,rgba(0,95,255,.12),transparent 65%),
        radial-gradient(900px 560px at 0% 70%,rgba(0,201,255,.08),transparent 64%),
        linear-gradient(180deg,#010914 0%,#010a14 48%,#01060c 100%);
    }
    body:before{
      opacity:.48;
      background-image:
        linear-gradient(rgba(39,149,215,.09) 1px,transparent 1px),
        linear-gradient(90deg,rgba(39,149,215,.075) 1px,transparent 1px);
      background-size:38px 38px;
      mask-image:linear-gradient(to bottom,#000 0%,rgba(0,0,0,.82) 68%,transparent 100%);
    }
    body:after{
      width:1250px;
      height:560px;
      top:-330px;
      border:1px solid rgba(73,211,255,.26);
      box-shadow:
        0 0 120px rgba(0,136,255,.24),
        inset 0 0 110px rgba(25,170,255,.10);
      background:
        repeating-radial-gradient(circle at 50% 100%,rgba(59,194,255,.13) 0 1px,transparent 1px 25px),
        repeating-linear-gradient(90deg,transparent 0 39px,rgba(55,178,255,.075) 40px 41px);
    }

    /* Header: graph + holographic globe */
    .topbar{
      min-height:92px;
      padding:12px 18px 16px;
      margin:0 0 10px;
      border:1px solid rgba(28,158,235,.72);
      border-top:1px solid rgba(63,205,255,.28);
      border-radius:14px;
      background:
        linear-gradient(180deg,rgba(2,16,31,.97),rgba(2,23,43,.92)),
        radial-gradient(700px 190px at 58% 0%,rgba(0,137,255,.18),transparent 70%);
      box-shadow:
        inset 0 1px 0 rgba(120,230,255,.08),
        inset 0 -1px 0 rgba(48,185,255,.14),
        0 0 0 1px rgba(0,108,190,.08),
        0 0 34px rgba(0,127,255,.14),
        0 20px 42px rgba(0,0,0,.26);
      overflow:hidden;
    }
    .topbar:before{
      inset:auto 18% 0 25%;
      height:78px;
      opacity:.72;
      background:
        linear-gradient(164deg,
          transparent 0 8%,
          rgba(62,216,255,.95) 9% 10%,
          transparent 11% 17%,
          rgba(24,132,255,.85) 18% 19%,
          transparent 20% 28%,
          rgba(93,230,255,.96) 29% 30%,
          transparent 31% 39%,
          rgba(28,139,255,.78) 40% 41%,
          transparent 42% 50%,
          rgba(76,220,255,.88) 51% 52%,
          transparent 53% 61%,
          rgba(32,151,255,.82) 62% 63%,
          transparent 64%);
      filter:drop-shadow(0 0 9px rgba(41,196,255,.72));
      clip-path:polygon(0 80%,7% 68%,13% 74%,20% 46%,27% 58%,34% 31%,41% 52%,48% 22%,55% 48%,62% 37%,69% 58%,76% 30%,84% 45%,91% 20%,100% 35%,100% 100%,0 100%);
    }
    .topbar:after{
      content:"";
      position:absolute;
      z-index:1;
      pointer-events:none;
      width:230px;
      height:230px;
      top:-105px;
      right:29%;
      border-radius:50%;
      border:1px solid rgba(67,210,255,.28);
      background:
        repeating-radial-gradient(circle at 50% 50%,transparent 0 24px,rgba(76,213,255,.09) 25px 26px),
        repeating-linear-gradient(0deg,transparent 0 21px,rgba(60,187,255,.08) 22px 23px),
        repeating-linear-gradient(90deg,transparent 0 29px,rgba(60,187,255,.07) 30px 31px),
        radial-gradient(circle at 42% 38%,rgba(38,180,255,.13),rgba(4,55,98,.05) 58%,transparent 72%);
      box-shadow:
        inset 0 0 40px rgba(42,186,255,.10),
        0 0 40px rgba(0,133,255,.18),
        0 0 75px rgba(0,106,255,.10);
      opacity:.88;
    }
    .topbar>*{position:relative;z-index:3}

    .brandMark{
      width:62px;
      height:62px;
      border:1px solid #31c9ff;
      border-radius:17px;
      background:linear-gradient(145deg,rgba(9,105,170,.96),rgba(3,27,54,.98));
      box-shadow:
        inset 0 0 32px rgba(73,229,255,.16),
        0 0 0 1px rgba(56,211,255,.14),
        0 0 17px rgba(20,190,255,.36),
        0 0 42px rgba(0,104,255,.20);
      color:#9cf8ff;
      text-shadow:0 0 17px rgba(89,235,255,.92);
    }
    h1{
      font-size:31px;
      text-shadow:
        0 0 12px rgba(90,221,255,.14),
        0 0 28px rgba(0,133,255,.16);
    }

    /* KPI strip stronger neon frames and chart feel */
    .kpiStrip{
      gap:8px;
      margin:9px 0 11px;
    }
    .kpiCard{
      min-height:74px;
      border:1px solid rgba(26,158,232,.90);
      border-radius:11px;
      background:
        linear-gradient(145deg,rgba(5,37,67,.98),rgba(2,19,38,.96)),
        radial-gradient(210px 86px at 100% 0%,rgba(36,174,255,.22),transparent 68%);
      box-shadow:
        inset 0 1px 0 rgba(153,235,255,.05),
        inset 0 0 28px rgba(0,128,220,.055),
        0 0 0 1px rgba(23,147,223,.08),
        0 0 16px rgba(0,139,255,.13),
        0 10px 26px rgba(0,0,0,.20);
    }
    .kpiCard:after{
      opacity:.78;
      right:-4px;
      bottom:-12px;
      width:105px;
      height:58px;
      filter:drop-shadow(0 0 6px rgba(35,205,255,.72));
    }
    .kpiCard:hover{
      transform:translateY(-2px);
      border-color:#50dcff;
      box-shadow:
        0 0 0 1px rgba(86,224,255,.26),
        0 0 24px rgba(33,193,255,.25),
        0 0 48px rgba(0,111,255,.13),
        0 12px 28px rgba(0,0,0,.25);
    }

    /* Main dashboard proportions closer to the concept */
    .mainGrid{
      grid-template-columns:minmax(520px,1.12fr) minmax(455px,.98fr) minmax(285px,.56fr);
      gap:9px;
      align-items:stretch;
    }

    /* High-energy blue sci-fi panels */
    .card,
    .sideCard,
    .tableCard,
    .ordersDetails{
      border:1px solid rgba(24,155,231,.92) !important;
      border-radius:12px;
      background:
        linear-gradient(150deg,rgba(5,31,56,.985),rgba(2,16,32,.975)),
        radial-gradient(460px 190px at 100% 0%,rgba(0,135,255,.105),transparent 65%);
      box-shadow:
        inset 0 1px 0 rgba(124,229,255,.055),
        inset 0 0 42px rgba(0,134,228,.045),
        0 0 0 1px rgba(34,176,255,.055),
        0 0 17px rgba(0,139,255,.14),
        0 17px 38px rgba(0,0,0,.32);
    }
    .card:before{
      opacity:.62;
      background:
        linear-gradient(122deg,rgba(46,218,255,.045),transparent 28%,rgba(21,111,255,.026)),
        linear-gradient(90deg,rgba(33,166,255,.14),transparent 1px) 0 0/74px 100%;
    }
    .card:after,
    .sideCard:before{
      box-shadow:
        inset 0 0 0 1px rgba(88,222,255,.075),
        inset 0 0 28px rgba(48,171,255,.045);
    }
    .card:hover,
    .sideCard:hover{
      border-color:#43d4ff !important;
      box-shadow:
        inset 0 1px 0 rgba(130,238,255,.08),
        0 0 0 1px rgba(78,218,255,.16),
        0 0 25px rgba(35,196,255,.23),
        0 0 52px rgba(0,105,255,.12),
        0 20px 42px rgba(0,0,0,.34);
    }
    .cardHead::after,
    .tableHead::after{
      bottom:-8px;
      background:linear-gradient(90deg,rgba(51,209,255,0),rgba(55,218,255,.95),rgba(26,138,255,.48),rgba(51,209,255,0));
      box-shadow:0 0 13px rgba(50,205,255,.60);
      opacity:.82;
    }

    /* Title icons more like illuminated HUD modules */
    .titleIcon{
      width:35px;
      height:35px;
      border-color:#2ab9ee;
      background:linear-gradient(180deg,#08628a,#07324b);
      color:#8bf8ff;
      box-shadow:
        inset 0 0 16px rgba(76,237,255,.10),
        0 0 14px rgba(0,177,255,.23);
      text-shadow:0 0 10px rgba(91,236,255,.72);
    }

    /* Brighter controls without changing behavior */
    .btn{
      border-color:#2f7cae;
      background:linear-gradient(180deg,rgba(9,49,84,.98),rgba(4,26,50,.98));
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.055),
        0 0 0 1px rgba(28,124,188,.04),
        0 7px 18px rgba(0,0,0,.16);
    }
    .btn:hover{
      border-color:#53dcff;
      box-shadow:
        0 0 17px rgba(58,211,255,.25),
        0 0 32px rgba(0,119,255,.12),
        0 9px 25px rgba(0,0,0,.24);
    }
    .btn.active{
      border-color:#38e7ff;
      background:linear-gradient(180deg,rgba(10,102,155,.96),rgba(5,49,91,.98));
      box-shadow:
        inset 0 0 0 1px rgba(77,229,255,.38),
        0 0 17px rgba(37,218,255,.42),
        0 0 34px rgba(0,110,255,.15);
    }
    .heroControls .start{
      border-color:#2bf5bc;
      background:linear-gradient(135deg,#078a68,#0aaa74);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.10),
        0 0 19px rgba(16,237,169,.34),
        0 0 38px rgba(0,141,255,.09);
    }
    .heroControls .stop{
      border-color:#f0b232;
      background:linear-gradient(135deg,#80540d,#a47112);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.075),
        0 0 18px rgba(255,180,38,.28),
        0 0 34px rgba(0,111,255,.06);
    }
    .heroControls .danger{
      border-color:#ff5176;
      background:linear-gradient(135deg,#901737,#c31b49);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.08),
        0 0 21px rgba(255,50,100,.30),
        0 0 39px rgba(0,116,255,.07);
    }

    /* Online/status glow */
    .banner.good{
      border-color:#20c998;
      background:
        linear-gradient(180deg,rgba(7,91,66,.98),rgba(3,56,43,.98)),
        radial-gradient(300px 70px at 75% 0%,rgba(65,255,207,.10),transparent 70%);
      box-shadow:
        inset 0 0 19px rgba(58,255,200,.045),
        0 0 16px rgba(24,220,162,.20),
        0 0 34px rgba(0,133,255,.075);
    }

    /* Right rail */
    .sideRail{gap:8px}
    .sideCard{
      box-shadow:
        inset 0 1px 0 rgba(123,228,255,.05),
        inset 0 0 30px rgba(0,127,219,.04),
        0 0 18px rgba(0,140,255,.13),
        0 14px 34px rgba(0,0,0,.30);
    }
    .exportBtn{
      border-color:#45dbff;
      background:linear-gradient(180deg,#0c90d1,#08669d);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.12),
        0 0 18px rgba(45,207,255,.31),
        0 0 34px rgba(0,114,255,.13);
    }

    /* Stronger lower terminal section */
    .tableCard{
      margin-top:9px;
      border-color:#1aa7ef !important;
      box-shadow:
        inset 0 1px 0 rgba(101,224,255,.055),
        inset 0 0 36px rgba(0,123,216,.045),
        0 0 0 1px rgba(39,190,255,.07),
        0 0 21px rgba(0,134,255,.15),
        0 20px 42px rgba(0,0,0,.31);
    }
    .tableHead{
      padding:11px 14px 9px;
      background:
        linear-gradient(180deg,rgba(7,53,89,.88),rgba(3,28,51,.60)),
        radial-gradient(380px 90px at 40% 0%,rgba(0,144,255,.09),transparent 72%);
    }
    th{
      background:linear-gradient(180deg,#062c49,#041c30);
      box-shadow:
        inset 0 -1px 0 rgba(54,196,255,.13),
        0 2px 8px rgba(0,0,0,.14);
    }
    tbody tr:nth-child(even){background:rgba(5,34,58,.33)}
    tbody tr:hover{
      background:linear-gradient(90deg,rgba(9,93,143,.48),rgba(4,39,68,.22));
      box-shadow:
        inset 3px 0 0 rgba(58,221,255,.62),
        0 0 19px rgba(0,130,255,.11);
    }
    .filterBtn.active{
      border-color:#3ee8ff;
      color:#f0feff;
      background:linear-gradient(180deg,#0d74ac,#074971);
      box-shadow:
        inset 0 0 11px rgba(55,229,255,.08),
        0 0 14px rgba(43,219,255,.39),
        0 0 28px rgba(0,109,255,.12);
    }

    /* Ambient bottom/city-floor reflection illusion */
    .ordersDetails::after,
    .tableCard::after{
      content:"";
      pointer-events:none;
      position:absolute;
      left:8%;
      right:8%;
      bottom:-26px;
      height:30px;
      background:radial-gradient(ellipse at center,rgba(12,157,255,.18),transparent 70%);
      filter:blur(8px);
      opacity:.68;
    }

    @media(max-width:1240px){
      .wrap{padding-left:20px}
      .wrap::after{display:none}
      .topbar:after{right:18%}
      .mainGrid{grid-template-columns:1.08fr .92fr}
    }
    @media(max-width:850px){
      .wrap{padding:10px 9px 30px}
      .topbar{min-height:0}
      .topbar:after{display:none}
    }
</style></head><body><div class="card"><div class="logo">📈</div><h1>Trading Bot</h1><div class="muted">Sikker fjernkontroll for PC og telefon.</div><div class="muted" style="margin-top:-12px">Samsung: Åpne nettsiden i <b>Chrome</b> og velg <b>⋮ → Legg til på startskjermen → Installer</b>. I Samsung Internet: <b>☰ → Legg til side på → Startskjerm</b>.</div>{% if error %}<div class="err">{{error}}</div>{% endif %}<form method="post"><input name="password" type="password" autocomplete="current-password" placeholder="Dashboard-passord" autofocus required><button type="submit">LOGG INN</button></form></div></body></html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_REQUIRED:
        session["auth"] = True
        return redirect(url_for("home"))
    error = ""
    if request.method == "POST":
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "unknown").split(",")[0].strip()
        if login_rate_limited(ip):
            error = "For mange feilforsøk. Vent noen minutter."
        else:
            supplied = str(request.form.get("password") or "")
            if hmac.compare_digest(supplied, DASHBOARD_PASSWORD):
                session.clear()
                session["auth"] = True
                session.permanent = True
                target = request.args.get("next") or "/"
                if not target.startswith("/") or target.startswith("//"):
                    target = "/"
                return redirect(target)
            record_login_failure(ip)
            error = "Feil passord."
    return render_template_string(LOGIN_HTML, error=error)


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


HTML = r"""<!-- Ingen doctype med vilje: siden er tegnet for quirks-modus; en doctype endrer layouten. -->
<html lang="no">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"/>
  <meta name="theme-color" content="#04111f"/>
  <meta name="apple-mobile-web-app-capable" content="yes"/>
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent"/>
  <link rel="manifest" href="/manifest.webmanifest"/>
  <link rel="apple-touch-icon" href="/static/icon-192.png"/>
  <title>Trading Bot</title>
  <style>
    :root{
      --bg:#010812;
      --bg2:#031222;
      --panel:rgba(3,18,35,.92);
      --panel2:rgba(5,28,50,.82);
      --panel3:rgba(8,39,68,.62);
      --line:#0b5d9b;
      --line2:#0b8fe0;
      --line3:#22c8ff;
      --text:#f4fbff;
      --muted:#78a8c8;
      --blue:#168cff;
      --cyan:#25dcff;
      --cyan2:#7af2ff;
      --teal:#1bf0c4;
      --green:#20e7a3;
      --amber:#ffc34a;
      --red:#ff436a;
      --purple:#9f7cff;
      --shadow:0 22px 60px rgba(0,0,0,.44);
      --glow:0 0 0 1px rgba(19,148,255,.16),0 0 22px rgba(0,145,255,.14);
      --glow-strong:0 0 0 1px rgba(53,193,255,.30),0 0 18px rgba(0,148,255,.24),0 0 42px rgba(0,106,255,.12);
    }

    *{box-sizing:border-box}
    html{background:var(--bg)}
    body{
      margin:0;
      min-height:100vh;
      color:var(--text);
      font-family:Inter,ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;
      background:
        radial-gradient(1100px 520px at 54% -80px,rgba(0,125,255,.25),transparent 64%),
        radial-gradient(760px 470px at 101% 6%,rgba(30,105,255,.15),transparent 58%),
        radial-gradient(680px 440px at -5% 50%,rgba(0,205,255,.08),transparent 60%),
        linear-gradient(180deg,#020d19 0%,#020a13 44%,#01070d 100%);
      -webkit-tap-highlight-color:transparent;
      overflow-x:hidden;
    }
    body:before{
      content:"";
      position:fixed;
      inset:0;
      pointer-events:none;
      z-index:0;
      opacity:.34;
      background-image:
        linear-gradient(rgba(36,135,196,.08) 1px,transparent 1px),
        linear-gradient(90deg,rgba(36,135,196,.06) 1px,transparent 1px);
      background-size:42px 42px;
      mask-image:linear-gradient(to bottom,#000 0%,rgba(0,0,0,.72) 58%,transparent 100%);
    }
    body:after{
      content:"";
      position:fixed;
      pointer-events:none;
      z-index:0;
      width:760px;
      height:360px;
      left:50%;
      top:-210px;
      transform:translateX(-50%);
      border-radius:50%;
      border:1px solid rgba(41,186,255,.12);
      box-shadow:
        0 0 90px rgba(0,130,255,.16),
        inset 0 0 70px rgba(17,149,255,.07);
      background:
        repeating-radial-gradient(circle at 50% 100%,rgba(33,172,255,.08) 0 1px,transparent 1px 28px),
        repeating-linear-gradient(90deg,transparent 0 39px,rgba(35,165,255,.05) 40px 41px);
    }

    .wrap{
      max-width:1580px;
      margin:0 auto;
      padding:17px 22px 44px;
      position:relative;
      z-index:1;
    }

    .topbar{
      position:sticky;
      top:0;
      z-index:20;
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:18px;
      padding:11px 12px 15px;
      margin:0 -2px;
      border:1px solid rgba(16,112,176,.28);
      border-top:0;
      border-radius:0 0 18px 18px;
      background:
        linear-gradient(180deg,rgba(1,12,25,.97),rgba(2,18,34,.88)),
        radial-gradient(500px 130px at 55% 0%,rgba(0,123,255,.14),transparent 70%);
      backdrop-filter:blur(20px) saturate(145%);
      box-shadow:
        0 16px 45px rgba(0,0,0,.30),
        inset 0 -1px 0 rgba(40,187,255,.10);
      overflow:hidden;
    }
    .topbar:before{
      content:"";
      position:absolute;
      inset:auto 30% 0 24%;
      height:54px;
      pointer-events:none;
      opacity:.32;
      background:
        linear-gradient(165deg,transparent 0 11%,rgba(36,196,255,.9) 12% 13%,transparent 14% 22%,rgba(26,146,255,.65) 23% 24%,transparent 25% 38%,rgba(60,224,255,.72) 39% 40%,transparent 41% 58%,rgba(41,169,255,.62) 59% 60%,transparent 61%);
      filter:drop-shadow(0 0 8px rgba(30,180,255,.45));
      clip-path:polygon(0 84%,7% 66%,15% 74%,23% 41%,31% 52%,39% 25%,48% 48%,57% 30%,66% 57%,74% 34%,84% 52%,92% 26%,100% 40%,100% 100%,0 100%);
    }
    .topbar>*{position:relative;z-index:2}

    .brand{display:flex;align-items:center;gap:15px;min-width:0}
    .brandMark{
      width:58px;
      height:58px;
      border:1px solid #1a9ae0;
      border-radius:18px;
      display:grid;
      place-items:center;
      background:
        linear-gradient(145deg,rgba(13,91,142,.82),rgba(3,22,42,.96));
      box-shadow:
        inset 0 0 28px rgba(38,211,255,.15),
        0 0 0 1px rgba(32,209,255,.12),
        0 0 26px rgba(0,157,255,.25);
      font-weight:950;
      font-size:18px;
      color:#74f5ff;
      text-shadow:0 0 15px rgba(51,220,255,.75);
      letter-spacing:-1px;
    }
    .brandCopy{min-width:0}
    .brandTitleRow{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
    h1{
      font-size:30px;
      line-height:1;
      margin:0;
      letter-spacing:-.75px;
      text-shadow:0 0 24px rgba(59,175,255,.18);
    }
    .revBadge{
      font-size:10px;
      font-weight:900;
      color:#a6f9ff;
      border:1px solid #0d89c9;
      background:linear-gradient(180deg,rgba(5,70,104,.86),rgba(3,38,62,.92));
      border-radius:999px;
      padding:5px 10px;
      letter-spacing:.055em;
      box-shadow:0 0 16px rgba(0,144,255,.16);
    }
    .sub{color:var(--muted);font-size:11px;line-height:1.5}
    .sub strong{color:#c9f4ff}
    .metaLine{display:flex;gap:9px;flex-wrap:wrap;margin-top:5px}
    .metaDot:before{
      content:"";
      display:inline-block;
      width:6px;
      height:6px;
      background:var(--teal);
      border-radius:50%;
      margin:0 7px 1px 0;
      box-shadow:0 0 12px var(--teal);
    }

    .navActions{display:flex;gap:9px;align-items:center;flex-wrap:wrap;justify-content:flex-end}
    .systemBox{
      display:flex;
      gap:9px;
      align-items:center;
      padding:9px 13px;
      border:1px solid #176395;
      border-radius:12px;
      background:linear-gradient(180deg,rgba(7,34,58,.90),rgba(4,23,40,.84));
      box-shadow:inset 0 0 18px rgba(0,151,255,.06),0 0 18px rgba(0,151,255,.07);
    }
    .systemBox .dot{margin-right:2px}
    .sysLabel{font-size:8px;color:#6d9dbd;letter-spacing:.13em}
    .sysValue{font-size:12px;font-weight:950}
    .runChip{
      padding:7px 10px;
      border-radius:999px;
      font-size:10px;
      font-weight:950;
      letter-spacing:.05em;
      border:1px solid;
      backdrop-filter:blur(8px);
    }
    .runChip.on{color:#71ffd5;border-color:#19aa7f;background:rgba(3,54,42,.83);box-shadow:0 0 14px rgba(25,215,159,.12)}
    .runChip.off{color:#ffe39a;border-color:#9a7627;background:rgba(61,44,6,.84)}
    .dot{width:10px;height:10px;border-radius:50%;background:#71809d}
    .dot.ok{background:#20efa4;box-shadow:0 0 6px #20efa4,0 0 17px rgba(32,239,164,.75);animation:pulseGlow 2s ease-in-out infinite}
    .dot.bad{background:#ff5579;box-shadow:0 0 14px #ff557955}
    .loginTag{font-size:11px;color:#9ec4dc}

    .btn{
      appearance:none;
      border:1px solid #246b9f;
      background:linear-gradient(180deg,rgba(10,43,72,.97),rgba(5,25,47,.97));
      color:#f0fbff;
      padding:11px 15px;
      border-radius:10px;
      cursor:pointer;
      font-weight:850;
      min-height:43px;
      transition:transform .16s ease,border-color .16s ease,box-shadow .16s ease,filter .16s ease;
      box-shadow:inset 0 1px 0 rgba(255,255,255,.04),0 5px 18px rgba(0,0,0,.12);
    }
    .btn:hover{
      border-color:#34c8ff;
      transform:translateY(-1px);
      box-shadow:0 8px 24px rgba(0,0,0,.22),0 0 18px rgba(19,179,255,.17);
      filter:brightness(1.07);
    }
    .btn:active{transform:translateY(0)}
    .btn.ghost{background:linear-gradient(180deg,rgba(8,31,56,.86),rgba(4,20,37,.88));text-decoration:none}
    .btn.active{
      border-color:#29dfff;
      color:#e3fbff;
      background:linear-gradient(180deg,rgba(10,82,126,.88),rgba(5,42,75,.94));
      box-shadow:inset 0 0 0 1px rgba(39,223,255,.36),0 0 17px rgba(39,223,255,.24);
    }

    .installHelp{
      display:none;
      background:linear-gradient(180deg,#0b3152,#09243e);
      border:1px solid #2787bd;
      border-radius:12px;
      padding:10px 12px;
      margin:10px 0;
      color:#def6ff;
      font-size:13px;
      box-shadow:var(--glow);
    }

    .kpiStrip{
      display:grid;
      grid-template-columns:repeat(7,minmax(0,1fr));
      gap:9px;
      margin:12px 0 13px;
    }
    .kpiCard{
      min-width:0;
      position:relative;
      overflow:hidden;
      padding:12px 13px;
      border:1px solid rgba(23,126,190,.72);
      border-radius:12px;
      background:
        linear-gradient(145deg,rgba(6,34,60,.96),rgba(3,19,37,.92)),
        radial-gradient(180px 70px at 100% 0%,rgba(31,172,255,.13),transparent 70%);
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.035),
        inset 0 0 30px rgba(0,104,188,.045),
        0 0 0 1px rgba(0,91,160,.06),
        0 8px 24px rgba(0,0,0,.14);
      transition:.18s ease;
    }
    .kpiCard:hover{
      border-color:#22bfff;
      transform:translateY(-1px);
      box-shadow:var(--glow-strong);
    }
    .kpiCard:after{
      content:"";
      position:absolute;
      right:-18px;
      bottom:-20px;
      width:95px;
      height:57px;
      opacity:.42;
      background:
        linear-gradient(155deg,transparent 0 10%,rgba(38,211,255,.72) 11% 12%,transparent 13% 28%,rgba(22,143,255,.65) 29% 30%,transparent 31% 44%,rgba(50,221,255,.58) 45% 46%,transparent 47%);
      clip-path:polygon(0 86%,14% 65%,26% 76%,39% 30%,51% 56%,65% 23%,78% 46%,90% 13%,100% 34%,100% 100%,0 100%);
      filter:drop-shadow(0 0 5px rgba(25,190,255,.55));
      pointer-events:none;
    }
    .kpiHead{
      display:flex;
      align-items:center;
      gap:8px;
      color:#89b9d6;
      font-size:9px;
      text-transform:uppercase;
      letter-spacing:.075em;
    }
    .kpiIcon{
      width:29px;
      height:29px;
      display:grid;
      place-items:center;
      border-radius:8px;
      color:#6eefff;
      background:linear-gradient(180deg,rgba(8,71,104,.88),rgba(4,37,60,.90));
      border:1px solid #176f94;
      font-size:13px;
      box-shadow:inset 0 0 13px rgba(46,229,255,.08),0 0 12px rgba(0,154,255,.06);
    }
    .kpiValue{
      font-weight:950;
      font-size:18px;
      margin-top:7px;
      white-space:nowrap;
      overflow:hidden;
      text-overflow:ellipsis;
      text-shadow:0 0 16px rgba(83,235,255,.08);
    }
    .kpiValue.pos{color:#3df2c1;text-shadow:0 0 14px rgba(61,242,193,.16)}
    .kpiValue.neg{color:#ff708d}
    .kpiValue.warn{color:#ffd16f}

    .mainGrid{
      display:grid;
      grid-template-columns:minmax(520px,1.08fr) minmax(430px,.95fr) 270px;
      gap:11px;
      align-items:stretch;
    }
    .card{
      background:
        linear-gradient(155deg,rgba(5,28,50,.95),rgba(2,15,30,.94)),
        radial-gradient(420px 180px at 100% 0%,rgba(0,133,255,.09),transparent 65%);
      border:1px solid rgba(16,112,177,.78);
      border-radius:14px;
      padding:15px;
      box-shadow:
        var(--shadow),
        inset 0 1px 0 rgba(255,255,255,.03),
        inset 0 0 35px rgba(0,122,214,.035);
      position:relative;
      overflow:hidden;
    }
    .card:before{
      content:"";
      position:absolute;
      inset:0;
      pointer-events:none;
      background:
        linear-gradient(120deg,rgba(39,205,255,.035),transparent 30%,rgba(25,124,255,.018)),
        linear-gradient(90deg,rgba(33,166,255,.12),transparent 1px) 0 0/78px 100%;
      opacity:.45;
    }
    .card:after{
      content:"";
      position:absolute;
      pointer-events:none;
      inset:0;
      border-radius:inherit;
      box-shadow:inset 0 0 0 1px rgba(38,194,255,.045);
    }
    .card>*{position:relative}
    .card h2{margin:0;font-size:20px;letter-spacing:-.3px;text-shadow:0 0 18px rgba(96,201,255,.10)}
    .card h3{margin:14px 0 8px;font-size:11px;color:#bfe3f4;text-transform:uppercase;letter-spacing:.075em}
    .cardHead{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px}
    .cardTitle{display:flex;align-items:center;gap:10px}
    .titleIcon{
      width:33px;
      height:33px;
      border-radius:9px;
      display:grid;
      place-items:center;
      color:#69f3ff;
      border:1px solid #1888b3;
      background:linear-gradient(180deg,#07526d,#073047);
      box-shadow:inset 0 0 16px rgba(70,244,221,.08),0 0 14px rgba(0,158,255,.10);
    }
    .cardHint{font-size:10px;color:#6f9cb9;margin-left:43px;margin-top:-9px;margin-bottom:12px}

    .heroControls{display:grid;grid-template-columns:1fr 1fr;gap:9px}
    .heroControls .btn{
      min-height:61px;
      font-size:15px;
      border-radius:11px;
      letter-spacing:.01em;
    }
    .heroControls .start{
      background:linear-gradient(135deg,#087f61,#09a46d);
      border-color:#20e8ab;
      box-shadow:inset 0 1px 0 rgba(255,255,255,.09),0 0 22px rgba(6,225,150,.18);
    }
    .heroControls .start:hover{box-shadow:0 0 24px rgba(6,225,150,.28),inset 0 1px 0 rgba(255,255,255,.10)}
    .heroControls .stop{
      background:linear-gradient(135deg,#77500d,#9a6d13);
      border-color:#e4aa2c;
      color:#fff5dc;
      box-shadow:0 0 18px rgba(244,174,33,.10);
    }
    .heroControls .danger{
      grid-column:1/-1;
      background:linear-gradient(135deg,#81152f,#b01a40);
      border-color:#ff5274;
      box-shadow:0 0 23px rgba(255,44,91,.14),inset 0 1px 0 rgba(255,255,255,.06);
    }
    .heroControls .danger:hover{box-shadow:0 0 28px rgba(255,44,91,.25)}
    .heroSub{display:block;font-size:10px;font-weight:650;opacity:.78;margin-top:3px}

    .controlSection{padding-top:2px}
    .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
    .segmented{display:grid;grid-template-columns:repeat(3,1fr);gap:7px}
    .segmented.two{grid-template-columns:repeat(2,minmax(0,180px))}
    .segmented .btn{width:100%;min-height:47px}
    .btn.good{
      background:linear-gradient(180deg,#07845d,#075440);
      border-color:#18be87;
      box-shadow:0 0 14px rgba(26,218,151,.08);
    }
    .profileRow .btn{min-width:135px}

    input,select{
      background:linear-gradient(180deg,#05192d,#031321);
      color:#edfaff;
      border:1px solid #286d9c;
      border-radius:9px;
      padding:11px 12px;
      font-size:14px;
      min-height:42px;
      outline:none;
      box-shadow:inset 0 0 14px rgba(0,98,164,.04);
    }
    input:focus,select:focus{
      border-color:#28d8ff;
      box-shadow:0 0 0 2px rgba(39,223,255,.12),0 0 14px rgba(39,223,255,.08);
    }
    .strategyRow{display:grid;grid-template-columns:minmax(0,1fr) 190px;gap:7px}
    .strategyRow select{width:100%}

    details.utility{
      margin-top:12px;
      border:1px solid #16527a;
      border-radius:10px;
      background:linear-gradient(180deg,rgba(5,28,48,.92),rgba(3,19,34,.92));
      overflow:hidden;
    }
    .utility summary{
      list-style:none;
      cursor:pointer;
      padding:11px 12px;
      font-weight:850;
      color:#c4e7f8;
      font-size:11px;
      display:flex;
      justify-content:space-between;
    }
    .utility summary::-webkit-details-marker{display:none}
    .utility summary:after{content:"＋";color:#52d9ec}
    .utility[open] summary:after{content:"−"}
    .utilityBody{padding:0 11px 12px;border-top:1px solid #123d59}
    .utilityBody .row{margin-top:10px}
    .muted{color:#739db7;font-size:10px;line-height:1.45}

    .banner{
      padding:12px 13px;
      border-radius:10px;
      margin-bottom:12px;
      font-weight:900;
      font-size:13px;
      box-shadow:inset 0 0 20px rgba(255,255,255,.02);
    }
    .banner.bad{background:linear-gradient(180deg,#531528,#3c1020);border:1px solid #a43756}
    .banner.good{
      background:linear-gradient(180deg,rgba(5,78,58,.96),rgba(3,49,39,.96));
      border:1px solid #20a77c;
      color:#caffef;
      box-shadow:0 0 18px rgba(24,220,162,.08),inset 0 0 18px rgba(41,255,194,.03);
    }
    .banner.warn{background:#49370e;border:1px solid #85661c;color:#ffe6a0}
    .banner.info{background:#102b40;border:1px solid #37627d;color:#d5e9f7}

    .statusGrid{display:grid;grid-template-columns:1fr 1fr;gap:0 12px}
    .statusItem{
      display:grid;
      grid-template-columns:118px minmax(0,1fr);
      gap:8px;
      align-items:center;
      min-height:33px;
      border-bottom:1px solid rgba(27,86,122,.38);
      font-size:11px;
    }
    .statusItem.wide{grid-column:1/-1;grid-template-columns:118px minmax(0,1fr)}
    .statusLabel{color:#7faac4}
    .statusVal{min-width:0;overflow:hidden;text-overflow:ellipsis}
    .mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
    .small{font-size:10px}
    .pill{
      display:inline-block;
      padding:3px 8px;
      border-radius:999px;
      font-weight:900;
      font-size:9px;
    }
    .pill.good{background:#063c2f;color:#55ffc1;border:1px solid #14795d;box-shadow:0 0 10px rgba(30,242,172,.06)}
    .pill.bad{background:#461425;color:#ff83a3;border:1px solid #7d2440}
    .pill.neutral{background:#102f4d;color:#bdeaff;border:1px solid #2b6687}
    .lastId{max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

    .sideRail{display:grid;gap:11px}
    .sideCard{
      position:relative;
      overflow:hidden;
      background:
        linear-gradient(155deg,rgba(5,29,51,.97),rgba(2,16,31,.95)),
        radial-gradient(180px 110px at 100% 0%,rgba(24,140,255,.09),transparent 70%);
      border:1px solid rgba(22,118,179,.78);
      border-radius:14px;
      padding:13px;
      box-shadow:var(--shadow),inset 0 0 24px rgba(0,122,212,.035);
    }
    .sideCard:before{
      content:"";
      position:absolute;
      pointer-events:none;
      inset:0;
      border-radius:inherit;
      box-shadow:inset 0 0 0 1px rgba(43,202,255,.05);
    }
    .sideCard:hover{border-color:#218bca}
    .sideTitle{display:flex;align-items:center;gap:8px;font-weight:950;font-size:15px;margin-bottom:8px}
    .sideTitle .accent{color:#ffd164}
    .profitRow{
      display:grid;
      grid-template-columns:62px 1fr 15px;
      gap:8px;
      align-items:center;
      padding:11px 0;
      border-bottom:1px solid rgba(30,78,108,.52);
      cursor:pointer;
      user-select:none;
      transition:.15s ease;
    }
    .profitRow:hover{background:linear-gradient(90deg,rgba(8,65,102,.32),transparent)}
    .profitLabel{color:#9bbbd0;font-size:10px}
    .profitValue{font-weight:950;text-align:right;font-size:17px}
    .profitValue.pos{color:#3ff2c0;text-shadow:0 0 12px rgba(63,242,192,.10)}
    .profitValue.neg{color:#ff708d}
    .profitValue.neutral{color:#d9ecf6}
    .profitPct{display:block;font-weight:650;font-size:9px;color:#7898af;margin-top:2px}
    .profitChev{color:#7092aa;font-size:10px}
    .profitDetails{display:none;padding:5px 0 8px;border-bottom:1px solid #183f5a}
    .profitDetails.open{display:block}
    .profitTrade{padding:7px 2px;border-bottom:1px dashed #17445f}
    .profitTradeTop{display:flex;justify-content:space-between;gap:7px;font-size:10px}
    .profitTradeSym{font-weight:900}
    .profitTradePnl{font-weight:900;color:#58f1bf}
    .profitTradeMeta,.profitFoot{font-size:9px;color:#719ab2;line-height:1.35;margin-top:6px}
    .profitTradeSummary,.profitLoading,.profitEmpty{font-size:10px;color:#91b4ca;padding:7px 2px}
    .exportBox select{width:100%;margin:4px 0 8px}
    .exportBtn{
      width:100%;
      min-height:43px;
      padding:9px 10px;
      background:linear-gradient(180deg,#0b7fbd,#075a91);
      border:1px solid #2fd4ff;
      border-radius:9px;
      color:#fff;
      font-weight:950;
      cursor:pointer;
      box-shadow:0 0 18px rgba(34,186,240,.13),inset 0 1px 0 rgba(255,255,255,.08);
    }
    .exportBtn:hover{box-shadow:0 0 24px rgba(34,186,240,.28)}

    .sectionSpace{margin-top:11px}
    .tableCard{
      padding:0;
      overflow:hidden;
      border-color:#1777ae;
      background:linear-gradient(180deg,rgba(4,26,46,.96),rgba(2,14,27,.96));
    }
    .tableHead{
      display:flex;
      justify-content:space-between;
      gap:12px;
      align-items:center;
      padding:12px 14px 10px;
      border-bottom:1px solid #16527a;
      background:linear-gradient(180deg,rgba(5,38,65,.72),rgba(4,26,46,.42));
    }
    .tableTitle{display:flex;align-items:center;gap:9px}
    .filterArea{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
    .filterBtn{
      border:1px solid #236b97;
      background:linear-gradient(180deg,#08233b,#06192b);
      color:#9fc4da;
      padding:7px 11px;
      border-radius:8px;
      font-size:9px;
      font-weight:900;
      cursor:pointer;
      transition:.15s ease;
    }
    .filterBtn:hover{border-color:#2ecfff;color:#e8fbff}
    .filterBtn.active{
      border-color:#27ddff;
      color:#e8fdff;
      background:linear-gradient(180deg,#0c6095,#073e69);
      box-shadow:0 0 15px rgba(37,216,255,.22),inset 0 0 12px rgba(37,216,255,.08);
    }
    .searchBox{
      min-height:33px!important;
      width:190px!important;
      padding:7px 10px!important;
      font-size:10px!important;
      background:#04192a!important;
    }
    .tableWrap{overflow:auto;max-width:100%;-webkit-overflow-scrolling:touch}
    table{width:100%;border-collapse:collapse;font-size:10px;min-width:1020px}
    th,td{
      padding:8px 9px;
      border-bottom:1px solid rgba(19,66,97,.46);
      text-align:left;
      white-space:nowrap;
    }
    th{
      color:#72a7c5;
      font-size:8px;
      text-transform:uppercase;
      letter-spacing:.07em;
      background:linear-gradient(180deg,#05223a,#04192b);
      position:sticky;
      top:0;
      z-index:2;
    }
    tbody tr:nth-child(even){background:rgba(5,31,51,.26)}
    tbody tr{transition:.13s}
    tbody tr:hover{
      background:linear-gradient(90deg,rgba(8,74,111,.36),rgba(4,36,61,.18));
      box-shadow:inset 3px 0 0 rgba(38,212,255,.32);
    }
    .symName{color:#f1fbff}
    .marketBadge{
      padding:3px 7px;
      border-radius:6px;
      font-size:8px;
      font-weight:900;
      background:#112b43;
      color:#b4d4e7;
    }
    .marketBadge.crypto{
      color:#ffe18e;
      border:1px solid #89681f;
      background:linear-gradient(180deg,#473510,#302407);
      box-shadow:0 0 8px rgba(255,197,50,.05);
    }
    .marketBadge.stock{
      color:#8ff2ff;
      border:1px solid #1f7392;
      background:linear-gradient(180deg,#0b3c50,#082d3c);
    }
    .edgeCell{color:#a6cee1}
    .pos{color:#53f0bd!important}
    .neg{color:#ff617f!important}

    .ordersDetails{
      margin-top:11px;
      border:1px solid #176292;
      border-radius:12px;
      background:linear-gradient(180deg,#041b31,#031522);
      overflow:hidden;
      box-shadow:var(--shadow);
    }
    .ordersDetails summary{
      cursor:pointer;
      list-style:none;
      padding:12px 15px;
      font-size:11px;
      font-weight:900;
      color:#b2d8ea;
    }
    .ordersDetails summary::-webkit-details-marker{display:none}
    .ordersDetails summary:after{content:" Vis";float:right;color:#52d9ec}
    .ordersDetails[open] summary:after{content:" Skjul"}
    .ordersDetails .tableHead{padding-top:9px}
    .statusNotes{margin-top:10px;padding-top:9px;border-top:1px solid #173f59}

    @keyframes pulseGlow{
      0%,100%{filter:brightness(1);box-shadow:0 0 5px #20efa4,0 0 14px rgba(32,239,164,.55)}
      50%{filter:brightness(1.18);box-shadow:0 0 8px #20efa4,0 0 23px rgba(32,239,164,.75)}
    }

    @media(max-width:1240px){
      .mainGrid{grid-template-columns:1.08fr .92fr}
      .sideRail{grid-column:1/-1;grid-template-columns:1fr 1fr}
      .kpiStrip{grid-template-columns:repeat(4,1fr)}
    }
    @media(max-width:850px){
      .wrap{padding:10px 9px 30px}
      .topbar{position:relative;align-items:flex-start;border-radius:0 0 14px 14px}
      .brandMark{width:46px;height:46px;border-radius:13px}
      .brandTitleRow h1{font-size:23px}
      .navActions{width:100%;justify-content:flex-start}
      .mainGrid{grid-template-columns:1fr}
      .sideRail{grid-column:auto;grid-template-columns:1fr}
      .kpiStrip{grid-template-columns:repeat(2,1fr)}
      .statusGrid{grid-template-columns:1fr}
      .statusItem.wide{grid-column:auto}
      .heroControls .btn{min-height:55px}
      .strategyRow{grid-template-columns:1fr}
      .segmented.two{grid-template-columns:1fr 1fr}
      .tableHead{align-items:flex-start;flex-direction:column}
      .filterArea{width:100%}
      .searchBox{width:100%!important}
      .card{padding:12px}
      .sub.desktopOnly{display:none}
      .topbar:before{display:none}
    }
    @media(max-width:480px){
      .kpiStrip{grid-template-columns:1fr 1fr}
      .kpiCard{padding:10px}
      .kpiValue{font-size:15px}
      .segmented{grid-template-columns:1fr}
      .segmented.two{grid-template-columns:1fr 1fr}
      .heroControls{grid-template-columns:1fr}
      .heroControls .danger{grid-column:auto}
      .systemBox{display:none}
      .navActions .btn{padding:9px 10px;min-height:38px}
      .statusItem{grid-template-columns:105px 1fr}
      .profileRow .btn{min-width:0;flex:1}
    }
    @media(prefers-reduced-motion:reduce){
      *,*:before,*:after{animation:none!important;transition:none!important}
    }
  
    /* Same HUD appearance, now keyboard/mouse accessible. */
    .hudRailActual{pointer-events:auto !important}
    .hudRailActual>div{cursor:pointer}
    .hudRailActual>div:focus-visible{outline:2px solid #78eaff;outline-offset:2px}
    .hudQuickPanel[hidden]{display:none !important}
    .hudQuickPanel{position:fixed;z-index:85;top:75px;left:68px;width:min(390px,calc(100vw - 85px));max-height:75vh;overflow:auto;padding:15px;background:linear-gradient(180deg,#041c35,#020f1e);color:#e6f8ff;border:1px solid #29cfff;border-radius:12px;box-shadow:0 12px 35px #000b;font:12px system-ui;line-height:1.5}
    .hudQuickTop{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px;font-size:15px}
    .hudQuickTop button{background:transparent;border:1px solid #2a789e;border-radius:7px;color:#b9f1ff;cursor:pointer;padding:3px 9px}
    /* A status popover is not a trading grid: avoid global table min-width rules. */
    #hudQuickPanel{box-sizing:border-box;width:min(460px,calc(100vw - 82px));overflow-x:hidden}
    #hudQuickPanel #hudQuickBody{width:100%;min-width:0;overflow-x:hidden}
    #hudQuickPanel .hudDataList{display:grid;grid-template-columns:minmax(0,1fr);min-width:0;width:100%}
    #hudQuickPanel .hudDataRow{display:grid;grid-template-columns:minmax(105px,36%) minmax(0,1fr);gap:12px;align-items:start;min-width:0;padding:9px 0;border-bottom:1px solid #174362}
    #hudQuickPanel .hudDataLabel{min-width:0;color:#9edaf0;font-weight:700;overflow-wrap:anywhere}
    #hudQuickPanel .hudDataValue{min-width:0;width:auto;max-width:100%;text-align:left;color:#effbff;white-space:normal;overflow-wrap:anywhere;word-break:break-word;user-select:text}
    #hudQuickPanel .hudDataValue.warn{color:#ffbf83}
    #hudQuickPanel .hudDataValue.ok{color:#6cf1c8}
    #hudQuickPanel .hudPanelNote{margin:12px 0 0;padding:10px 11px;border:1px solid #215371;border-radius:8px;background:#08263b;color:#b5dcf0;font-size:12px;overflow-wrap:anywhere}
    @media(max-width:480px){#hudQuickPanel{left:12px;top:64px;width:calc(100vw - 24px)}#hudQuickPanel .hudDataRow{grid-template-columns:minmax(90px,39%) minmax(0,1fr);gap:7px}}
    /* ===== FORSLAG 4 EXACT DESKTOP V4 - VISUAL/LAYOUT ONLY ===== */
    html,body{
      width:100vw !important;
      max-width:none !important;
      min-width:0 !important;
    }
    body{
      overflow-x:hidden !important;
      background:
        radial-gradient(1050px 460px at 57% -40px,rgba(0,145,255,.34),transparent 63%),
        radial-gradient(720px 390px at 100% 18%,rgba(0,104,255,.13),transparent 65%),
        radial-gradient(760px 520px at 0% 68%,rgba(0,205,255,.08),transparent 66%),
        linear-gradient(180deg,#010812 0%,#010914 49%,#01050b 100%) !important;
    }
    body:before{
      opacity:.52 !important;
      background-size:38px 38px !important;
    }

    /* The previous pseudo rail is disabled; this is a real layout element. */
    .wrap::after{display:none !important}
    .hudRailActual{
      position:fixed;
      z-index:60;
      left:14px;
      top:78px;
      bottom:22px;
      width:52px;
      display:flex;
      flex-direction:column;
      align-items:center;
      gap:12px;
      padding:12px 7px;
      color:#78eaff;
      font-size:19px;
      font-weight:950;
      border:1px solid rgba(32,171,244,.88);
      border-radius:15px;
      background:
        linear-gradient(180deg,rgba(4,28,53,.985),rgba(2,15,30,.985)),
        radial-gradient(circle at 50% 0%,rgba(0,164,255,.20),transparent 38%);
      box-shadow:
        inset 0 0 30px rgba(9,161,255,.08),
        0 0 0 1px rgba(62,214,255,.08),
        0 0 26px rgba(0,145,255,.22),
        0 18px 42px rgba(0,0,0,.35);
      text-shadow:0 0 14px rgba(76,224,255,.82);
      pointer-events:none;
    }
    .hudRailActual>div{
      width:36px;
      height:36px;
      flex:0 0 36px;
      display:grid;
      place-items:center;
      border:1px solid transparent;
      border-radius:10px;
      opacity:.85;
    }
    .hudRailActual .hudHome{
      border-color:#34cfff;
      color:#d2fbff;
      background:linear-gradient(180deg,#0d72a9,#07456d);
      box-shadow:
        inset 0 0 13px rgba(91,235,255,.13),
        0 0 15px rgba(35,207,255,.35);
      opacity:1;
    }

    .wrap{
      box-sizing:border-box !important;
      width:calc(100vw - 76px) !important;
      max-width:none !important;
      min-width:0 !important;
      margin:0 0 0 76px !important;
      padding:14px 18px 42px 8px !important;
    }

    .topbar{
      position:relative !important;
      min-height:100px !important;
      margin:0 0 9px !important;
      padding:12px 20px 15px !important;
      border:1px solid rgba(35,170,246,.90) !important;
      border-radius:13px !important;
      background:
        linear-gradient(180deg,rgba(2,15,30,.985),rgba(2,23,44,.945)),
        radial-gradient(720px 180px at 58% 0%,rgba(0,139,255,.20),transparent 72%) !important;
      box-shadow:
        inset 0 1px 0 rgba(123,231,255,.08),
        inset 0 -1px 0 rgba(61,201,255,.18),
        0 0 0 1px rgba(0,102,190,.08),
        0 0 28px rgba(0,139,255,.18),
        0 18px 40px rgba(0,0,0,.28) !important;
      overflow:hidden !important;
    }
    .topbar:before{
      display:none !important;
    }
    .topbar:after{
      display:none !important;
    }
    .brand{z-index:5 !important}
    .navActions{z-index:6 !important}

    .headerHeroArt{
      position:absolute;
      z-index:2;
      inset:0 250px 0 390px;
      overflow:hidden;
      pointer-events:none;
      opacity:.96;
    }
    .heroGrid{
      position:absolute;
      inset:0;
      opacity:.48;
      background-image:
        linear-gradient(rgba(43,177,255,.08) 1px,transparent 1px),
        linear-gradient(90deg,rgba(43,177,255,.07) 1px,transparent 1px);
      background-size:29px 29px;
      mask-image:linear-gradient(90deg,transparent,#000 18%,#000 82%,transparent);
    }
    .heroGlobe{
      position:absolute;
      width:245px;
      height:245px;
      left:46%;
      top:-120px;
      transform:translateX(-50%);
      border-radius:50%;
      border:1px solid rgba(79,218,255,.42);
      background:
        repeating-radial-gradient(circle at 50% 50%,transparent 0 23px,rgba(71,208,255,.10) 24px 25px),
        repeating-linear-gradient(0deg,transparent 0 22px,rgba(67,194,255,.085) 23px 24px),
        repeating-linear-gradient(90deg,transparent 0 30px,rgba(67,194,255,.075) 31px 32px),
        radial-gradient(circle at 42% 38%,rgba(38,180,255,.18),rgba(4,55,98,.06) 58%,transparent 72%);
      box-shadow:
        inset 0 0 45px rgba(42,186,255,.13),
        0 0 44px rgba(0,145,255,.24),
        0 0 78px rgba(0,105,255,.13);
    }
    .heroChart{
      position:absolute;
      left:0;
      right:0;
      bottom:2px;
      width:100%;
      height:74px;
      fill:none;
      stroke:#31cfff;
      stroke-width:2;
      vector-effect:non-scaling-stroke;
      filter:drop-shadow(0 0 6px rgba(49,207,255,.86));
      opacity:.74;
    }
    .headerTagline{
      position:absolute;
      z-index:5;
      right:14px;
      top:10px;
      color:#3dc9ff;
      font-size:8px;
      font-weight:900;
      line-height:1.45;
      letter-spacing:.08em;
      text-align:left;
      opacity:.85;
      text-shadow:0 0 12px rgba(31,185,255,.48);
      pointer-events:none;
      transform:translateX(70px);
    }
    .navActions{
      margin-right:88px;
    }

    .brandMark{
      width:64px !important;
      height:64px !important;
      border-radius:17px !important;
      border-color:#36d2ff !important;
      box-shadow:
        inset 0 0 32px rgba(78,234,255,.18),
        0 0 0 1px rgba(52,210,255,.16),
        0 0 17px rgba(17,193,255,.42),
        0 0 45px rgba(0,102,255,.22) !important;
    }
    h1{font-size:31px !important}

    .kpiStrip{
      grid-template-columns:repeat(7,minmax(0,1fr)) !important;
      gap:8px !important;
      margin:8px 0 9px !important;
    }
    .kpiCard{
      min-height:79px !important;
      padding:12px 13px !important;
      border:1px solid rgba(29,169,243,.96) !important;
      border-radius:10px !important;
      background:
        linear-gradient(145deg,rgba(5,38,69,.99),rgba(2,18,36,.97)),
        radial-gradient(210px 90px at 100% 0%,rgba(39,179,255,.24),transparent 68%) !important;
      box-shadow:
        inset 0 1px 0 rgba(149,237,255,.055),
        inset 0 0 30px rgba(0,134,225,.06),
        0 0 0 1px rgba(26,156,229,.08),
        0 0 18px rgba(0,144,255,.16),
        0 10px 25px rgba(0,0,0,.22) !important;
    }
    .kpiCard:after{
      opacity:.92 !important;
      width:112px !important;
      height:63px !important;
      right:-3px !important;
      bottom:-11px !important;
      filter:drop-shadow(0 0 7px rgba(39,213,255,.82)) !important;
    }
    .kpiValue{font-size:18px !important}

    .mainGrid{
      grid-template-columns:minmax(0,1.10fr) minmax(0,.99fr) 305px !important;
      gap:8px !important;
      align-items:stretch !important;
    }
    .controlCard,.statusCard{min-width:0 !important}
    .sideRail{min-width:0 !important;gap:8px !important}

    .card,.sideCard,.tableCard,.ordersDetails{
      border:1px solid rgba(28,166,242,.98) !important;
      border-radius:11px !important;
      background:
        linear-gradient(150deg,rgba(5,32,58,.99),rgba(2,15,31,.985)),
        radial-gradient(480px 195px at 100% 0%,rgba(0,140,255,.12),transparent 65%) !important;
      box-shadow:
        inset 0 1px 0 rgba(125,232,255,.06),
        inset 0 0 44px rgba(0,140,235,.05),
        0 0 0 1px rgba(39,185,255,.065),
        0 0 20px rgba(0,143,255,.18),
        0 18px 38px rgba(0,0,0,.34) !important;
    }
    .card:hover,.sideCard:hover{
      border-color:#4cddff !important;
      box-shadow:
        inset 0 1px 0 rgba(132,239,255,.09),
        0 0 0 1px rgba(85,225,255,.18),
        0 0 28px rgba(37,201,255,.27),
        0 0 54px rgba(0,108,255,.13),
        0 20px 42px rgba(0,0,0,.35) !important;
    }

    .heroControls .start{
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.12),
        0 0 20px rgba(18,240,171,.39),
        0 0 39px rgba(0,142,255,.10) !important;
    }
    .heroControls .stop{
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.09),
        0 0 20px rgba(255,180,38,.34),
        0 0 37px rgba(0,112,255,.07) !important;
    }
    .heroControls .danger{
      box-shadow:
        inset 0 1px 0 rgba(255,255,255,.09),
        0 0 22px rgba(255,48,99,.35),
        0 0 40px rgba(0,117,255,.08) !important;
    }
    .btn.active{
      border-color:#42edff !important;
      box-shadow:
        inset 0 0 0 1px rgba(79,234,255,.42),
        0 0 18px rgba(44,224,255,.46),
        0 0 36px rgba(0,113,255,.16) !important;
    }
    .banner.good{
      box-shadow:
        inset 0 0 21px rgba(58,255,200,.055),
        0 0 19px rgba(24,220,162,.24),
        0 0 35px rgba(0,133,255,.09) !important;
    }

    .tableCard{
      margin-top:8px !important;
      border-color:#20b3f7 !important;
      box-shadow:
        inset 0 1px 0 rgba(106,229,255,.06),
        inset 0 0 38px rgba(0,127,219,.05),
        0 0 0 1px rgba(43,197,255,.08),
        0 0 24px rgba(0,139,255,.18),
        0 20px 43px rgba(0,0,0,.32) !important;
    }
    .tableHead{
      background:
        linear-gradient(180deg,rgba(7,56,94,.91),rgba(3,29,52,.64)),
        radial-gradient(420px 90px at 40% 0%,rgba(0,148,255,.11),transparent 72%) !important;
    }
    th{
      background:linear-gradient(180deg,#07304e,#041d32) !important;
    }

    @media(max-width:1080px){
      .hudRailActual{display:none}
      .wrap{
        width:100vw !important;
        margin-left:0 !important;
        padding:10px 10px 30px !important;
      }
      .headerHeroArt,.headerTagline{display:none}
      .navActions{margin-right:0}
      .mainGrid{
        grid-template-columns:minmax(0,1.05fr) minmax(0,.95fr) !important;
      }
      .sideRail{
        grid-column:1/-1 !important;
        grid-template-columns:1fr 1fr !important;
      }
      .kpiStrip{grid-template-columns:repeat(4,1fr) !important}
    }
    @media(max-width:760px){
      .mainGrid{grid-template-columns:1fr !important}
      .sideRail{grid-column:auto !important;grid-template-columns:1fr !important}
      .kpiStrip{grid-template-columns:repeat(2,1fr) !important}
    }

    /* ===== FORSLAG 4 SINGLE PAGE V5 - VISUAL/LAYOUT ONLY ===== */
    /* Desktop target: one-screen 16:9 dashboard, same functions and DOM. */
    @media (min-width:1081px) and (min-height:720px){
      html,body{
        width:100% !important;
        height:100% !important;
        min-height:100% !important;
        overflow:hidden !important;
      }
      body{
        background:
          radial-gradient(1200px 470px at 55% -70px,rgba(0,146,255,.36),transparent 64%),
          radial-gradient(820px 470px at 100% 18%,rgba(0,107,255,.15),transparent 66%),
          radial-gradient(800px 540px at 0% 70%,rgba(0,211,255,.09),transparent 66%),
          linear-gradient(180deg,#010914 0%,#010a14 51%,#01060c 100%) !important;
      }
      body:before{
        opacity:.55 !important;
        background-size:36px 36px !important;
      }

      .hudRailActual{
        left:8px !important;
        top:10px !important;
        bottom:10px !important;
        width:46px !important;
        padding:10px 5px !important;
        gap:8px !important;
        border-color:#29cfff !important;
        background:
          linear-gradient(180deg,rgba(4,31,58,.99),rgba(2,15,31,.99)),
          radial-gradient(circle at 50% 0%,rgba(0,166,255,.22),transparent 38%) !important;
        box-shadow:
          inset 0 0 30px rgba(17,177,255,.10),
          0 0 0 1px rgba(77,224,255,.10),
          0 0 24px rgba(0,151,255,.32) !important;
      }
      .hudRailActual>div{
        width:34px !important;
        height:34px !important;
        flex-basis:34px !important;
        font-size:16px !important;
      }

      .wrap{
        width:calc(100vw - 60px) !important;
        height:100vh !important;
        max-width:none !important;
        min-width:0 !important;
        margin:0 0 0 58px !important;
        padding:8px 10px 8px 4px !important;
        display:grid !important;
        grid-template-rows:
          minmax(82px,9.5vh)
          minmax(70px,8vh)
          minmax(330px,43vh)
          minmax(210px,1fr)
          30px !important;
        gap:7px !important;
        overflow:hidden !important;
      }

      .topbar{
        height:100% !important;
        min-height:0 !important;
        margin:0 !important;
        padding:9px 15px 10px !important;
        border:1px solid #1ebcff !important;
        border-radius:12px !important;
        background:
          linear-gradient(180deg,rgba(2,16,32,.99),rgba(2,25,47,.96)),
          radial-gradient(760px 180px at 57% 0%,rgba(0,143,255,.24),transparent 72%) !important;
        box-shadow:
          inset 0 1px 0 rgba(137,239,255,.10),
          inset 0 -1px 0 rgba(70,210,255,.20),
          0 0 0 1px rgba(0,111,204,.08),
          0 0 28px rgba(0,151,255,.26),
          0 15px 32px rgba(0,0,0,.30) !important;
      }
      .headerHeroArt{
        inset:0 230px 0 340px !important;
      }
      .heroGlobe{
        width:270px !important;
        height:270px !important;
        top:-138px !important;
        border-color:rgba(87,229,255,.56) !important;
        box-shadow:
          inset 0 0 52px rgba(52,199,255,.16),
          0 0 52px rgba(0,158,255,.35),
          0 0 90px rgba(0,107,255,.18) !important;
      }
      .heroChart{
        height:78px !important;
        stroke:#38d8ff !important;
        stroke-width:2.2 !important;
        filter:drop-shadow(0 0 7px rgba(56,216,255,.96)) !important;
        opacity:.90 !important;
      }
      .heroGrid{opacity:.62 !important}
      .headerTagline{display:none !important}
      .navActions{margin-right:0 !important}
      .brandMark{
        width:55px !important;
        height:55px !important;
        border-color:#42dfff !important;
        box-shadow:
          inset 0 0 30px rgba(83,242,255,.22),
          0 0 0 1px rgba(70,226,255,.18),
          0 0 18px rgba(31,211,255,.52),
          0 0 42px rgba(0,111,255,.24) !important;
      }
      h1{font-size:28px !important}
      .sub{font-size:11px !important}
      .revBadge{font-size:10px !important;padding:4px 8px !important}

      #installHelp{display:none}

      .kpiStrip{
        height:100% !important;
        margin:0 !important;
        gap:7px !important;
        grid-template-columns:repeat(7,minmax(0,1fr)) !important;
      }
      .kpiCard{
        height:100% !important;
        min-height:0 !important;
        padding:9px 11px !important;
        border:1px solid #1ebfff !important;
        border-radius:10px !important;
        background:
          linear-gradient(145deg,rgba(5,40,73,.995),rgba(2,20,39,.985)),
          radial-gradient(220px 92px at 100% 0%,rgba(43,190,255,.28),transparent 70%) !important;
        box-shadow:
          inset 0 1px 0 rgba(163,243,255,.07),
          inset 0 0 30px rgba(0,141,233,.08),
          0 0 0 1px rgba(33,180,255,.10),
          0 0 16px rgba(0,156,255,.24) !important;
      }
      .kpiCard:after{
        width:100px !important;
        height:55px !important;
        bottom:-10px !important;
        right:-2px !important;
        opacity:1 !important;
        filter:drop-shadow(0 0 7px rgba(40,221,255,.96)) !important;
      }
      .kpiHead{font-size:9px !important}
      .kpiIcon{
        width:30px !important;
        height:30px !important;
        border-color:#2cc9f5 !important;
        box-shadow:0 0 13px rgba(30,208,255,.24) !important;
      }
      .kpiValue{
        font-size:18px !important;
        margin-top:4px !important;
      }

      .mainGrid{
        height:100% !important;
        min-height:0 !important;
        margin:0 !important;
        grid-template-columns:minmax(0,1.08fr) minmax(0,1.02fr) 300px !important;
        gap:7px !important;
        align-items:stretch !important;
      }
      .mainGrid>.card,
      .sideRail,
      .sideCard{
        min-height:0 !important;
      }
      .sideRail{
        display:grid !important;
        grid-template-columns:1fr !important;
        grid-template-rows:1fr 1fr !important;
        gap:7px !important;
      }
      .card,.sideCard,.tableCard,.ordersDetails{
        border:1px solid #1ec4ff !important;
        border-radius:11px !important;
        background:
          linear-gradient(150deg,rgba(5,34,61,.995),rgba(2,16,32,.99)),
          radial-gradient(520px 210px at 100% 0%,rgba(0,147,255,.15),transparent 65%) !important;
        box-shadow:
          inset 0 1px 0 rgba(137,240,255,.07),
          inset 0 0 44px rgba(0,146,240,.06),
          0 0 0 1px rgba(46,198,255,.08),
          0 0 20px rgba(0,156,255,.23),
          0 14px 30px rgba(0,0,0,.32) !important;
      }
      .card{
        padding:12px !important;
        overflow:hidden !important;
      }
      .cardHead{
        margin-bottom:9px !important;
      }
      .card h2{font-size:19px !important}
      .card h3{
        margin:9px 0 6px !important;
        font-size:10px !important;
      }
      .cardHint{
        margin-left:40px !important;
        margin-top:-8px !important;
        margin-bottom:9px !important;
        font-size:10px !important;
      }
      .titleIcon{
        width:32px !important;
        height:32px !important;
        border-color:#38d9ff !important;
        background:linear-gradient(180deg,#08729b,#07354f) !important;
        box-shadow:
          inset 0 0 15px rgba(87,244,255,.15),
          0 0 15px rgba(28,211,255,.35) !important;
      }

      .heroControls{
        gap:7px !important;
      }
      .heroControls .btn{
        min-height:50px !important;
        padding:7px 10px !important;
        font-size:14px !important;
      }
      .heroControls .start{
        border-color:#35ffc3 !important;
        box-shadow:
          inset 0 1px 0 rgba(255,255,255,.13),
          0 0 20px rgba(25,246,178,.46),
          0 0 36px rgba(0,142,255,.10) !important;
      }
      .heroControls .stop{
        border-color:#ffc536 !important;
        box-shadow:
          inset 0 1px 0 rgba(255,255,255,.10),
          0 0 20px rgba(255,188,45,.40),
          0 0 34px rgba(0,112,255,.07) !important;
      }
      .heroControls .danger{
        min-height:47px !important;
        border-color:#ff5b7e !important;
        box-shadow:
          inset 0 1px 0 rgba(255,255,255,.10),
          0 0 22px rgba(255,55,104,.42),
          0 0 40px rgba(0,117,255,.08) !important;
      }
      .heroSub{font-size:9px !important}

      .segmented{gap:6px !important}
      .segmented .btn{
        min-height:38px !important;
        padding:7px 8px !important;
        font-size:12px !important;
      }
      .segmented.two{grid-template-columns:repeat(2,minmax(0,150px)) !important}
      .strategyRow{
        grid-template-columns:minmax(0,1fr) 165px !important;
        gap:6px !important;
      }
      input,select,.strategyRow .btn{
        min-height:36px !important;
        padding:7px 10px !important;
        font-size:12px !important;
      }
      details.utility{
        margin-top:8px !important;
      }
      .utility summary{
        padding:8px 10px !important;
        font-size:10px !important;
      }

      .banner{
        padding:9px 11px !important;
        margin-bottom:8px !important;
        font-size:12px !important;
      }
      .banner.good{
        border-color:#29e1ad !important;
        box-shadow:
          inset 0 0 21px rgba(58,255,200,.07),
          0 0 20px rgba(24,229,169,.34),
          0 0 35px rgba(0,144,255,.11) !important;
      }
      .statusGrid{
        gap:0 10px !important;
      }
      .statusItem{
        grid-template-columns:105px minmax(0,1fr) !important;
        min-height:28px !important;
        font-size:10px !important;
      }
      .statusItem.wide{
        grid-template-columns:105px minmax(0,1fr) !important;
      }
      .pill{font-size:8px !important;padding:2px 6px !important}
      .statusNotes{
        margin-top:7px !important;
        padding-top:6px !important;
      }

      .sideCard{
        padding:10px !important;
        overflow:hidden !important;
      }
      .sideTitle{
        font-size:14px !important;
        margin-bottom:6px !important;
      }
      .profitRow{
        padding:8px 0 !important;
      }
      .profitValue{font-size:15px !important}
      .profitFoot{font-size:8px !important}
      .exportBox select{margin:3px 0 6px !important}
      .exportBtn{
        min-height:37px !important;
        font-size:11px !important;
        border-color:#4ce9ff !important;
        box-shadow:
          inset 0 1px 0 rgba(255,255,255,.13),
          0 0 20px rgba(40,216,255,.42),
          0 0 35px rgba(0,115,255,.14) !important;
      }

      .tableCard{
        height:100% !important;
        min-height:0 !important;
        margin:0 !important;
        display:grid !important;
        grid-template-rows:auto minmax(0,1fr) !important;
        overflow:hidden !important;
        border-color:#26cfff !important;
        box-shadow:
          inset 0 1px 0 rgba(111,234,255,.07),
          inset 0 0 40px rgba(0,135,226,.06),
          0 0 0 1px rgba(48,208,255,.09),
          0 0 25px rgba(0,152,255,.26),
          0 18px 36px rgba(0,0,0,.32) !important;
      }
      .tableHead{
        padding:9px 12px 7px !important;
        background:
          linear-gradient(180deg,rgba(7,63,104,.95),rgba(3,31,55,.70)),
          radial-gradient(460px 100px at 40% 0%,rgba(0,154,255,.14),transparent 72%) !important;
      }
      .tableTitle .titleIcon{
        width:31px !important;
        height:31px !important;
      }
      .tableTitle h2{font-size:18px !important}
      .filterArea{gap:5px !important}
      .filterBtn{
        padding:6px 9px !important;
        font-size:9px !important;
      }
      .searchBox{
        width:165px !important;
        min-height:30px !important;
        padding:5px 8px !important;
        font-size:9px !important;
      }
      .filterBtn.active{
        border-color:#46efff !important;
        box-shadow:
          inset 0 0 11px rgba(63,234,255,.11),
          0 0 15px rgba(45,226,255,.48),
          0 0 28px rgba(0,113,255,.14) !important;
      }

      .tableCard>.tableWrap{
        min-height:0 !important;
        height:100% !important;
        overflow:auto !important;
        scrollbar-width:thin;
        scrollbar-color:#159edd #031321;
      }
      .symbolsTable{
        min-width:1000px !important;
        font-size:10px !important;
      }
      .symbolsTable th,
      .symbolsTable td{
        padding:5px 8px !important;
        line-height:1.08 !important;
      }
      .symbolsTable th{
        font-size:8px !important;
        background:linear-gradient(180deg,#073656,#041f35) !important;
      }
      .symbolsTable tbody tr:nth-child(even){
        background:rgba(5,36,62,.36) !important;
      }
      .symbolsTable tbody tr:hover{
        background:linear-gradient(90deg,rgba(10,101,154,.54),rgba(4,42,72,.24)) !important;
        box-shadow:
          inset 3px 0 0 rgba(65,229,255,.70),
          0 0 18px rgba(0,135,255,.12) !important;
      }
      .marketBadge{font-size:7px !important;padding:2px 5px !important}

      .ordersDetails{
        height:30px !important;
        min-height:30px !important;
        margin:0 !important;
        overflow:hidden !important;
        border-color:#1599dd !important;
      }
      .ordersDetails summary{
        height:29px !important;
        padding:7px 11px !important;
        font-size:9px !important;
      }
      .ordersDetails[open]{
        position:fixed !important;
        z-index:100 !important;
        left:70px !important;
        right:12px !important;
        bottom:10px !important;
        height:min(360px,45vh) !important;
        background:#031523 !important;
        box-shadow:
          0 0 0 1px rgba(49,205,255,.12),
          0 0 32px rgba(0,155,255,.30),
          0 20px 55px rgba(0,0,0,.55) !important;
      }
      .ordersDetails[open] .tableWrap{
        height:calc(100% - 72px) !important;
        overflow:auto !important;
      }
    }
    /* Intrinsic dashboard layout: no fixed-height cards or inaccessible overlay. */
    html,body{
      width:100% !important;max-width:100% !important;
      height:auto !important;min-height:100% !important;
      overflow-x:hidden !important;overflow-y:auto !important;
    }
    .wrap{
      display:flex !important;flex-direction:column !important;
      box-sizing:border-box !important;
      width:calc(100% - 64px) !important;max-width:none !important;
      min-width:0 !important;height:auto !important;min-height:100vh !important;
      margin:0 0 0 64px !important;padding:10px 14px 24px 4px !important;
      gap:10px !important;overflow:visible !important;
    }
    .wrap>*{min-width:0;max-width:100%;flex-shrink:0}
    .topbar{
      display:flex !important;flex-wrap:wrap !important;align-items:center !important;
      height:auto !important;min-height:86px !important;overflow:visible !important;
      margin:0 !important;gap:10px !important;
    }
    .brand,.brandCopy,.brandTitleRow,.navActions{min-width:0 !important;max-width:100% !important}
    .brandTitleRow,.navActions{flex-wrap:wrap !important}
    .navActions{margin-right:0 !important;position:relative !important;z-index:6 !important}
    .headerTagline{display:none !important}
    .headerHeroArt,.headerHeroArt *,body:before,.wrap:before{pointer-events:none !important}
    .headerHeroArt{overflow:hidden !important;max-width:100% !important}
    .kpiStrip{
      height:auto !important;min-height:0 !important;margin:0 !important;
      grid-template-columns:repeat(auto-fit,minmax(min(150px,100%),1fr)) !important;
      grid-auto-rows:auto !important;gap:8px !important;align-items:stretch !important;
    }
    .kpiCard{height:auto !important;min-height:84px !important;min-width:0 !important;overflow-wrap:anywhere}
    .kpiCard:after,.kpiCard:before{pointer-events:none !important}
    .saxoKpi{grid-column:span 2;display:block !important}
    #saxoDetails{overflow-wrap:anywhere}
    #saxoConnectLink{max-width:100%;white-space:normal}
    .mainGrid{
      display:grid !important;height:auto !important;min-height:0 !important;
      grid-template-columns:minmax(0,1.05fr) minmax(0,1fr) minmax(220px,.65fr) !important;
      align-items:start !important;gap:10px !important;margin:0 !important;
    }
    .mainGrid>.card,.sideCard,.sideRail,.ordersDetails{
      height:auto !important;min-height:0 !important;max-height:none !important;
      min-width:0 !important;overflow:visible !important;
    }
    .sideRail{grid-template-columns:minmax(0,1fr) !important;grid-template-rows:auto !important;align-content:start !important}
    .card{height:auto !important;max-height:none !important;overflow:visible !important}
    .cardTitle,.cardHead,.statusVal,.statusNotes,.profitDetails,.utilityBody{min-width:0;overflow-wrap:anywhere}
    .statusItem,.statusItem.wide{grid-template-columns:minmax(85px,40%) minmax(0,1fr) !important;min-height:28px !important;height:auto !important}
    .statusGrid{grid-template-columns:minmax(0,1fr) !important}
    .utilityBody,.profitDetails{max-height:none !important;height:auto !important;overflow:visible !important}
    .row,.filterArea,.tableHead{flex-wrap:wrap !important;min-width:0 !important}
    .strategyRow{grid-template-columns:minmax(0,1fr) minmax(0,165px) !important}
    .strategyRow select,.row input,.row button,.filterArea input{max-width:100% !important;min-width:0 !important}
    .btn,.filterBtn{white-space:normal !important;overflow-wrap:anywhere;max-width:100%}
    .heroControls{grid-template-columns:repeat(2,minmax(0,1fr)) !important}
    .heroControls .danger{grid-column:1/-1}
    .tableCard{
      display:block !important;height:auto !important;min-height:0 !important;
      overflow:visible !important;margin:0 !important;
    }
    .tableCard>.tableWrap,.ordersDetails .tableWrap,.card .tableWrap{
      height:auto !important;max-height:min(60vh,560px) !important;
      min-height:0 !important;max-width:100% !important;overflow:auto !important;
      scrollbar-width:auto !important;scrollbar-color:#159edd #031321;
      -webkit-overflow-scrolling:touch;
    }
    .symbolsTable{min-width:1290px !important;width:100% !important}
    .symbolsTable th,.symbolsTable td{padding:7px 8px !important;line-height:1.3 !important}
    .symbolsTable .symbolPnlCell,.symbolsTable .symbolPnlHeader{width:208px;min-width:208px;white-space:normal}
    .symbolPnl{display:grid;gap:5px;width:198px;max-width:100%;font-variant-numeric:tabular-nums}
    .symbolPnlLine{display:grid;grid-template-columns:76px minmax(0,1fr);align-items:baseline;gap:8px;white-space:normal}
    .symbolPnlLabel{font-size:10px;color:#9ab8cc;font-weight:500}
    .symbolPnlValue{display:grid;gap:2px;min-width:0;text-align:left}
    .symbolPnlLine strong{font-size:12px;line-height:1.25;overflow-wrap:anywhere}
    .symbolPnlDetail{font-size:9px;color:#9ab8cc;font-weight:500}
    .symbolFilterEmpty{padding:14px 12px;color:#aac7da;font-size:12px}
    .symbolPnlUnknown{color:#97b1c5;font-weight:500 !important}
    .symbolPnlZero{color:#c7dce9}
    .symbolPnlNote{font-size:11px;line-height:1.45;color:#9ab8cc;margin:7px 12px 10px;max-width:1100px}
    .symbolPnlStatus{font-size:10px;color:#9ab8cc;margin:0 12px 10px}
    .simpleResultsSummary{cursor:pointer;color:#e4f3fa;padding:16px 18px;font-size:16px;font-weight:700;line-height:1.5;overflow-wrap:anywhere}
    .simpleResultsSummary:focus-visible{outline:2px solid #91e7d4;outline-offset:-2px;border-radius:8px}
    .simpleResultsStatus{display:block;color:#f2cc80;font-weight:500;font-size:11px;margin:3px 0 0 16px}
    .simpleResultsStatus[data-state="OK"]{color:#91e7d4}
    .simpleResultsPanel[open]>.simpleResultsSummary{border-bottom:1px solid #24465a}
    .ordersDetails,.ordersDetails[open]{
      position:static !important;inset:auto !important;height:auto !important;
      min-height:0 !important;max-height:none !important;margin:0 !important;overflow:visible !important;
    }
    .ordersDetails summary{height:auto !important;min-height:36px !important;cursor:pointer}
    .hudRailActual{
      display:flex !important;pointer-events:auto !important;box-sizing:border-box !important;
      left:8px !important;top:10px !important;bottom:10px !important;
      width:48px !important;padding:7px 5px !important;gap:7px !important;
      overflow-y:auto !important;overflow-x:hidden !important;overscroll-behavior:contain;
      scrollbar-width:thin;
    }
    .hudRailActual>div{flex:0 0 34px !important;min-height:34px !important;width:34px !important;cursor:pointer;pointer-events:auto !important}
    .hudRailActual>div:focus-visible,.btn:focus-visible,.filterBtn:focus-visible,summary:focus-visible,select:focus-visible{outline:2px solid #8cf5ff !important;outline-offset:2px}
    #hudQuickPanel{top:12px !important;bottom:auto !important;left:64px !important;max-height:calc(100vh - 24px) !important;max-height:calc(100dvh - 24px) !important;overflow:auto !important}
    @media(max-width:1240px){
      .mainGrid{grid-template-columns:repeat(2,minmax(0,1fr)) !important}
      .sideRail{grid-column:1/-1 !important;grid-template-columns:repeat(2,minmax(0,1fr)) !important}
    }
    @media(max-width:850px){
      .wrap{width:100% !important;margin:0 !important;padding:8px 10px 18px !important}
      .hudRailActual{position:sticky !important;top:0 !important;left:auto !important;bottom:auto !important;width:auto !important;height:auto !important;max-height:none !important;flex-direction:row !important;justify-content:flex-start !important;margin:0 8px !important;overflow-x:auto !important;overflow-y:hidden !important}
      #hudQuickPanel{left:10px !important;top:64px !important;width:min(460px,calc(100% - 20px)) !important;max-height:calc(100dvh - 76px) !important}
      .mainGrid{grid-template-columns:minmax(0,1fr) !important}
      .sideRail{grid-column:auto !important;grid-template-columns:repeat(2,minmax(0,1fr)) !important}
    }
    @media(max-width:480px){
      .kpiStrip{grid-template-columns:repeat(2,minmax(0,1fr)) !important}
      .saxoKpi{grid-column:1/-1 !important}
      .heroControls,.strategyRow,.sideRail{grid-template-columns:minmax(0,1fr) !important}
      .heroControls .danger{grid-column:auto}
      .statusItem,.statusItem.wide{grid-template-columns:minmax(80px,38%) minmax(0,1fr) !important}
    }
</style>
<link rel="stylesheet" href="/static/world-intelligence.css?v={{ build_id }}">
</head>
<body>
<!-- FORSLAG4-ACTUAL-HUD -->
<aside class="hudRailActual" aria-label="Hurtigmeny">
  <div class="hudHome" role="button" tabindex="0" title="Hjem" aria-label="Hjem" onclick="hudNavigate('home')" onkeydown="hudKey(event,'home')">⌂</div>
  <div role="button" tabindex="0" title="Resultater" aria-label="Resultater" onclick="hudNavigate('results')" onkeydown="hudKey(event,'results')">↗</div>
  <div role="button" tabindex="0" title="Posisjoner og ordre" aria-label="Posisjoner og ordre" onclick="hudNavigate('positions')" onkeydown="hudKey(event,'positions')">▥</div>
  <div role="button" tabindex="0" title="Innstillinger" aria-label="Innstillinger" onclick="hudNavigate('settings')" onkeydown="hudKey(event,'settings')">⚙</div>
  <div role="button" tabindex="0" title="Markedsdata" aria-label="Markedsdata" onclick="hudNavigate('market')" onkeydown="hudKey(event,'market')">◉</div>
  <div role="button" tabindex="0" title="AI-læring" aria-label="AI-læring" onclick="hudNavigate('learning')" onkeydown="hudKey(event,'learning')">▤</div>
  <div role="button" tabindex="0" title="Rapporter" aria-label="Rapporter" onclick="hudNavigate('reports')" onkeydown="hudKey(event,'reports')">↗</div>
</aside>
<section id="hudQuickPanel" class="hudQuickPanel" role="dialog" aria-modal="false" aria-label="Detaljer" hidden>
  <div class="hudQuickTop"><strong id="hudQuickTitle"></strong><button type="button" onclick="hudClose()" title="Lukk" aria-label="Lukk">×</button></div>
  <div id="hudQuickBody"></div>
</section>
<div class="wrap">
  <header class="topbar">
    <div class="brand">
      <div class="brandMark">AI</div>
      <div class="brandCopy">
        <div class="brandTitleRow"><h1>Trading Bot</h1><span class="revBadge">REV {{ bot_version }}</span><span id="headerRunChip" class="runChip off">LASTER STATUS …</span></div>
        <div class="sub desktopOnly">BUILD {{ build_id }} &nbsp;•&nbsp; AUTO 24/7 &nbsp;•&nbsp; PC + mobil</div>
        <div class="sub metaLine"><span class="metaDot" id="auditSummary">Kontrollerer historikk…</span></div>
      </div>
    </div>
    <div class="headerHeroArt" aria-hidden="true">
      <div class="heroGrid"></div>
      <div class="heroGlobe"></div>
      <svg class="heroChart" viewBox="0 0 560 100" preserveAspectRatio="none">
        <polyline points="0,82 48,70 85,76 124,45 168,58 216,29 255,54 306,34 354,62 401,39 448,51 503,24 560,38"/>
      </svg>
    </div>
    <div class="headerTagline" aria-hidden="true">ALGORITMER<br>MARKEDER<br>24/7<br>UTEN GRENSER</div>
    <div class="navActions">
      <div class="systemBox"><span id="liveDot" class="dot"></span><div><div class="sysLabel">SYSTEM</div><div id="liveText" class="sysValue">KOBLER TIL</div></div></div>
      <button id="installBtn" class="btn ghost" onclick="installApp()">⇩ Installer app</button>
      <button class="btn ghost" type="button" onclick="openMarketTerminal()">▥ Graf og marked</button>
      <a class="btn ghost" href="/logout">↪ Logg ut</a>
    </div>
  </header>

  <div id="installHelp" class="installHelp"></div>

  <section class="kpiStrip" aria-label="Nøkkeltall">
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">↗</span>Kontoendring i dag</div><div id="kpi_today" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">3D</span>3 dager</div><div id="kpi_3d" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">7D</span>7 dager</div><div id="kpi_7d" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">✓</span>Ordresikkerhet</div><div id="kpi_guard" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">☁</span>Cloud 24/7</div><div id="kpi_cloud" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">⇅</span>Render trafikk</div><div id="kpi_usage" class="kpiValue">-</div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">A</span>Alpaca</div><div id="kpi_alpaca" class="kpiValue">-</div></div>
    <div class="kpiCard saxoKpi"><div class="kpiHead"><span class="kpiIcon">NO</span>Norge SIM</div><div id="kpi_saxo" class="kpiValue">-</div><div id="saxoDetails" style="font-size:12px;white-space:pre-line"></div><a class="btn ghost" id="saxoConnectLink" href="/saxo/oauth" style="display:inline-block;margin-top:10px;text-align:center">Koble til Saxo SIM</a></div>
    <div class="kpiCard saxoKpi"><div class="kpiHead"><span class="kpiIcon">FX</span>Valuta SIM (skygge)</div><div id="kpi_fx" class="kpiValue">-</div><div id="fxDetails" style="font-size:12px;white-space:pre-line;overflow-wrap:anywhere"></div></div>
    <div class="kpiCard"><div class="kpiHead"><span class="kpiIcon">◷</span>Sist oppdatert</div><div id="kpi_updated" class="kpiValue">-</div></div>
  </section>

  <main class="mainGrid">
    <section class="card controlCard">
      <div class="cardHead"><div class="cardTitle"><button type="button" class="titleIcon" aria-label="Avanserte kontroller" aria-expanded="false" id="controlToggle" onclick="toggleControlDetails()">▶</button><h2>Kontroll</h2></div><span class="revBadge">⚡ AUTO</span></div>
      <div class="cardHint">Start, stopp og konfigurer tradingmotoren</div><p id="controlFeedback" role="status" aria-live="polite"></p>
      <div class="heroControls">
        <button class="btn start" onclick="startTrading()">▶ START TRADING<span class="heroSub">Armed + resume</span></button>
        <button class="btn stop" onclick="stopTrading()">■ STOPP TRADING<span class="heroSub">Disarm + pause</span></button>
        <button class="btn danger" onclick="emergencyStop()">⚠ NØDSTOPP<span class="heroSub">Blokkerer nye handler umiddelbart</span></button>
      </div>

      <div class="controlSection">
        <h3>Marked</h3>
        <div class="segmented"><button id="m_auto" class="btn" onclick="setMarket('auto')">◎ AUTO 24/7</button><button id="m_stocks" class="btn" onclick="setMarket('stocks')">▥ AKSJER</button><button id="m_crypto" class="btn" onclick="setMarket('crypto')">₿ KRYPTO</button></div>
        <h3>Aktivitetsprofil</h3>
        <div class="segmented two profileRow"><button class="btn good" onclick="setProfile('active')">AKTIV</button><button class="btn" onclick="setProfile('balanced')">BALANSERT</button></div>
        <h3>Strategi</h3>
        <div class="strategyRow"><select id="strategySel" onchange="strategyChoiceDirty=true"><option value="scalp">scalp</option><option value="hype">hype</option><option value="trend">trend</option><option value="cross">cross</option></select><button class="btn" onclick="setStrategy()">◎ Bruk strategi</button></div>
      </div>

      <details class="utility" id="controlDetails" ontoggle="document.getElementById('controlToggle').setAttribute('aria-expanded',String(this.open))">
        <summary>Avansert og ordrekontroll</summary>
        <div class="utilityBody">
          <div class="row"><button class="btn ghost" onclick="toggleBool('extended_hours')">Extended av/på</button><button class="btn ghost" onclick="toggleBool('test_mode')">TestMode av/på</button><button class="btn ghost" onclick="toggleBool('paper_edge_research')">PAPER-læring av/på</button><button class="btn ghost" onclick="postControl('/api/control',{kill:false})">Nullstill nødstop</button></div>
          <div id="paperTests"><h3>Ordrekontroll – PAPER, ingen ordre sendes</h3><div class="row"><input id="buySym" value="AAPL" style="width:110px"><input id="buyQty" type="number" value="1" step="0.001" style="width:90px"><button class="btn good" onclick="testBuy()">KONTROLLER KJØP</button><input id="sellSym" value="AAPL" style="width:110px"><button class="btn danger" onclick="testSellAll()">KONTROLLER POSISJON</button></div></div>
        </div>
      </details>
    </section>

    <section class="card statusCard">
      <div class="cardHead"><div class="cardTitle"><span class="titleIcon">⌁</span><h2>Status</h2></div><span class="sub">Live systemstatus</span></div>
      <div id="authBanner" class="banner warn">Kobler til motoren…</div>
      <div id="aepProtection" style="display:none;margin:8px 0;padding:9px;border:1px solid #b43d4a;border-radius:9px">
        <b>AEP PAPER: kontroller og beskytt beholdningen</b>
        <p style="font-size:12px">Stopordre kan fylles under stoppkursen ved raskt kursfall. Ingen ordre sendes uten bekreftelse.</p>
        <button class="btn ghost" onclick="previewAepStop()">Forhåndsvis AEP stopordre</button>
        <div id="aepReview" style="display:none;margin-top:8px">
          <p id="aepInfo" style="font-size:12px"></p>
          <label>Stoppkurs i USD <input id="aepStop" type="number" step="0.01" min="0.01" style="max-width:110px"></label>
          <button id="aepConfirm" class="btn ghost" onclick="confirmAepStop()">Godkjenn PAPER stopordre</button>
        </div>
        <div id="aepFeedback" role="status" aria-live="polite" style="font-size:12px"></div>
      </div>
      <div class="statusGrid">
        <div class="statusItem"><div class="statusLabel">Motor</div><div id="st_engine" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Versjon</div><div id="st_version" class="statusVal mono small">-</div></div>
        <div class="statusItem"><div class="statusLabel">Alpaca</div><div id="st_auth" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Trading</div><div id="st_running" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Cloud 24/7</div><div id="st_cloud" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Ordresikkerhet</div><div id="st_guard" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Marked</div><div id="st_market" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Aksje-session</div><div id="st_session" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Crypto 24/7</div><div id="st_crypto" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Paper</div><div id="st_paper" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Strategi</div><div id="st_strategy" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Intelligence</div><div id="st_intel" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Edge-motor</div><div id="st_edge" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Adaptiv V4.5</div><div id="st_adaptive" class="statusVal small">-</div></div>
        <div class="statusItem"><div class="statusLabel">Markedsregime</div><div id="st_regime" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Global risiko</div><div id="st_risk" class="statusVal">-</div></div>
        <div class="statusItem wide"><div class="statusLabel">Siste nyhet</div><div id="st_news" class="statusVal small">-</div></div>
        <div class="statusItem"><div class="statusLabel">PnL i dag</div><div id="st_pnl" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Sist oppdatert</div><div id="st_last" class="statusVal mono small">-</div></div>
        <div class="statusItem"><div class="statusLabel">Utførte ordre 24t (Alpaca)</div><div id="st_filled_24h" class="statusVal">-</div></div>
        <div class="statusItem"><div class="statusLabel">Siste utførte ordre (UTC)</div><div id="st_last_fill" class="statusVal small">-</div></div>
        <div class="statusItem wide"><div class="statusLabel">Siste ordre</div><div id="lastOrderId" class="statusVal mono small lastId">-</div></div>
      </div>
      <div id="ddBanner" style="display:none;margin:8px 0;padding:10px;border:2px solid #d33;border-radius:8px;background:#3a1212;color:#fff;font-weight:600"></div>
      <div id="st_notes" class="muted statusNotes"></div>
    </section>

    <aside class="sideRail">
      <section class="sideCard">
        <div class="sideTitle"><span class="accent">▥</span> Resultat</div>
        <div id="profit_row_1" class="profitRow" onclick="toggleProfitTrades(1)"><div class="profitLabel">I dag</div><div id="profit_today" class="profitValue neutral">-</div><div class="profitChev">▼</div></div>
        <div id="profit_details_1" class="profitDetails"></div>
        <div id="profit_row_3" class="profitRow" onclick="toggleProfitTrades(3)"><div class="profitLabel">3 dager</div><div id="profit_3d" class="profitValue neutral">-</div><div class="profitChev">▼</div></div>
        <div id="profit_details_3" class="profitDetails"></div>
        <div id="profit_row_7" class="profitRow" onclick="toggleProfitTrades(7)"><div class="profitLabel">7 dager</div><div id="profit_7d" class="profitValue neutral">-</div><div class="profitChev">▼</div></div>
        <div id="profit_details_7" class="profitDetails"></div>
        <div class="profitFoot">Trykk på periodene for faktiske vinnende avsluttede trades. Hovedtallet er Alpaca portfolio equity og inkluderer åpne posisjoner.</div>
      </section>

      <section class="sideCard exportBox">
        <div class="sideTitle"><span style="color:var(--purple)">✦</span> AI-Analyse</div>
        <select id="exportDays" aria-label="Velg analyseperiode"><option value="1">Siste 1 dag</option><option value="3">Siste 3 dager</option><option value="7" selected>Siste 7 dager</option><option value="14">Siste 14 dager</option><option value="30">Siste 30 dager</option></select>
        <button id="analysisDownload" class="exportBtn" onclick="downloadAnalysis()">⇩ LAST NED ÉN AI-FIL</button>
        <button id="analysisFolder" class="miniBtn" type="button" onclick="chooseReportFolder()">Velg OneDrive-mappe</button>
        <div id="analysisStatus" class="profitFoot" role="status" aria-live="polite">Rapporten bygges stykkevis. Du kan fortsette å bruke oversikten mens den klargjøres.</div>
        <div id="analysisStorage" class="profitFoot">Kontrollerer rapportlagring…</div>
        <div class="profitFoot"><a href="/onedrive/server-setup" target="_blank" rel="noopener noreferrer">OneDrive-backup uten ny Microsoft-innlogging (Windows) / serverkobling</a></div>
        <div class="profitFoot">Komplett sanitert audit for analyse: trades, exits, score/EV, P/L, ordre, fills, datahelse og rådata. Ingen API-nøkler.</div>
      </section>
    </aside>
  </main>

  <section class="card worldCard" aria-label="Verdenssituasjon">
    <details id="worldPanel" open>
      <summary>Verdenssituasjon · Global Market Intelligence V5.1</summary>
      <div id="worldStatus" class="worldNotice" role="status">Venter på analyse…</div>
      <div id="worldCoverage" class="worldCoverage"></div>
      <p id="worldExplanation"></p>
      <h3>Sektorer · nyhetsvurdering og faktisk kursendring</h3>
      <div id="worldSectors" class="worldSectorGrid"></div>
      <h3>Relevante hendelser og kildegrunnlag</h3>
      <div id="worldEvents" class="worldEventGrid"></div>
      <details class="worldDetail"><summary id="worldSourceSummary">Kildestatus</summary>
        <p>«Nye» er saker lagt til etter duplikatkontroll. Null nye saker betyr ikke at kilden er nede. En tilkoblet strøm alene bekrefter heller ikke ferskt innhold.</p>
        <div id="worldSources"></div>
      </details>
      <details class="worldDetail"><summary>Råvarer og markedsfond</summary>
        <p>Kursene gjelder fond som følger markedet. Direkte dieselpris (ULSD) og raffinerimargin er ikke tilgjengelige.</p>
        <div id="worldProxies" class="worldProxyGrid"></div>
      </details>
      <details class="worldDetail"><summary>Krypto · egen analyse</summary><div id="worldCrypto" class="worldProxyGrid"></div></details>
      <details class="worldDetail"><summary>Utvidet USD-kryptounivers · forskning</summary><div id="worldCryptoDiscovery" class="worldProxyGrid"></div></details>
      <details class="worldDetail"><summary>Kommende økonomiske hendelser</summary>
        <p>BLS, FOMC og EIA. Resultatkalender for selskaper er ikke tilgjengelig.</p><ul id="worldCalendar" class="worldCalendar"></ul>
      </details>
      <details class="worldDetail"><summary>Offisielle meldinger med publiseringsdato</summary>
        <p>Disse meldingene har dato uten verifisert klokkeslett. De vises som bakgrunn og brukes ikke til å øke kjøpsscoren.</p><div id="worldDatedContext" class="worldEventGrid"></div>
      </details>
      <p class="worldFooter">Dette er hypoteser basert på tilgjengelige kilder. Nyhetsscore er ikke sannsynlighet for gevinst. PAPER/SIM · eksisterende risikogrenser og stoploss gjelder.</p>
    </details>
  </section>

  <section class="card" style="grid-column:1/-1">
      <details ontoggle="if(this.open)showResearch()">
        <summary style="cursor:pointer;font-weight:700">Strategitester – kun PAPER</summary>
        <p class="muted">Sammenligner innganger, limitordre og avslutninger med gebyr, spread og prisglidning. Bruker eksisterende data og bytter aldri strategi automatisk.</p>
        <button id="researchRun" class="btn ghost" onclick="runResearch()">Test strategier på lagret historikk</button>
        <p id="researchActual" class="muted"></p>
        <p id="researchState" class="muted" role="status">Ingen test kjørt.</p>
        <div class="tableWrap"><table><thead><tr><th>Symbol</th><th>Modell</th><th>Handler i testdelen</th><th>Netto per handel</th><th>Gevinstfaktor</th><th>Verdifall per modell</th></tr></thead><tbody id="researchRows"></tbody></table></div>
        <p class="muted">Historisk simulering med fast posisjonsverdi, ikke kontoprognose. SMA-referansen gjenskaper ikke hele botmotoren. Maker-gebyr forutsettes ikke for limitordre. Små utvalg gir ikke grunnlag for å velge vinner.</p>
      </details>
    </section>

    <section class="card tableCard sectionSpace" id="dailySummary" aria-label="Dagssammendrag">
      <div class="simpleResultsHeading"><div><h2>📝 Dagssammendrag</h2><p>Kort status på enkelt norsk · PAPER, ikke ekte penger</p></div></div>
      <div id="dailySummaryBody" aria-live="polite"><p>Henter sammendrag …</p></div>
    </section>

    <section class="card tableCard sectionSpace" aria-label="Enkel resultatoversikt">
    <details class="simpleResultsPanel" id="simpleResultsPanel">
      <summary class="simpleResultsSummary"><span>💰 Slik går det med aksjene og krypto</span><span id="simpleResultsStatus" class="simpleResultsStatus" role="status" data-state="UNAVAILABLE">Avventer avstemming</span></summary>
    <div class="simpleResults">
      <div class="simpleResultsHeading"><div><h2>Resultatoversikt</h2><p>Faktiske kjøp og salg på Alpaca PAPER-kontoen · siste 7 dager · USD</p></div><span class="simplePaperTag">PAPER – ikke ekte penger</span></div>
      <div class="simpleTotals" id="simpleTotals" aria-live="polite"><div class="simpleLoading">Henter verifiserte resultater…</div></div>
      <div class="simpleResultsTitle"><h3>Hvilke symboler tjener eller taper penger?</h3><span>Grønt = gevinst · rødt = tap</span></div>
      <div id="simpleBars" class="simpleBars" aria-live="polite"><p>Venter på handelsdata …</p></div>
      <p class="simpleResultsFoot" id="simpleResultsFoot">Dette er kontoens resultater, inkludert eventuelle manuelle handler. Åpne posisjoner vises separat. Ikke en lønnsomhetsprognose.</p>
    </div>
    <details class="simpleAdvanced" id="simpleAdvanced">
      <summary>Vis tekniske detaljer, alle kurser og ordredata</summary>
    <div class="tableHead">
      <div class="tableTitle"><span class="titleIcon">≋</span><div><h2>Symboler / Posisjoner</h2><div class="sub">Live marked, edge og handling</div></div></div>
      <div class="filterArea">
        <button class="filterBtn active" data-symbol-filter="results" aria-pressed="true" onclick="setSymbolFilter('results',this)">Resultater <span id="symbolResultCount"></span></button>
        <button class="filterBtn" data-symbol-filter="all" aria-pressed="false" onclick="setSymbolFilter('all',this)">Alle</button>
        <button class="filterBtn" data-symbol-filter="stocks" aria-pressed="false" onclick="setSymbolFilter('stocks',this)">Aksjer</button>
        <button class="filterBtn" data-symbol-filter="crypto" aria-pressed="false" onclick="setSymbolFilter('crypto',this)">Krypto</button>
        <button class="filterBtn" data-symbol-filter="active" aria-pressed="false" onclick="setSymbolFilter('active',this)">Åpne posisjoner</button>
        <input id="symbolSearch" class="searchBox" placeholder="Søk symbol…" oninput="filterSymbols()">
        <button class="filterBtn" onclick="refresh(true)">↻ Oppdater</button>
      </div>
    </div>
    <p id="symbolPnlNote" class="symbolPnlNote">Gevinst/tap for Alpaca-kontoen i USD, inkludert manuelle handler. «Realisert 7 d» er resultat fra utførte handler med FIFO (eldste kjøp først), før gebyrer. «Åpen» er meglerens løpende, urealiserte resultat. Resultater viser solgte og åpne posisjoner; velg Alle for hele markedet. Manglende grunnlag vises som ukjent eller ufullstendig.</p>
    <p id="symbolPnlStatus" class="symbolPnlStatus" role="status">Venter på handelshistorikk…</p>
    <div class="tableWrap"><table class="symbolsTable" aria-describedby="symbolPnlNote"><thead><tr><th>Marked</th><th>Symbol</th><th>Pris</th><th>Bid</th><th>Ask</th><th>Spread bps</th><th>Edge</th><th>Score</th><th>Signal</th><th>Pos</th><th>Avg</th><th>Handling</th><th class="symbolPnlHeader">Gevinst/tap · USD</th><th>Feil</th></tr></thead><tbody id="tblSymbols"></tbody></table></div>
    <p id="symbolFilterEmpty" class="symbolFilterEmpty" role="status" hidden></p>
    </details>
    </details>
  </section>

  <details class="ordersDetails">
    <summary>Ordrehistorikk – siste 30</summary>
    <div class="tableHead"><div class="sub">Broker-/ordreoversikt</div><button class="filterBtn" onclick="refresh(true)">↻ Oppdater ordre</button></div>
    <div class="tableWrap"><table><thead><tr><th>Tid</th><th>Symbol</th><th>Side</th><th>Qty/notional</th><th>Type</th><th>Status</th><th>ID</th></tr></thead><tbody id="tblOrders"></tbody></table></div>
  </details>
</div>
<script src="/static/world-intelligence.js?v={{ build_id }}"></script>
<script src="/static/symbol-pnl.js?v={{ build_id }}"></script>
<script src="/static/simple-results.js?v={{ build_id }}"></script>
<link rel="stylesheet" href="/static/simple-results.css?v={{ build_id }}">
<script>
let installPrompt=null, alertsEnabled=false,symbolFilter='results';
window.addEventListener('beforeinstallprompt',e=>{e.preventDefault();installPrompt=e;document.getElementById('installBtn').style.display='inline-block';});
window.addEventListener('appinstalled',()=>{installPrompt=null;const b=document.getElementById('installBtn');if(b)b.style.display='none';const h=document.getElementById('installHelp');if(h){h.style.display='block';h.textContent='Trading Bot er installert på denne enheten.';}});
if(window.matchMedia('(display-mode: standalone)').matches){const b=document.getElementById('installBtn');if(b)b.style.display='none';}
if('serviceWorker' in navigator){window.addEventListener('load',()=>navigator.serviceWorker.register('/service-worker.js').catch(()=>{}));}
async function installApp(){const h=document.getElementById('installHelp');if(installPrompt){installPrompt.prompt();const c=await installPrompt.userChoice;installPrompt=null;if(c.outcome==='accepted'){h.style.display='none';return;}}const ua=navigator.userAgent;const ios=/iphone|ipad|ipod/i.test(ua);const samsung=/SamsungBrowser/i.test(ua);const android=/Android/i.test(ua);h.style.setProperty('display','block','important');h.innerHTML=ios?'iPhone/iPad: Trykk <b>Del</b> → <b>Legg til på Hjem-skjerm</b>.':samsung?'Samsung Internet: Trykk <b>☰ Meny</b> → <b>Legg til side på</b> → <b>Startskjerm</b>. Hvis valget mangler, åpne siden i Chrome.':android?'Chrome på Samsung: Trykk <b>⋮</b> → <b>Legg til på startskjermen</b> → <b>Installer</b> (eller <b>Opprett snarvei</b>). Åpne siden direkte i Chrome, ikke inne i ChatGPT/Facebook.':'Bruk nettlesermenyen → <b>Installer app</b> eller <b>Legg til på startskjermen</b>.';}
function pill(v){let c='neutral';if(v===true||String(v)==='true')c='good';if(v===false||String(v)==='false')c='bad';return `<span class="pill ${c}">${v}</span>`}
function fmt(x){if(x===null||x===undefined||x==='')return '-';const n=Number(x);if(Number.isNaN(n))return String(x);const a=Math.abs(n);return a>=100?n.toFixed(2):a>=1?n.toFixed(4):n.toFixed(6)}
function money(x){if(x===null||x===undefined||x==='')return '-';const n=Number(x);if(Number.isNaN(n))return '-';return `${n>0?'+':n<0?'-':''}$${Math.abs(n).toFixed(2)}`}
function renderProfit(p){[['profit_today','today_usd','today_pct'],['profit_3d','days3_usd','days3_pct'],['profit_7d','days7_usd','days7_pct']].forEach(([id,k,pk])=>{const el=document.getElementById(id),v=p?.[k],pct=p?.[pk];if(v===null||v===undefined){el.textContent='-';el.className='profitValue neutral';return;}const n=Number(v);el.className='profitValue '+(n>0?'pos':n<0?'neg':'neutral');el.innerHTML=`${money(n)}${pct!==null&&pct!==undefined?`<span class="profitPct">${Number(pct)>=0?'+':''}${Number(pct).toFixed(2)}%</span>`:''}`})}
const profitTradeLoaded={1:false,3:false,7:false};
function holdText(sec){const n=Math.max(0,Number(sec||0));if(n<60)return Math.round(n)+'s';if(n<3600)return Math.round(n/60)+'m';return (n/3600).toFixed(1)+'t'}
function safeHtml(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function toggleProfitTrades(days){const row=document.getElementById('profit_row_'+days),box=document.getElementById('profit_details_'+days);const opening=!box.classList.contains('open');box.classList.toggle('open',opening);row.classList.toggle('open',opening);if(!opening||profitTradeLoaded[days])return;box.innerHTML='<div class="profitLoading">Henter faktiske vinnende trades…</div>';try{const r=await apiFetch('/api/profit_trades?days='+days+'&ts='+Date.now());const d=await r.json();if(!r.ok||d.ok===false)throw new Error(d.detail||d.error||'ukjent feil');const trades=d.trades||[];profitTradeLoaded[days]=true;let h=`<div class="profitTradeSummary">${Number(d.winner_count||0)} vinnende trade${Number(d.winner_count||0)===1?'':'s'} • realisert brutto ${money(d.gross_profit_usd||0)}${Number(d.shown||0)<Number(d.winner_count||0)?' • viser '+Number(d.shown||0):''}</div>`;if(!trades.length){h+='<div class="profitEmpty">Ingen avsluttede vinnende trades funnet i perioden.</div>'}else{h+=trades.map(t=>`<div class="profitTrade"><div class="profitTradeTop"><span class="profitTradeSym">${safeHtml(t.symbol)}</span><span class="profitTradePnl">${money(t.gross_pnl_usd)} (${Number(t.gross_return_pct||0)>=0?'+':''}${Number(t.gross_return_pct||0).toFixed(2)}%)</span></div><div class="profitTradeMeta">${fmt(t.entry_price)} → ${fmt(t.exit_price)} • ${safeHtml(t.qty)} stk • holdt ${holdText(t.hold_sec)}<br>${safeHtml(String(t.exit_time||'').replace('T',' ').replace('Z',' UTC'))}</div></div>`).join('')}h+='<div class="profitTradeMeta" style="padding:6px 3px 0">Brutto P/L fra faktiske Alpaca fills. Gebyrer er ikke fordelt på enkelt-trades.</div>';box.innerHTML=h}catch(e){box.innerHTML='<div class="profitEmpty neg">Kunne ikke hente trade-detaljer: '+safeHtml(e.message||e)+'</div>'}}
async function apiFetch(url,opt={}){const r=await fetch(url,{cache:'no-store',...opt});if(r.status===401){location.href='/login';throw new Error('login_required')}return r}
let pendingControl=null, controlSeq=0;
function controlMessage(s){document.getElementById('controlFeedback').textContent=s}
function toggleControlDetails(){const d=document.getElementById('controlDetails');d.open=!d.open}
function selectedControl(s){const saved=s.selected_control||{};const m=saved.market_mode||s.market_mode||'auto';for(const x of ['auto','stocks','crypto']){const el=document.getElementById('m_'+x);el.classList.toggle('active',x===m);el.setAttribute('aria-pressed',String(x===m))}document.getElementById('st_market').textContent=m===s.market_mode?m.toUpperCase():String(s.market_mode||'-').toUpperCase()+' → '+m.toUpperCase()+' (venter motor)';if(pendingControl&&s.control_revision===pendingControl){pendingControl=null;controlMessage('Lagret og bekreftet av motoren.')}}
async function postControl(url,payload){const seq=++controlSeq;try{const r=await apiFetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});const d=await r.json();if(!r.ok||d.ok===false)throw Error(d.error||'HTTP '+r.status);if(seq!==controlSeq)return false;if(url==='/api/control'){pendingControl=d.control_revision;selectedControl({...hudLatestStatus,selected_control:d});controlMessage('Lagret – venter motorbekreftelse.')}else{controlMessage(d.message||'Kontroll utført.')}await refresh(true);return true}catch(e){controlMessage('Feil: '+e.message);return false}}
let aepData=null,aepBusy=false;
async function previewAepStop(){
 const out=document.getElementById("aepFeedback");
 aepData=null;document.getElementById("aepReview").style.display="none";
 out.textContent="Kontrollerer AEP hos Alpaca PAPER";
 try{
  const r=await apiFetch("/api/aep-protection/preview",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
  const data=await r.json();if(!r.ok||!data.ok)throw new Error(data.error||"Kan ikke hente PAPER-data");
  aepData=data;
  document.getElementById("aepInfo").textContent="AEP: "+data.qty+" aksjer. Markedskurs: "+data.current_price+" USD. Forslag: "+data.suggested_stop_price+" USD.";
  document.getElementById("aepStop").value=data.suggested_stop_price;
  document.getElementById("aepReview").style.display="block";
  out.textContent="Ingen ordre sendt. Bekreft kursen før innsending.";
 }catch(e){out.textContent=String(e.message||e)}
}
async function confirmAepStop(){
 if(!aepData||aepBusy)return;
 const price=document.getElementById("aepStop").value;
 if(!confirm("Bekreft salg som GTC stopordre av "+aepData.qty+" AEP PAPER-aksjer ved "+price+" USD? Stopordre kan fylle lavere."))return;
 aepBusy=true;document.getElementById("aepConfirm").disabled=true;
 const out=document.getElementById("aepFeedback");
 try{
  const r=await apiFetch("/api/aep-protection/confirm",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({nonce:aepData.preview_nonce,stop_price:price,confirm:"BEKREFT AEP PAPER STOP"})});
  const data=await r.json();if(!r.ok||!data.ok)throw new Error(data.error||"Ordrestatus ukjent");
  out.textContent="Alpaca PAPER har mottatt AEP stopordre for "+data.qty+" aksjer ved "+data.stop_price+" USD. Ordre-ID: "+data.order_id;
  document.getElementById("aepReview").style.display="none";
  await refresh(true);
 }catch(e){out.textContent=String(e.message||e)+" Sjekk PAPER-kontoen før nytt forsøk."}
 finally{aepData=null;aepBusy=false;document.getElementById("aepConfirm").disabled=false;document.getElementById("aepReview").style.display="none"}
}
async function startTrading(){await postControl('/api/control',{armed:true,paused:false})}
async function stopTrading(){await postControl('/api/control',{armed:false,paused:true})}
async function emergencyStop(){if(confirm('Aktivere NØDSTOPP? Nye handler blokkeres umiddelbart.'))await postControl('/api/control',{armed:false,paused:true,kill:true})}
async function toggleBool(k){const r=await apiFetch('/api/control?ts='+Date.now());const c=await r.json();await postControl('/api/control',{[k]:!Boolean(c[k])})}
async function setMarket(m){await postControl('/api/control',{market_mode:m})}
let strategySaving=false, strategyChoiceDirty=false;
async function setStrategy(){
  const select=document.getElementById('strategySel'), chosen=select.value;
  if(strategySaving||!['scalp','hype','trend','cross'].includes(chosen))return;
  const cryptoChosen=chosen==='hype'?'scalp':chosen;
  strategySaving=true;
  try{
    const response=await apiFetch('/api/control',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({strategy_mode:chosen,crypto_strategy_mode:cryptoChosen})
    });
    if(!response.ok)throw new Error('HTTP '+response.status);
    const saved=await response.json();
    if(saved.strategy_mode!==chosen||saved.crypto_strategy_mode!==cryptoChosen)
      throw new Error('Valgt strategi ble ikke bekreftet av serveren');
    strategyChoiceDirty=false;
    await refresh(true);
  }catch(error){
    strategyChoiceDirty=true;
    alert('Kunne ikke lagre strategien: '+String(error.message||error));
  }finally{strategySaving=false}
}
async function setProfile(n){const p=n==='balanced'?{activity_profile:'balanced',intelligence_entry_score:67,intelligence_exit_score:42,fast_sma:8,slow_sma:24,hype_mom_n:5,min_mom_pct:.001,min_move_pct:.0003,min_slope_pct:.00025,cooldown_sec:90,take_profit_pct:.006,stop_loss_pct:.004,trailing_activate_pct:.003,trailing_stop_pct:.003,max_hold_sec:2700,refresh_bars_every_sec:15,crypto_cooldown_sec:60,crypto_take_profit_pct:.012,crypto_stop_loss_pct:.007,crypto_trailing_activate_pct:.007,crypto_trailing_stop_pct:.0045,crypto_max_hold_sec:3600,crypto_max_spread_bps:15,crypto_taker_fee_bps:25,crypto_min_net_edge_bps:30,crypto_entry_confirm_bars:2}:{activity_profile:'active',intelligence_entry_score:60,intelligence_exit_score:38,fast_sma:6,slow_sma:18,hype_mom_n:4,min_mom_pct:.0006,min_move_pct:.00015,min_slope_pct:.00015,cooldown_sec:45,take_profit_pct:.004,stop_loss_pct:.003,trailing_activate_pct:.002,trailing_stop_pct:.0025,max_hold_sec:1800,refresh_bars_every_sec:10,crypto_cooldown_sec:30,crypto_take_profit_pct:.01,crypto_stop_loss_pct:.006,crypto_trailing_activate_pct:.006,crypto_trailing_stop_pct:.004,crypto_max_hold_sec:2700,crypto_max_spread_bps:25,crypto_taker_fee_bps:25,crypto_min_net_edge_bps:20,crypto_entry_confirm_bars:2};await postControl('/api/control',p)}
async function testBuy(){await postControl('/api/test_buy',{dry_run:true,symbol:document.getElementById('buySym').value.trim().toUpperCase(),qty:Number(document.getElementById('buyQty').value||1)})}
async function testSellAll(){await postControl('/api/test_sell_all',{dry_run:true,symbol:document.getElementById('sellSym').value.trim().toUpperCase()})}
let hudLatestStatus=null,hudPanelTarget=null;
function hudUpdateStatus(status){
  hudLatestStatus=status;
  try{
    const panel=document.getElementById('hudQuickPanel');
    if(!hudPanelTarget||!panel||panel.hidden)return;
    // Use the existing status response; preserve text selection and scroll.
    const selection=window.getSelection?.();
    if(selection&&!selection.isCollapsed&&(panel.contains(selection.anchorNode)||panel.contains(selection.focusNode)))return;
    const top=panel.scrollTop;
    hudNavigate(hudPanelTarget);
    panel.scrollTop=top;
  }catch(error){
    // A display-only failure must not interrupt polling/resource policy.
    console.warn('HUD refresh failed:',error?.name||'Error');
  }
}
function hudKey(event,target){if(event.key==='Enter'||event.key===' '){event.preventDefault();hudNavigate(target)}}
function hudClose(){hudPanelTarget=null;document.getElementById('hudQuickPanel').hidden=true}
function hudNavigate(target){
  if(target==='home'){hudClose();window.scrollTo({top:0,behavior:'smooth'});return}
  if(target==='results'){hudClose();document.getElementById('profit_row_7')?.scrollIntoView({behavior:'smooth',block:'center'});return}
  if(target==='positions'){hudClose();document.querySelector('.tableCard')?.scrollIntoView({behavior:'smooth',block:'start'});return}
  if(target==='settings'){hudClose();const d=document.querySelector('.controlCard details.utility');if(d)d.open=true;document.querySelector('.controlCard')?.scrollIntoView({behavior:'smooth',block:'start'});return}
  if(target==='reports'){hudClose();document.querySelector('.exportBox')?.scrollIntoView({behavior:'smooth',block:'center'});document.getElementById('exportDays')?.focus();return}
  if(target==='market'||target==='learning'){
    hudPanelTarget=target;
    const panel=document.getElementById('hudQuickPanel');
    panel.hidden=false;
    document.getElementById('hudQuickTitle').textContent=target==='market'?'Markedsdata':'AI-læring';
    const st=hudLatestStatus||{};
    const rows=[];
    let footerNote='';
    const add=(label,value,level='')=>rows.push('<div class="hudDataRow"><span class="hudDataLabel">'+safeHtml(label)+'</span><span class="hudDataValue '+(level==='warn'?'warn':level==='ok'?'ok':'')+'">'+safeHtml(value??'-')+'</span></div>');
    if(target==='market'){
      const health=st.intelligence?.source_health||{};
      add('Aksjefeed',st.market_data?.stock_feed);
      add('Kryptofeed (handelsstrøm)',health.crypto_stream);
      const discovery=st.intelligence?.world?.crypto_discovery||{},full=discovery.full_catalog||{};
      const fullKnown=Number.isInteger(full.catalog_count);
      const researchState=String(full.state||discovery.state||'');
      const deferredNote=/DEFERRED/.test(researchState)?'Satt på vent (sparer datatrafikk)':'Ukjent';
      const ukjent=deferredNote;
      const gdeltText=v=>{const t=String(v??'');const m=/^DEGRADED:([^:]*):BACKOFF_(\d+)([MS])/.exec(t);
        if(m)return 'Svarer tregt, prøver igjen om '+m[2]+(m[3]==='M'?' min':' sek');
        return /^DEGRADED/.test(t)?'Svarer ikke akkurat nå, prøver igjen':t||'-';};
      const usdOnly=n=>n==null?ukjent:n+' (kun USD)';
      add('Krypto: tilgjengelige analysepar',fullKnown?full.catalog_count+' (siste katalog)':ukjent);
      add('Krypto: USD / øvrige valutakryss',fullKnown?full.usd_count+' / '+full.cross_count:(discovery.catalog_count??ukjent)+(discovery.catalog_count==null?'':' / '+ukjent));
      add('Krypto: undersøkt ved siste observasjon',fullKnown?full.quote_attempted_count:usdOnly(discovery.scanned_count));
      add('Krypto: komplett kursgrunnlag',fullKnown?full.complete_bars:usdOnly(discovery.complete_bars));
      const observed=Date.parse(fullKnown?full.asof:discovery.asof);
      add('Krypto: siste katalogobservasjon',Number.isFinite(observed)?new Intl.DateTimeFormat('nb-NO',{timeZone:'Europe/Oslo',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'}).format(new Date(observed)):ukjent);
      add('Krypto: forskningsstatus',(full.restored_from_archive===true?'RESTORED · ':'')+(/DEFERRED/.test(researchState)?'På vent for å spare datatrafikk ('+researchState+')':(researchState||'Venter')));
      const cryptoRunning=st.paper===true&&st.auth_ok===true&&st.crypto_24_7===true&&st.engine_state==='RUNNING'&&st.armed===true&&st.paused===false&&st.kill===false&&st.test_mode===false;
      add('Krypto: handelsmotor',cryptoRunning?'PAPER aktiv – signalstyrt':'Ikke bekreftet aktiv',cryptoRunning?'ok':'warn');
      add('Aksjestrøm',health.stock_stream);
      add('Nyheter',health.alpaca_news);
      add('GDELT',gdeltText(health.gdelt));
      add('SEC',health.sec);
      add('Saxo SIM',st.saxo_sim?.state);
      add('Saxo API-feil',st.saxo_sim?.failed_endpoint||'-');
      const symbols=Object.entries(st.symbols||{}).filter(([sym,x])=>x?.market==='CRYPTO');
      const evaluated=symbols.filter(([sym,x])=>typeof x.signal==='number'&&Number.isFinite(x.signal));
      add('Krypto: positive signaler',evaluated.length?evaluated.filter(([sym,x])=>x.signal>0).length+' av '+evaluated.length+' vurdert'+(evaluated.length<symbols.length?' · '+(symbols.length-evaluated.length)+' ukjent':''):'Ikke målt');
      const cryptoBlocks=Object.entries(st.entry_diagnostics?.crypto_blockers||{});
      add('Krypto: inngangsblokkeringer',cryptoBlocks.length?cryptoBlocks.map(([k,v])=>k+': '+v).join(', '):'Ingen rapportert');
      const stale=symbols.filter(([sym,x])=>x.debug?.quote_fresh===false||String(x.action||'').startsWith('QUOTE_STALE'));
      const unknown=symbols.filter(([sym,x])=>x.debug?.quote_fresh==null&&!String(x.action||'').startsWith('QUOTE_STALE'));
      const oldBars=symbols.filter(([sym,x])=>x.debug?.bar_fresh===false);
      add('Krypto: gamle kurser',stale.length+' av '+symbols.length+(unknown.length?' • ukjent '+unknown.length:''),stale.length||unknown.length?'warn':'ok');
      if(stale.length)add('Utdaterte symboler',stale.map(([sym,x])=>sym+' ('+(x.debug?.quote_age_sec==null?'kursalder ukjent':x.debug.quote_age_sec+' s')+')').join(', '),'warn');
      add('Krypto: gamle kursbarer',symbols.length?oldBars.length+' av '+symbols.length:'Ikke målt',!symbols.length||oldBars.length?'warn':'ok');
      add('Status',st.engine_state,st.engine_state==='RUNNING'?'ok':'warn');
      const degraded=Object.entries(health).filter(([key,value])=>/DEGRADED|ERR|CONFIG_REQUIRED/.test(String(value||'')));
      const configuration=degraded.filter(([key,value])=>/CONTACT_REQUIRED|CONFIG_REQUIRED/.test(String(value||'')));
      const retryable=degraded.filter(([key,value])=>!/CONTACT_REQUIRED|CONFIG_REQUIRED/.test(String(value||'')));
      const notes=[];
      if(configuration.length)notes.push('Kildeoppsett mangler for '+configuration.map(([key])=>key).join(', ')+'. Dette krever konfigurasjon og løses ikke ved å vente.');
      if(retryable.length)notes.push('Midlertidige kildefeil: '+retryable.map(([key])=>key).join(', ')+'. Nye forsøk styres per kilde. Se kildestatus i Verdenssituasjon for tidspunkt og datagrunnlag.');
      if(!degraded.length)notes.push('Ingen rapporterte kildefeil. Antall nye saker og innholdets alder vises i Verdenssituasjon.');
      if(stale.length)notes.push('Ferskhetskravet for krypto er ikke oppfylt for '+stale.length+' symboler. Tilkoblet strøm er ikke det samme som ferske kurser. Sikkerhetssperren for nye handler beholdes for berørte symboler.');
      if(notes.length)footerNote='<p class="hudPanelNote">'+safeHtml(notes.join(' '))+'</p>';
    }else{
      const diag=st.entry_diagnostics||{};
      const activity=st.trade_activity||{};
      const countLabel=n=>n==null?'Ukjent':(activity.history_may_be_capped?'Minst ':'')+n;
      add('Ordre siste 24 t (Alpaca)',countLabel(activity.orders_24h));
      add('Utførte ordre siste 24 t (Alpaca)',countLabel(activity.filled_orders_24h),activity.filled_orders_24h===0?'warn':'');
      add('Siste utførte ordre (UTC)',activity.last_fill_utc||'Ukjent');
      const shadow=st.adaptive_edge?.shadow?.models||{};
      add('Positive signaler',diag.positive_signals??0);
      add('PAPER-læring',diag.paper_edge_research===true?'PÅ (eksperimentell)':'AV');
      for(const [market,x] of Object.entries(diag.edge_admission||{})){
        add(market+' Edge: alle / strenge / læring',x.total_pass+' / '+x.strict_pass+' / '+x.research_pass+' av '+x.positive);
        if(market==='STOCK')add('Aksjer: Edge + øvrige rangeringskrav',x.other_gates_and_edge_pass+' av '+x.other_gates_pass);
      }
      const audit=st.order_audit||{};for(const [label,key] of [['Avviste ordre 24t','rejected_24h'],['Delvis fylte','partially_filled_open'],['Dupliserte klient-ID','duplicate_client_ids'],['Meglerposisjoner','broker_positions']])add(label,audit.verified?audit[key]:'Ukjent');add('Motorsyklus',st.cycle_duration_sec??'Ukjent');
      for(const [reason,n] of Object.entries(diag.blocker_counts||{}))add('Blokkert: '+reason,n);
      for(const [model,stats] of Object.entries(shadow)){
        const label=model.replaceAll('_',' ');
        add(label,'Målt: '+(stats.samples??0)+' • Treff: '+(stats.win_rate_pct??'-')+'% • Avkastning: '+(stats.avg_return_bps??'-')+' bp');
        if(stats.outcome_coverage_pct!=null)add(label+' datadekning',stats.outcome_coverage_pct+'%');
      }
      add('Læringsdatabase',st.learning_health?.last_error||'Ingen rapportert feil');
    }
    const body=document.getElementById('hudQuickBody');
    const markup='<div class="hudDataList">'+rows.join('')+'</div>'+footerNote;
    if(body.innerHTML!==markup)body.innerHTML=markup;
  }
}
document.addEventListener('keydown',event=>{if(event.key==='Escape')hudClose()});
function setSymbolFilter(f,btn){
  symbolFilter=f;
  document.querySelectorAll('[data-symbol-filter]').forEach(x=>{const active=x.dataset.symbolFilter===f;x.classList.toggle('active',active);x.setAttribute('aria-pressed',String(active))});
  filterSymbols();
}
function filterSymbols(){
  const q=(document.getElementById('symbolSearch')?.value||'').trim().toUpperCase();
  let visible=0;
  document.querySelectorAll('#tblSymbols tr').forEach(tr=>{
    const market=(tr.dataset.market||'').toLowerCase(),pos=Number(tr.dataset.pos||0);
    const matchFilter=symbolFilter==='all'||(symbolFilter==='results'&&tr.dataset.result==='true')||(symbolFilter==='stocks'&&market==='stock')||(symbolFilter==='crypto'&&market==='crypto')||(symbolFilter==='active'&&pos!==0);
    const matchQ=!q||(tr.dataset.symbol||'').includes(q);
    const show=matchFilter&&matchQ;tr.style.display=show?'':'none';if(show)visible++;
  });
  const empty=document.getElementById('symbolFilterEmpty');
  if(empty){empty.hidden=visible>0;empty.textContent=q?'Ingen symboler passer søket og valgt filter.':symbolFilter==='results'?'Ingen salgsresultater eller åpne posisjoner vises ennå. Se historikkstatusen over, eller velg Alle for markedssymbolene.':symbolFilter==='active'?'Ingen åpne posisjoner i denne visningen.':'Ingen symboler i valgt visning.'}
}
function renderSymbols(s,pnlMeta){
  if(window.TradingSimpleResults)window.TradingSimpleResults.update(s,pnlMeta,Date.now());
  const helper=window.TradingSymbolPnl;
  const pnlStatus=document.getElementById('symbolPnlStatus');
  if(pnlStatus)pnlStatus.textContent=helper?helper.status(pnlMeta):'Venter på resultatvisning';
  const b=document.getElementById('tblSymbols');b.innerHTML='';
  const keys=helper?helper.sortedSymbols(s):Object.keys(s||{}).sort();
  let resultCount=0;
  keys.forEach(sym=>{
    const x=s[sym]||{},sig=x.signal===1?'BUY':x.signal===-1?'SELL':(x.signal??'0');
    const tr=document.createElement('tr');
    tr.dataset.market=String(x.market||'');tr.dataset.pos=String(x.pos_qty??0);tr.dataset.symbol=String(sym).toUpperCase();
    const hasResult=helper?helper.hasResult(x):Number(x.pos_qty||0)!==0;
    tr.dataset.result=String(hasResult);if(hasResult)resultCount++;
    const edge=x.debug?.p_tp_before_sl_pct!=null?('TP '+x.debug.p_tp_before_sl_pct+'% / EV '+(x.debug.ev_bps>=0?'+':'')+x.debug.ev_bps+'bp'):(x.debug?.prob_up_pct!=null?('P '+x.debug.prob_up_pct+'% / EV '+(x.debug.ev_bps>=0?'+':'')+x.debug.ev_bps+'bp'):'-');
    const marketBadge='<span class="marketBadge '+String(x.market||'').toLowerCase()+'">'+safeHtml(x.market||'-')+'</span>';
    const action=String(x.action||'NONE');
    const actionClass=/BUY|ENTRY|SUBMIT|FILLED/.test(action)?'pos':/SELL|EXIT|STOP|LOSS|ERROR|RECONCILE/.test(action)?'neg':'';
    tr.innerHTML=`<td>${marketBadge}</td><td><button type="button" class="filterBtn symName" data-chart-symbol="${safeHtml(sym)}" title="Åpne kursgraf">${safeHtml(sym)}</button></td><td>${fmt(x.price)}</td><td>${fmt(x.bid)}</td><td>${fmt(x.ask)}</td><td>${x.debug?.spread_bps??'-'}</td><td class="edgeCell">${edge}</td><td><b>${x.debug?.intel_score??'-'}</b></td><td>${sig}</td><td>${x.pos_qty??0}</td><td>${fmt(x.avg_entry)}</td><td class="${actionClass}">${safeHtml(action)}</td><td class="symbolPnlCell">${helper?helper.render(x.pnl):'<span class="symbolPnlUnknown">Venter på resultatvisning</span>'}</td><td class="neg">${safeHtml(x.error||'')}</td>`;
    tr.querySelector('[data-chart-symbol]')?.addEventListener('click',()=>window.openMarketTerminal?.(sym));
    b.appendChild(tr);
  });
  const count=document.getElementById('symbolResultCount');if(count)count.textContent='('+resultCount+')';
  filterSymbols();
}
function renderOrders(o){const b=document.getElementById('tblOrders');b.innerHTML='';(o||[]).forEach(x=>{const tr=document.createElement('tr'),t=String(x.filled_at||x.submitted_at||x.created_at||'').replace('T',' ').replace('Z','');tr.innerHTML=`<td class="mono small">${t||'-'}</td><td><b>${x.symbol||''}</b></td><td>${x.side||''}</td><td>${x.qty||x.notional||''}</td><td>${x.type||''}</td><td>${x.status||''}</td><td class="mono small">${x.id||''}</td>`;b.appendChild(tr)})}
function setKpi(id,value,kind=''){const el=document.getElementById(id);if(!el)return;el.textContent=value??'-';el.className='kpiValue '+kind}
let dashboardRefreshMs=10000;
let statusEtag=null,previousStatus=null;
// Dashboard GET polling pauses in hidden tabs; control POSTs remain independent.
let dashboardPollTimer=null,dashboardLoopPromise=null,dashboardStatusRequest=null,dashboardStatusAbort=null;
let dashboardStatusGeneration=0,dashboardLoginRequired=false;
function dashboardAbortError(){const error=new Error('status_cancelled');error.name='AbortError';return error}
function stopDashboardPolling(){
 if(dashboardPollTimer!==null){clearTimeout(dashboardPollTimer);dashboardPollTimer=null;}
 dashboardLoopPromise=null;dashboardStatusGeneration++;
 if(dashboardStatusAbort)dashboardStatusAbort.abort();
 dashboardStatusAbort=null;dashboardStatusRequest=null;
}
function renderWorld(ii){
 if(window.TradingWorldPanel)window.TradingWorldPanel.render(ii);
 else document.getElementById('worldStatus').textContent='Kunne ikke laste analysevisningen. Oppdater siden.';
}
async function fetchDashboardStatus(force=false){
 if(dashboardStatusRequest){
  if(!force)return dashboardStatusRequest;
  // A successful control POST must not reuse a GET started before that POST.
  try{await dashboardStatusRequest}catch(error){if(error.message==='login_required')throw error}
 }
 if(document.hidden)throw dashboardAbortError();
 if(dashboardLoginRequired)throw new Error('login_required');
 if(dashboardStatusRequest)return dashboardStatusRequest;
 const controller=new AbortController(),generation=++dashboardStatusGeneration;
 dashboardStatusAbort=controller;
 const current=()=>!controller.signal.aborted&&generation===dashboardStatusGeneration;
 const pending=(async()=>{
  const r=await apiFetch('/api/status?compact=1',{signal:controller.signal,headers:statusEtag?{'If-None-Match':statusEtag}:{}});
  if(!current())throw dashboardAbortError();
  if(r.status===304&&previousStatus)return previousStatus;
  if(!r.ok)throw new Error('status_failed');
  const data=await r.json();if(!current())throw dashboardAbortError();
  statusEtag=r.headers.get('ETag');previousStatus=data;return data;
 })();
 dashboardStatusRequest=pending;
 try{return await pending}finally{if(dashboardStatusRequest===pending){dashboardStatusRequest=null;dashboardStatusAbort=null;}}
}
function updateKpis(s,running,cr,guardBad,guardPending){const p=s.profit_summary||{};const cls=v=>Number(v)>0?'pos':Number(v)<0?'neg':'';setKpi('kpi_today',money(p.today_usd??s.day_pnl_usd),cls(p.today_usd??s.day_pnl_usd));setKpi('kpi_3d',p.days3_usd==null?'-':money(p.days3_usd),cls(p.days3_usd));setKpi('kpi_7d',p.days7_usd==null?'-':money(p.days7_usd),cls(p.days7_usd));const _unmanaged=Object.values((s.risk_supervision||{}).unmanaged_positions||{});const _risky=_unmanaged.some(x=>x?.protection_status!=='STOP_ORDER_PRESENT')||(s.risk_supervision||{}).broker_data_fresh===false;setKpi('kpi_guard',_risky?'UKJENT':guardBad?'AVSTEM':_unmanaged.length?'MANUELL':guardPending?'EXIT':'OK',_risky||guardBad?'neg':_unmanaged.length?'':'pos');setKpi('kpi_cloud',cr.render?(cr.always_on_expected?'24/7 OK':'FREE'):'LOKAL',cr.always_on_expected?'pos':cr.render?'warn':'');const ru=s.render_usage||{};const rup=String(ru.policy||'UNMETERED').toUpperCase();const usage=ru.percent==null?'IKKE KOBLET':Number(ru.used_gb||0).toFixed(2)+'/'+Number(ru.cap_gb||5).toFixed(0)+' GB';setKpi('kpi_usage',usage,(rup==='HARD'||rup==='OVER')?'neg':rup==='NORMAL'?'pos':'');dashboardRefreshMs=(rup==='HARD'||rup==='OVER')?120000:rup==='STRONG'?90000:rup==='SAVE'?75000:rup==='WARN'?60000:10000;setKpi('kpi_alpaca',s.auth_ok===true?'Tilkoblet':s.auth_ok===false?'Feil':'Venter',s.auth_ok===true?'pos':s.auth_ok===false?'neg':'');const sx=s.saxo_sim||{};const sxState=String(sx.state||'DISABLED');const saxoButton=document.getElementById('saxoConnectLink');if(saxoButton){const connected=sx.account_connected===true&&sx.oauth_refresh_ready===true&&sx.token_persisted===true;saxoButton.style.display=connected?'none':'inline-block';saxoButton.textContent=sx.account_connected===true?'Saxo SIM er tilkoblet':'Koble til Saxo SIM';}setKpi('kpi_saxo',sxState==='DATA_ACCESS_DENIED'?'KONTO OK – DATA NEKTET':sxState==='ACCOUNT_ACCESS_DENIED'?'KONTO NEKTET':sxState==='RUNNING_SIM'?'SIM AKTIV':sxState==='DISABLED'?'AV':sxState==='WAITING_FOR_SIM_TOKEN'?'VENTER TOKEN':sxState,sxState==='RUNNING_SIM'?'pos':sxState==='ERROR'?'neg':'');document.getElementById('saxoDetails').textContent='State: '+sxState+' • konto: '+(sx.account_connected===true?'tilkoblet':'ikke bekreftet')+'\nSymboler: '+Number(sx.symbols_resolved||0)+'/'+Number(sx.symbols_requested||0)+' • posisjoner: '+Number(sx.positions||0)+'\nTrafikk: '+Number(sx.traffic_day_mb||0).toFixed(2)+' MB i dag / '+Number(sx.traffic_month_mb||0).toFixed(2)+' MB måned\nSiste poll: '+(sx.last_successful_poll||'ingen')+'\n'+(sx.error||sx.note||'');const fxs=s.saxo_fx_shadow;if(document.getElementById('kpi_fx')){const fp=(fxs&&fxs.pairs)||{};const fk=Object.keys(fp);setKpi('kpi_fx',fk.length?'SKYGGE (ingen ordre)':'VENTER',fk.length?'':'warn');document.getElementById('fxDetails').textContent=fk.length?fk.map(k=>{const r=fp[k]||{};const v=r.virtual_entry!=null?'tenkt LONG fra '+r.virtual_entry:'ingen tenkt posisjon';return k+': '+(r.signal||r.status||r.error||'-')+' • '+v+' • sum '+Number(r.virtual_total_pct||0).toFixed(2)+'%'}).join('\n')+'\nSiste kjøring: '+(fxs.day||'-'):'Første kjøring kommer etter neste Saxo-poll.';}const raw=String(s.last_update||'');let t='-';try{const d=new Date(raw);if(!Number.isNaN(d.getTime()))t=d.toLocaleTimeString('no-NO',{hour:'2-digit',minute:'2-digit',second:'2-digit'})}catch(e){}setKpi('kpi_updated',t);const chip=document.getElementById('headerRunChip');if(chip){chip.textContent=!running?'TRADING PAUSET':s.storage_budget?.new_entries_blocked?'KJØP SPERRET – DISK':s.render_usage?.new_entries_blocked?'TREND AKTIV – GAMMEL MOTOR PAUSET (TRAFIKK)':'PAPER AKTIV';chip.className='runChip '+(running&&!s.storage_budget?.new_entries_blocked?'on':'off')}}
async function refresh(force=false){if(document.hidden||dashboardLoginRequired)return;try{const s=await fetchDashboardStatus(force);if(document.hidden)return;hudUpdateStatus(s);const live=Boolean(s.auth_ok)&&String(s.engine_state||'').toUpperCase()==='RUNNING';document.getElementById('liveDot').className='dot '+(live?'ok':'bad');document.getElementById('liveText').textContent=live?'ONLINE':'IKKE KLAR';const running=Boolean(s.armed)&&!Boolean(s.paused)&&!Boolean(s.kill);document.getElementById('st_engine').textContent=s.engine_state||'-';document.getElementById('st_version').textContent=s.version||'-';document.getElementById('st_auth').innerHTML=pill(s.auth_ok);document.getElementById('st_running').innerHTML=pill(running);const cr=s.cloud_runtime||{};const cloudEl=document.getElementById('st_cloud');if(cr.render){cloudEl.innerHTML=cr.always_on_expected?'<span class="pill good">24/7 OK</span>':'<span class="pill bad">RENDER FREE</span>'}else{cloudEl.innerHTML='<span class="pill neutral">LOKAL</span>'}const eg=s.execution_guard||{};const riskSupervision=s.risk_supervision||{};const unmanaged=riskSupervision.unmanaged_positions||{};const unmanagedSymbols=Object.keys(unmanaged);const unverified=unmanagedSymbols.filter(x=>unmanaged[x]?.protection_status!=='STOP_ORDER_PRESENT');const guardBad=Number(eg.reconcile_required||0)>0||unverified.length>0||riskSupervision.broker_data_fresh===false;const guardPending=Number(eg.active_exits||0)>0;document.getElementById('st_guard').innerHTML=guardBad?'<span class="pill bad">'+(unverified.length?'UBESKYTTET/UKJENT '+unverified.length:riskSupervision.broker_data_fresh===false?'MEGLERDATA UKJENT':'AVSTEM '+Number(eg.reconcile_required||0))+'</span>':unmanagedSymbols.length?'<span class="pill neutral">MANUELL STOPP '+unmanagedSymbols.length+'</span>':guardPending?'<span class="pill neutral">EXIT '+Number(eg.active_exits||0)+'</span>':'<span class="pill good">OK</span>';updateKpis(s,running,cr,guardBad,guardPending);document.getElementById('st_market').textContent=(s.market_mode||'auto').toUpperCase();document.getElementById('st_session').textContent=s.stock_session||'-';document.getElementById('st_crypto').innerHTML=pill(s.crypto_24_7);document.getElementById('st_paper').innerHTML=pill(s.paper);const currentStrategy=(s.market_mode==='crypto'?(s.crypto_strategy_mode||s.strategy_mode):s.strategy_mode)||'-';
const selectedStrategy=(s.market_mode==='crypto'?(s.selected_crypto_strategy_mode||s.selected_strategy_mode):(s.selected_strategy_mode||s.strategy_mode))||'-';
document.getElementById('st_strategy').textContent=(currentStrategy===selectedStrategy?currentStrategy:currentStrategy+' (bytter til '+selectedStrategy+')')+(s.market_mode==='auto'?' / krypto '+(s.crypto_strategy_mode||'-'):'');const ii=s.intelligence||{};renderWorld(ii);document.getElementById('st_intel').innerHTML=pill(ii.enabled!==false);const pe=s.profit_engine||{};document.getElementById('st_edge').innerHTML=pill(pe.enabled!==false)+(s.entry_diagnostics?.paper_edge_research===true?' • PAPER-læring':'');const ah=s.audit_health||{},lh=s.learning_health||{},bh=s.broker_history||{},sb=s.storage_backup||{};const storageLabel=sb.configured?(sb.last_error?'backupfeil':sb.last_success_utc?'databasebackup hver 5. min':'backup venter'):ah.persistent===false?'midlertidig lagring':'lokal lagring';document.getElementById('auditSummary').textContent='Historikk: '+((ah.last_error||lh.last_error)?'lagringsfeil':storageLabel)+' • Alpaca '+(bh.stream||'starter')+' • '+(bh.sync_complete?'historikk hentet':'historikk venter');const ae=s.adaptive_edge||{},md=s.market_data||{};const sh=ae.shadow?.models||{};const shN=Object.values(sh).reduce((a,x)=>a+Number(x?.samples||0),0);document.getElementById('st_adaptive').textContent=`${String(md.stock_feed||'iex').toUpperCase()} • router ${ae.router?'ON':'OFF'} • univers ${s.stock_session==='CLOSED'?'stengt':s.market_mode==='crypto'?'av':`${Number(ae.active_symbols||0)}/${Number(ae.total_symbols||0)}`} • shadow ${shN}`;document.getElementById('st_regime').textContent=(ii.regime_label||'-')+' '+(ii.regime_score??'');document.getElementById('st_risk').textContent=(ii.global_risk??'-')+'/100';document.getElementById('st_news').textContent=ii.last_headline||'-';document.getElementById('st_pnl').textContent=fmt(s.day_pnl_usd);renderProfit(s.profit_summary||{today_usd:s.day_pnl_usd});document.getElementById('st_last').textContent=s.last_update||'';document.getElementById('st_notes').textContent=s.notes||'';{const dg=s.drawdown_guard||{},bn=document.getElementById('ddBanner');if(bn){if(dg.buys_blocked){bn.style.display='block';bn.textContent='';bn.append((dg.message||'Nye kjøp er stoppet.')+(dg.halted_at?' (stoppet '+dg.halted_at+', verdi '+dg.halted_equity+' mot topp '+dg.halted_peak+') ':' '));if(dg.halted){const b=document.createElement('button');b.textContent='Start kjøp igjen';b.onclick=async()=>{if(confirm('Starte nye kjøp igjen? Toppen settes til dagens kontoverdi.')){await fetch('/api/drawdown/resume',{method:'POST'});location.reload();}};bn.append(b);}}else{bn.style.display='none';}}}const act=s.trade_activity||{};document.getElementById('st_filled_24h').textContent=act.filled_orders_24h==null?'Ukjent':(act.history_may_be_capped?'Minst ':'')+act.filled_orders_24h;document.getElementById('st_last_fill').textContent=act.last_fill_utc||'Ukjent';if(!strategySaving&&!strategyChoiceDirty){
  const select=document.getElementById('strategySel');
  const saved=s.selected_strategy_mode||s.strategy_mode||'scalp';
  if(['scalp','hype','trend','cross'].includes(saved))select.value=saved;
}document.getElementById('paperTests').style.display=s.paper===false?'none':'block';selectedControl(s);const aepPanel=document.getElementById('aepProtection');if(aepPanel)aepPanel.style.display=unmanaged.AEP?.protection_status==='NO_STOP_ORDER'?'block':'none';const ab=document.getElementById('authBanner');if(unverified.length){ab.className='banner bad';ab.textContent='ADVARSEL: '+unverified.map(sym=>sym+' ('+String(unmanaged[sym]?.protection_status||'ukjent')+')').join(', ')+'. Posisjonen styres ikke automatisk av boten. Sjekk Alpaca PAPER; ingen ordre er lagt inn.';}else if(unmanagedSymbols.length){ab.className='banner '+(guardBad||s.auth_ok!==true?'warn':'info');ab.textContent='Manuell PAPER-posisjon: '+unmanagedSymbols.map(sym=>sym+' ('+unmanaged[sym].open_stop_qty+'/'+unmanaged[sym].qty+' dekket av registrert stopordre)').join(', ')+'. Ikke automatisk forvaltet; stopordre garanterer ikke utførelse.'+(guardBad?' Avstemming kreves.':'');}else if(s.auth_ok===false){ab.className='banner bad';ab.textContent='Alpaca avviser API-nøklene.'}else if(live&&cr.render&&cr.always_on_expected===false){ab.className='banner warn';ab.textContent='Trading kjører, men Render FREE kan sovne når dashboardet lukkes. Oppgrader Compute til 0.5c-512mb for ekte 24/7.'}else if(live){ab.className='banner good';ab.textContent=running?'Motor ONLINE – trading er STARTET.':'Motor ONLINE – trading er STOPPET/PAUSET.'}else{ab.className='banner warn';ab.textContent='Motoren starter eller restarter…'}renderSymbols(s.symbols||{},s.symbol_pnl);if(window.TradingMarketTerminal)window.TradingMarketTerminal.updateStatus(s);renderOrders(s.orders||[]);const lo=(s.orders||[])[0]?.id||'-';document.getElementById('lastOrderId').textContent=lo}catch(e){if(e?.name==='AbortError')return;if(e?.message==='login_required'){dashboardLoginRequired=true;stopDashboardPolling();}document.getElementById('liveDot').className='dot bad';document.getElementById('liveText').textContent='OFFLINE'}}
function refreshLoop(){
 if(document.hidden||dashboardLoginRequired)return Promise.resolve();
 if(dashboardLoopPromise)return dashboardLoopPromise;
 if(dashboardPollTimer!==null){clearTimeout(dashboardPollTimer);dashboardPollTimer=null;}
 const pending=refresh(false).finally(()=>{
  if(dashboardLoopPromise!==pending)return;
  dashboardLoopPromise=null;
  if(!document.hidden&&!dashboardLoginRequired)dashboardPollTimer=setTimeout(()=>{dashboardPollTimer=null;refreshLoop();},dashboardRefreshMs);
 });
 dashboardLoopPromise=pending;return pending;
}
let dashboardWasHidden=document.hidden;
document.addEventListener('visibilitychange',()=>{
 const hidden=document.hidden;if(hidden===dashboardWasHidden)return;dashboardWasHidden=hidden;
 if(hidden)stopDashboardPolling();else refreshLoop();
});
refreshLoop();
// End dashboard GET polling.
</script><script src="/static/paper-research.js"></script><script src="/static/report-download.js?v={{ build_id }}"></script></body></html>\n"""


def _initial_status_text(page: str) -> str:
    """Server-side start text, so readers without JavaScript (and the seconds before the first
    status fetch) see the real state instead of a placeholder. Display only; JS overwrites it."""
    try:
        control = safe_read_json(CONTROL_PATH, {}) or {}
        status = safe_read_json(STATUS_PATH, {}) or {}
        engine = str(status.get("engine_state") or "STARTING").upper()
        live = bool(status.get("auth_ok")) and engine == "RUNNING"
        running = control.get("armed") is True and not control.get("paused") and not control.get("kill")
        chip = "PAPER AKTIV" if running else "TRADING PAUSET"
        chip_cls = "on" if running else "off"
        page = page.replace('<span id="headerRunChip" class="runChip off">LASTER STATUS …</span>',
                            f'<span id="headerRunChip" class="runChip {chip_cls}">{chip}</span>', 1)
        page = page.replace('<div id="liveText" class="sysValue">KOBLER TIL</div>',
                            f'<div id="liveText" class="sysValue">{"ONLINE" if live else "IKKE KLAR"}</div>', 1)
    except Exception:  # noqa: BLE001 - never break the page for a start text
        pass
    return page


@app.get("/")
def home():
    # Dashboard HTML contains modern JavaScript/CSS braces. Serving it directly
    # avoids Jinja interpreting client-side syntax while still substituting the
    # two server values the page needs. Login remains a normal Jinja template.
    _marker = '<section class="card tableCard sectionSpace" aria-label="Enkel resultatoversikt">'
    page = HTML.replace(_marker, PERFORMANCE_VIEW_HTML + _marker, 1) if _marker in HTML else HTML.replace("</body>", PERFORMANCE_VIEW_HTML + "</body>", 1)
    page = page.replace("</body>", MARKET_TERMINAL_HTML + "</body>").replace("{{ bot_version }}", str(BOT_VERSION)).replace("{{ build_id }}", str(BUILD_ID))
    page = _initial_status_text(page)
    if g.get("read_only_viewer"):
        page = page.replace("</body>", VIEWER_HTML + "</body>", 1)
    resp = Response(page, mimetype="text/html")
    if g.get("read_only_viewer"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/manifest.webmanifest")
def manifest():
    return app.send_static_file("manifest.webmanifest")


@app.get("/service-worker.js")
def service_worker():
    resp = app.send_static_file("sw.js")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.get("/healthz")
def healthz():
    st = safe_read_json(STATUS_PATH, {})
    last = st.get("last_update") if isinstance(st, dict) else None
    age = None
    if last:
        try:
            age = max(0.0, time.time() - datetime.fromisoformat(str(last).replace("Z", "+00:00")).timestamp())
        except Exception:
            pass
    engine = st.get("engine_state") if isinstance(st, dict) else None
    ok = engine not in {"AUTH_ERROR", "CRASHED"}
    return jsonify({"ok": bool(ok), "engine_state": engine or "STARTING", "status_age_sec": age, "version": BOT_VERSION, "cloud_runtime": st.get("cloud_runtime", {}), "broker_history": st.get("broker_history", {}), "storage_backup": st.get("storage_backup", {}), "memory": memory_snapshot()}), (200 if ok else 503)


@app.post("/api/aep-protection/preview")
def aep_protection_preview():
    from paper_aep_protection import AepProtectionError, fresh_aep_unprotected
    try:
        from trading_bot import AlpacaRest, load_cfg
        info = fresh_aep_unprotected(AlpacaRest(load_cfg()))
    except AepProtectionError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.code
    except Exception:
        return jsonify({"ok": False, "error": "Kan ikke hente Alpaca PAPER-data"}), 503
    nonce = secrets.token_urlsafe(22)
    session["aep_stop_preview"] = {"nonce": nonce, "qty": info["qty"], "current_price": info["current_price"], "expires": time.time()+120}
    return jsonify({"ok": True, **info, "preview_nonce": nonce})


def _aep_same_origin_request() -> bool:
    """Validate the actual browser origin, independent of proxy scheme.

    Render may terminate TLS at its proxy and expose request.host_url using
    HTTP internally, even while Chrome correctly sends HTTPS in Origin.
    Compare normalized origin host/port, while requiring HTTPS in PUBLIC_MODE.
    Keep the signed session preview, nonce and explicit consent checks.
    """
    from urllib.parse import urlsplit
    fetch_site = str(request.headers.get("Sec-Fetch-Site") or "").lower()
    if fetch_site in {"cross-site", "same-site"}:
        return False
    origin = str(request.headers.get("Origin") or "")
    if not origin:
        # Older desktop webviews omit Origin for same-origin POST; the
        # per-session random preview nonce must still be validated.
        return True
    try:
        parsed = urlsplit(origin)
        port = parsed.port
        req_host = urlsplit("http://" + str(request.host)).hostname
    except (ValueError, TypeError):
        return False
    if (parsed.scheme not in {"http", "https"} or parsed.username or
            parsed.password or parsed.path or parsed.query or parsed.fragment or
            not parsed.hostname or parsed.hostname.lower() != str(req_host or "").lower()):
        return False
    if PUBLIC_MODE and parsed.scheme != "https":
        return False
    expected_port = 443 if parsed.scheme == "https" else 80
    if port not in (None, expected_port):
        return False
    return True


@app.post("/api/aep-protection/confirm")
def aep_protection_confirm():
    from paper_aep_protection import AepProtectionError, submit_approved_aep_stop
    if not _aep_same_origin_request():
        return jsonify({"ok": False, "error": "Ugyldig opprinnelse. Åpne appen fra riktig nettadresse."}), 403
    data = request.get_json(silent=True) or {}
    preview = session.pop("aep_stop_preview", None)
    if not isinstance(preview, dict) or not secrets.compare_digest(str(data.get("nonce") or ""), str(preview.get("nonce") or "-")):
        return jsonify({"ok": False, "error": "Hent en ny forhåndsvisning"}), 409
    if data.get("confirm") != "BEKREFT AEP PAPER STOP":
        return jsonify({"ok": False, "error": "Bekreftelse mangler"}), 409
    try:
        from trading_bot import AlpacaRest, load_cfg
        result = submit_approved_aep_stop(AlpacaRest(load_cfg()), STATE_DIR, preview=preview, stop_price=data.get("stop_price"))
    except AepProtectionError as exc:
        return jsonify({"ok": False, "error": exc.message}), exc.code
    except Exception:
        return jsonify({"ok": False, "error": "Ordrestatus uavklart; sjekk PAPER-kontoen"}), 503
    return jsonify(result)


@app.get("/api/control")
def api_control_get():
    control = safe_read_json(CONTROL_PATH, None)
    if not isinstance(control, dict):
        return jsonify(ok=False, error="control_unavailable"), 503
    return jsonify(control)


@app.post("/api/control")
def api_control_post():
    if not _aep_same_origin_request():
        return jsonify(ok=False,error='origin_denied'),403
    patch = request.get_json(silent=True)
    if not isinstance(patch, dict) or not patch:
        return jsonify(ok=False,error='invalid_control'),400
    allowed = {
        "paused","kill","armed","extended_hours","test_mode","strategy_mode","crypto_strategy_mode","market_mode",
        "fast_sma","slow_sma","hype_mom_n","min_mom_pct","min_move_pct","min_slope_pct","cooldown_sec",
        "take_profit_pct","stop_loss_pct","trailing_activate_pct","trailing_stop_pct","max_hold_sec","refresh_bars_every_sec",
        "crypto_cooldown_sec","crypto_take_profit_pct","crypto_stop_loss_pct","crypto_trailing_activate_pct","crypto_trailing_stop_pct",
        "crypto_max_hold_sec","crypto_max_spread_bps","crypto_taker_fee_bps","crypto_min_net_edge_bps","crypto_entry_confirm_bars",
        "activity_profile","intelligence_enabled","intelligence_entry_score","intelligence_exit_score","paper_edge_research",
        "soft_exit_min_hold_sec","soft_exit_confirm_sec","entry_require_signal_reset","stock_entry_cutoff_min","stock_flatten_before_close_min","stock_loss_streak_window_sec","stock_loss_streak_count","stock_loss_streak_cooldown_sec","decision_log_interval_sec",
        "adaptive_router_enabled","dynamic_universe_enabled","dynamic_universe_top_n","sector_confirmation_enabled","champion_challenger_enabled","shadow_log_interval_sec","market_discovery_enabled","ai_training_enabled","v7_shadow_enabled","research_worker_enabled","ai_pilot_trial_enabled","stock_stream_quotes_enabled"
    }
    enums = {'market_mode': {'auto','stocks','crypto'}, 'activity_profile': {'active','balanced'}, 'strategy_mode': {'scalp','hype','trend','cross'}, 'crypto_strategy_mode': {'scalp','trend','cross'}}
    bools = {'paused','kill','armed','extended_hours','test_mode','intelligence_enabled','entry_require_signal_reset','adaptive_router_enabled','dynamic_universe_enabled','sector_confirmation_enabled','champion_challenger_enabled','paper_edge_research','market_discovery_enabled','ai_training_enabled','v7_shadow_enabled','research_worker_enabled','ai_pilot_trial_enabled','stock_stream_quotes_enabled'}
    if set(patch)-allowed:
        return jsonify(ok=False,error='unknown_control'),400
    for key,value in patch.items():
        valid = (isinstance(value,str) and value in enums[key]) if key in enums else type(value) is bool if key in bools else (type(value) in (int,float) and math.isfinite(value) and value >= 0)
        if not valid:
            return jsonify(ok=False,error='invalid_'+key),400
    with _CONTROL_LOCK:
        current = safe_read_json(CONTROL_PATH,None)
        if not isinstance(current,dict):
            return jsonify(ok=False,error='control_unavailable'),503
        if current.get('kill') and patch.get('armed') and not patch.get('paused',False):
            return jsonify(ok=False,error='reset_emergency_stop_first'),409
        if patch.get('kill') is True:
            patch.update(armed=False,paused=True)
        try:
            return jsonify(patch_control(patch))
        except ControlStateUnavailable:
            return jsonify(ok=False, error="control_unavailable"), 503


@app.get("/api/status")
def api_status():
    st = safe_read_json(STATUS_PATH, {})
    defaults = {"version":BOT_VERSION,"paper":True,"auth_ok":None,"engine_state":"STARTING","armed":False,"paused":True,"kill":False,"extended_hours":False,"auto_extended":False,"market_mode":"auto","stock_session":"CLOSED","crypto_24_7":True,"test_mode":False,"strategy_mode":"scalp","last_update":"","day_pnl_usd":None,"profit_summary":{"today_usd":None,"today_pct":None,"days3_usd":None,"days3_pct":None,"days7_usd":None,"days7_pct":None},"execution_guard":{"enabled":True,"active_exits":0,"blocked_entries":0,"reconcile_required":0},"adaptive_edge":{"enabled":True,"router":True,"active_symbols":0,"total_symbols":0},"market_data":{"stock_feed":"iex"},"notes":"","symbols":{},"orders":[]}
    if isinstance(st, dict): defaults.update(st)
    try:
        import drawdown_guard
        defaults["drawdown_guard"] = drawdown_guard.public_status(STATE_DIR)
    except Exception:
        pass
    usage = safe_read_json(STATE_DIR / "render_usage.json", {})
    if isinstance(usage, dict) and usage:
        current = defaults.get("render_usage") if isinstance(defaults.get("render_usage"), dict) else {}
        defaults["render_usage"] = {**current, **usage}
    saxo = safe_read_json(STATE_DIR / "saxo_sim_status.json", {})
    if isinstance(saxo, dict) and saxo:
        defaults["saxo_sim"] = saxo
    fx_shadow = safe_read_json(STATE_DIR / "saxo_fx_shadow.json", {})
    if isinstance(fx_shadow, dict) and fx_shadow:
        defaults["saxo_fx_shadow"] = fx_shadow
    # Under bandwidth savings, the motor status can be minutes behind the
    # preference saved in control.json. Keep the selector on the saved value.
    saved_control = safe_read_json(CONTROL_PATH, None)
    if not isinstance(saved_control, dict):
        defaults['control_unavailable'] = True
    if isinstance(saved_control, dict):
        defaults['selected_control'] = {k: saved_control[k] for k in ('market_mode','activity_profile','armed','paused','kill','extended_hours','test_mode','paper_edge_research','control_revision') if k in saved_control}
        selected = saved_control.get("strategy_mode")
        selected_crypto = saved_control.get("crypto_strategy_mode")
        if selected in {"scalp", "hype", "trend", "cross"}:
            defaults["selected_strategy_mode"] = selected
        if selected_crypto in {"scalp", "trend", "cross"}:
            defaults["selected_crypto_strategy_mode"] = selected_crypto
    defaults["version"] = BOT_VERSION
    defaults["build_id"] = BUILD_ID
    defaults["server_started_at_utc"] = STARTED_AT
    defaults["storage_budget"] = disk_budget(STATE_DIR)
    usage = defaults.get("render_usage") or {}
    if str(usage.get("policy", "")).upper() in {"HARD", "OVER"}:
        usage["new_entries_blocked"] = True
    defaults["performance_note"] = "Kontoendring inkluderer åpne og manuelle posisjoner; den er ikke netto fra avsluttede bot-handler."
    return jsonify(compact_status(defaults) if request.args.get("compact") == "1" else defaults)


@app.get("/api/kildestatus")
def api_kildestatus():
    """Public, read-only source status (no secrets, account or order data)."""
    from source_status import build_source_status
    resp = jsonify(build_source_status(safe_read_json(STATUS_PATH, {})))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/kontroll")
def api_kontroll():
    """Public, read-only control summary: trend decisions + 24h Alpaca PAPER orders/positions."""
    import control_summary

    def make_api():
        import trading_bot
        return trading_bot.AlpacaRest(trading_bot.load_cfg())

    import status_snapshot
    try:
        snap = status_snapshot.build(STATE_DIR)
    except Exception:
        snap = {}
    data = dict(control_summary.cached_summary(snap, make_api))
    try:
        import drawdown_guard
        data["drawdown_guard"] = drawdown_guard.public_status(STATE_DIR)  # live, not cached
    except Exception:
        pass
    try:
        import dashboard_check
        data["dashboard_avvik"] = dashboard_check.dashboard_avvik(
            STATE_DIR, account_positions=(data.get("open_positions") or {}).get("total"))  # local files only
        data["dashboard_merknader"] = dashboard_check.dashboard_merknader(STATE_DIR)
    except Exception:
        pass
    resp = jsonify(data)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.post("/api/drawdown/resume")
def api_drawdown_resume():
    """Owner approval (dashboard login required): buys may start again, peak restarts at today's value."""
    import drawdown_guard
    import trading_bot
    try:
        api = trading_bot.AlpacaRest(trading_bot.load_cfg())
        eq = float(api._req("GET", f"{api.cfg.trading_base}/v2/account").get("equity"))
        st = drawdown_guard.resume(STATE_DIR, eq)
    except Exception as exc:
        return jsonify(ok=False, error="resume_failed", detail=type(exc).__name__), 502
    return jsonify(ok=True, status=drawdown_guard.public_status(STATE_DIR))


@app.get("/api/historikk")
def api_historikk():
    """Public, read-only Alpaca PAPER equity history and orders (cached, bounded, no secrets)."""
    import alpaca_historikk

    def make_api():
        import trading_bot
        return trading_bot.AlpacaRest(trading_bot.load_cfg())

    resp = jsonify(alpaca_historikk.cached_build(make_api))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/regnskap")
def api_regnskap():
    """Public, read-only account ledger: per-sleeve result after costs reconciled with account equity."""
    import account_ledger

    def make_api():
        import trading_bot
        return trading_bot.AlpacaRest(trading_bot.load_cfg())

    resp = jsonify(account_ledger.cached_build(make_api, STATE_DIR))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/performance")
def api_performance():
    """Read-only week/month results and trend-vs-SPY comparison. No orders."""
    import performance_view

    def fetch():
        import trading_bot
        cfg = trading_bot.load_cfg()
        return trading_bot.AlpacaRest(cfg).portfolio_history("1A", "1D", continuous=False)

    try:
        return jsonify(performance_view.build(STATE_DIR, fetch))
    except Exception as exc:
        return jsonify({"ok": False, "error": "performance_failed", "detail": str(exc)[:300]}), 500


@app.get("/api/profit_trades")
def api_profit_trades():
    try:
        days = int(request.args.get("days", "1"))
    except Exception:
        days = 1
    if days not in {1, 3, 7}:
        return jsonify({"ok": False, "error": "days_must_be_1_3_or_7"}), 400
    now = time.time()
    cached = _PROFIT_TRADES_CACHE.get(days)
    if cached and now - cached[0] < 60:
        return jsonify({"ok": True, **cached[1], "cached": True})
    try:
        import trading_bot
        from trade_export import realized_winning_trades
        cfg = trading_bot.load_cfg()
        api = trading_bot.AlpacaRest(cfg)
        data = realized_winning_trades(api, days, max_items=50)
        _PROFIT_TRADES_CACHE[days] = (now, data)
        return jsonify({"ok": True, **data, "cached": False})
    except Exception as exc:
        return jsonify({"ok": False, "error": "profit_trades_failed", "detail": str(exc)[:500]}), 500


@app.get("/api/export")
def api_export():
    if request.method == 'HEAD':
        # A link probe must neither build nor consume a report.
        return Response(status=405, headers={'Allow': 'GET'})
    job_id = request.args.get('job')
    if job_id:
        from analysis_jobs import ANALYSIS_JOBS
        job, error = ANALYSIS_JOBS.begin_download(job_id)
        if error:
            return jsonify(ok=False, error=error), 409
        try:
            resp = send_file(job['handle'], mimetype='application/zip', as_attachment=True,
                             download_name=job['filename'], max_age=0, conditional=False)
            resp.content_length = job['size_bytes']
            resp.headers['Cache-Control'] = 'no-store'
            resp.headers['X-TradingBot-SHA256'] = job['sha256']
            resp.headers['X-TradingBot-Export-Version'] = job['schema']
            resp.headers['X-Content-Type-Options'] = 'nosniff'
            # Wrap the iterable: direct_passthrough may skip Response.close callbacks.
            from werkzeug.wsgi import ClosingIterator
            resp.response = ClosingIterator(resp.response,
                lambda: ANALYSIS_JOBS.finish_download(job_id,job['handle']))
            return resp
        except Exception:
            ANALYSIS_JOBS.finish_download(job_id,job['handle'])
            return jsonify(ok=False, error='report_download_failed'), 500
    try:
        days = int(request.args.get("days", "7"))
    except Exception:
        days = 7
    if days < 1 or days > 30:
        return jsonify({"ok": False, "error": "days_must_be_1_to_30"}), 400
    if not _EXPORT_LOCK.acquire(blocking=False):
        response = jsonify({"ok": False, "error": "export_in_progress", "detail": "En analysefil bygges allerede. Vent til den er ferdig og prov igjen."})
        response.status_code = 429
        response.headers["Retry-After"] = "30"
        return response
    export_file = None
    try:
        memory = export_memory_status()
        if not memory['allowed']:
            return jsonify(ok=False, error=memory['error'], memory=memory), 503
        print('ANALYSIS_EXPORT_LEGACY_START ' + json.dumps({'days': days, 'memory': memory_snapshot()}), flush=True)
        from trade_export import build_ai_analysis_export_file
        from analysis_jobs import MAX_BUILD_SECONDS
        from report_streaming import report_deadline
        import time
        with report_deadline(time.monotonic() + MAX_BUILD_SECONDS):
            export_file, manifest = build_ai_analysis_export_file(days, STATE_DIR, BOT_VERSION)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"TradingBot_AI_ANALYSE_{days}d_{stamp}UTC.zip"
        resp = send_file(export_file, mimetype="application/zip", as_attachment=True, download_name=filename, max_age=0, conditional=False)
        export_file.seek(0, 2)
        resp.content_length = export_file.tell()
        export_file.seek(0)
        resp.call_on_close(export_file.close)
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["X-TradingBot-Export-Version"] = str(manifest.get("export_schema") or "")
        print('ANALYSIS_EXPORT_LEGACY_READY ' + json.dumps({'days': days, 'bytes': resp.content_length, 'memory': memory_snapshot()}), flush=True)
        return resp
    except Exception as exc:
        if export_file is not None:
            export_file.close()
        code = "REPORT_BUILD_TIMEOUT" if str(exc) == "REPORT_BUILD_TIMEOUT" else "export_failed"
        return jsonify({"ok": False, "error": code}), 500
    finally:
        _EXPORT_LOCK.release()


@app.post('/api/analysis/start')
def api_analysis_start():
    if not _aep_same_origin_request():
        return jsonify(ok=False, error='origin_denied'), 403
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error='json_required'), 400
    from analysis_jobs import ANALYSIS_JOBS
    status, code = ANALYSIS_JOBS.start(data.get('days', 7), STATE_DIR, BOT_VERSION)
    response = jsonify(status)
    response.status_code = code
    response.headers['Cache-Control'] = 'no-store'
    if code in {429, 503}:
        response.headers['Retry-After'] = '30'
    return response


@app.get('/api/analysis/status')
def api_analysis_status():
    from analysis_jobs import ANALYSIS_JOBS
    response = jsonify(ANALYSIS_JOBS.status(request.args.get('job')))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/api/report-storage')
def api_report_storage():
    status = app.extensions.get('report_storage_status')
    result = status() if status else {'connected': False, 'destination': 'AI/TR bots/Lagring'}
    response = jsonify({**result, 'reports_destination': 'selected_browser_folder_or_download',
        'reports_uploaded_by_server': False,
        'note': 'Velg den lokale OneDrive-mappen for rapporter. OneDrive-programmet synkroniserer filen; synkronisering kan ikke bekreftes av denne appen.'})
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.post("/api/evidence-backup/start")
def api_evidence_backup_start():
    """Schedule an authenticated one-shot PAPER backup when bandwidth is safe."""
    from evidence_backup_jobs import BACKUP_JOBS
    status, http_code = BACKUP_JOBS.start(STATE_DIR)
    response = jsonify(status)
    response.status_code = http_code
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/evidence-backup/status")
def api_evidence_backup_status():
    from evidence_backup_jobs import BACKUP_JOBS
    response = jsonify(BACKUP_JOBS.status())
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/evidence-backup")
def api_evidence_backup():
    """Download only a ready, verified export. Never build during HTTP GET."""
    if request.method == "HEAD":
        # Link probes must not consume a ready archive or reserve bandwidth.
        return Response(status=405, headers={"Allow": "GET"})
    from evidence_backup_jobs import BACKUP_JOBS
    job, error = BACKUP_JOBS.begin_download(STATE_DIR)
    if error:
        code = 403 if error == "paper_only_required" else 429 if "budget" in error else 503
        response = jsonify({"ok": False, "error": error})
        response.status_code = code
        response.headers["Cache-Control"] = "no-store"
        return response
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        result = send_file(
            job["handle"], as_attachment=True,
            download_name=f"TradingBot_EVIDENCE_{stamp}UTC.zip",
            mimetype="application/zip", conditional=False, max_age=0,
        )
        result.headers["Cache-Control"] = "no-store, private, max-age=0"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["X-TradingBot-SHA256"] = job["zip_sha256"]
        result.headers["X-TradingBot-Evidence-Format"] = "tradingbot-paper-evidence-v1"
        result.content_length = job["size_bytes"]
        # send_file's direct passthrough skips Response.close callbacks.
        # The WSGI iterable is closed on both completion and disconnect.
        from werkzeug.wsgi import ClosingIterator
        result.response = ClosingIterator(result.response,
            lambda: BACKUP_JOBS.finish_download(job["job_id"]))
        return result
    except Exception:
        BACKUP_JOBS.finish_download(job["job_id"])
        return jsonify({"ok": False, "error": "backup_download_failed"}), 500


from archive_relay import register as register_archive_relay
register_archive_relay(app,STATE_DIR)


def order_check(side):
    if not _aep_same_origin_request():
        return jsonify(ok=False,error='origin_denied'),403
    data=request.get_json(silent=True)
    if not isinstance(data,dict) or data.get('dry_run') is not True:
        return jsonify(ok=False,error='dry_run_required_no_order_sent'),409
    sym=str(data.get('symbol') or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9./-]{1,16}',sym):
        return jsonify(ok=False,error='invalid_symbol'),400
    qty=data.get('qty',1)
    if type(qty) not in (float,int) or not math.isfinite(qty) or qty<=0:
        return jsonify(ok=False,error='invalid_qty'),400
    st=safe_read_json(STATUS_PATH,{})
    if st.get('paper') is not True or st.get('auth_ok') is not True:
        return jsonify(ok=False,error='PAPER_status_unverified'),409
    state=(st.get('symbols') or {}).get(sym)
    if not isinstance(state,dict):
        return jsonify(ok=False,error='symbol_not_in_current_scan'),404
    if side=='sell':
        detail=f"Registrert posisjon: {state.get('pos_qty',0)} stk"
    else:
        detail=f"Kontroll av {qty} stk; motorstatus: {state.get('action','ukjent')}"
    return jsonify(ok=True,dry_run=True,order_sent=False,message=f"{sym}: {detail}. Bufret motorstatus {st.get('last_update','ukjent')}; ingen ordre sendt.")

@app.post("/api/test_buy")
def api_test_buy():
    return order_check('buy')

@app.post("/api/test_sell_all")
def api_test_sell_all():
    return order_check('sell')


# These routes use the same authentication middleware and origin validation.
from research_routes import register_research
register_research(app, STATE_DIR, safe_read_json, _aep_same_origin_request)

from market_chart import register_market_chart

def _market_chart_api():
    # Construct lazily, after cloud_app installs the shared API-budget wrapper.
    from trading_bot import AlpacaRest, load_cfg
    return AlpacaRest(load_cfg())


register_market_chart(
    app, STATE_DIR, safe_read_json, api_factory=_market_chart_api,
    live_bars_provider=lambda symbol: app.extensions.get("market_chart_live_bars", lambda _: [])(symbol),
    api_budget_provider=lambda: app.extensions.get("market_chart_api_budget", lambda: {})(),
)


@app.get('/api/market-discovery')
def api_market_discovery():
    """Read the bounded local screener; browser filters never trigger a scan."""
    if request.method == 'HEAD':
        return Response(status=405, headers={'Allow': 'GET'})
    status = safe_read_json(STATUS_PATH, {})
    status = status if isinstance(status, dict) else {}
    if (status.get('paper') is False or
            str(os.getenv('ALPACA_PAPER', 'true')).lower() not in {'true', '1', 'yes', 'y', 'on'}):
        return jsonify(ok=False, error='paper_only_required'), 403
    scanner = app.extensions.get('market_discovery')
    if scanner is None:
        return jsonify(ok=False, error='market_discovery_starting', retry_after_sec=30), 503
    try:
        payload = scanner.query(request.args.to_dict())
        universe = status.get('market_chart_universe') or {}
        if isinstance(payload.get('summary'), dict):
            core = universe.get('core_stock_symbols')
            combined = universe.get('stock_symbols')
            if isinstance(core, list):
                payload['summary']['core_count'] = len(core)
            if isinstance(combined, list):
                payload['summary']['combined_count'] = len(combined)
    except ValueError:
        return jsonify(ok=False, error='invalid_discovery_filter'), 400
    except Exception:
        return jsonify(ok=False, error='market_discovery_unavailable', retry_after_sec=60), 503
    response = jsonify(payload)
    response.headers['Cache-Control'] = 'private, no-store'
    return response

if __name__ == "__main__":
    host = os.getenv("DASHBOARD_BIND", "127.0.0.1")
    port = int(os.getenv("PORT", os.getenv("DASHBOARD_PORT", "5050")))
    app.run(host=host, port=port, debug=False, threaded=True)


