#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloud launcher: runs trading engine + secure web dashboard in one service."""
from __future__ import annotations

import os
import threading
import feature_flags
import time
import traceback
from pathlib import Path


def _strip_env_value(v: str) -> str:
    v = (v or "").strip().lstrip("\ufeff").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    return v


def _load_bootstrap_env() -> None:
    """Load local/Render secret files before importing dashboard/engine modules."""
    here = Path(__file__).resolve().parent
    paths = [
        Path('/etc/secrets/tradingbot.env'),
        Path('/etc/secrets/alpaca_keys.env'),
        here / 'tradingbot.env',
        here / 'ALPACA_KEYS.env',
        here / '.env',
    ]
    for path in paths:
        if not path.exists():
            continue
        try:
            for raw in path.read_text(encoding='utf-8-sig', errors='replace').splitlines():
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key = key.strip()
                value = _strip_env_value(value)
                if key and value:
                    os.environ.setdefault(key, value)
            print(f'Loaded config file: {path}')
        except Exception as exc:
            print(f'WARNING: could not read config file {path}: {exc}')


_load_bootstrap_env()

from waitress import serve

import trading_bot
from alpaca_v49 import install_v49
from market_chart_cache import engine_chart_bars
from control_server import app, patch_control, safe_read_json, safe_write_json, STATUS_PATH
from render_usage_guard import RenderUsageGuard
from saxo_sim import SaxoSimEngine
from saxo_oauth import register_saxo_oauth
from onedrive_backup import OneDriveBackup
from onedrive_oauth import register_onedrive_oauth
from onedrive_rclone import RcloneBackup
from google_drive_rclone import GoogleDriveBackup, GoogleDriveBackupError
from onedrive_backup import OneDriveBackupError
from flask import jsonify, request
import hmac

# Install monkey-patches before the engine constructs AlpacaRest / IntelligenceEngine.
# The sidecar itself starts only after persistent state has been restored.
ALPACA_EDGE = install_v49(trading_bot)
app.extensions['market_chart_api_budget'] = lambda: ALPACA_EDGE.budget.summary_for('https://data.alpaca.markets/v2/stocks/bars')


def market_chart_live_bars(symbol):
    """Reuse bot history plus its existing stream; no new collection/subscription."""
    return engine_chart_bars(ALPACA_EDGE.intelligence_instance, symbol)


app.extensions['market_chart_live_bars'] = market_chart_live_bars
RENDER_USAGE_GUARD = RenderUsageGuard(trading_bot.STATE_DIR)
SAXO_SIM = SaxoSimEngine(trading_bot.STATE_DIR)
register_saxo_oauth(app, SAXO_SIM)
ONEDRIVE_BACKUP = OneDriveBackup(trading_bot.STATE_DIR)
register_onedrive_oauth(app, ONEDRIVE_BACKUP)
RCLONE_BACKUP = RcloneBackup(trading_bot.STATE_DIR, pairing_only=True)
GOOGLE_BACKUP = GoogleDriveBackup(trading_bot.STATE_DIR)

def report_storage_status():
    rclone = RCLONE_BACKUP.status()
    graph = ONEDRIVE_BACKUP.status()
    # The owner chose the existing rclone built-in OneDrive app, NOT a new
    # Entra registration. Only rclone may be reported as the active backend.
    return {
        'connected': bool(rclone['connected']),
        'destination': rclone['destination'],
        'backend': 'rclone' if rclone['connected'] else 'none',
        'rclone': rclone, 'graph': graph,
    }

app.extensions['report_storage_status'] = report_storage_status
# Safe startup diagnostics: log filenames/presence and sizes only, no
# trading credentials or SQLite data. Needed to explain 503 evidence exports.
try:
    from state_storage import FILES as _EVIDENCE_FILES
    _evidence_state = Path(trading_bot.STATE_DIR)
    print("EVIDENCE_BACKUP_SOURCE_CHECK " + " ".join(
        f"{name}={'missing' if not (_evidence_state / name).exists() else str((_evidence_state / name).stat().st_size)}"
        for name in _EVIDENCE_FILES
    ), flush=True)
except (OSError, ValueError) as _backup_diag_err:
    print("EVIDENCE_BACKUP_SOURCE_CHECK error=" + type(_backup_diag_err).__name__, flush=True)

_PAIR_FAILURES = []
_PAIR_LOCK = threading.Lock()

@app.get("/onedrive/server-setup")
def onedrive_server_setup():
    """Authenticated, no-store self-service pairing for the existing backup worker.

    The user's OAuth token and dashboard password are submitted only by the
    browser over HTTPS to the existing /api/onedrive/pair endpoint. Never
    expose them in a URL, cookie, log, rendered template or public repository.
    """
    from flask import make_response, render_template
    response = make_response(render_template("onedrive-server-setup.html"))
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    )
    return response


@app.post("/api/onedrive/pair")
def onedrive_pair():
    # Strictly isolated setup endpoint; no browser session, no trading actions.
    # The HTTPS request must carry the existing dashboard password in a header.
    if not request.is_secure:
        return jsonify({"ok": False, "error": "https_required"}), 403
    now = time.monotonic()
    with _PAIR_LOCK:
        _PAIR_FAILURES[:] = [x for x in _PAIR_FAILURES if now - x < 3600]
        if len(_PAIR_FAILURES) >= 10:
            return jsonify({"ok": False, "error": "rate_limited"}), 429
        supplied = request.headers.get("X-Setup-Password", "")
        expected = os.getenv("DASHBOARD_PASSWORD", "").strip()
        if not expected or not hmac.compare_digest(supplied, expected):
            _PAIR_FAILURES.append(now)
            return jsonify({"ok": False, "error": "unauthorized"}), 401
    if not env_bool("ALPACA_PAPER", True):
        return jsonify({"ok": False, "error": "paper_only_required"}), 403
    if not request.is_json or request.content_length is None or request.content_length > 24576:
        return jsonify({"ok": False, "error": "json_required_or_too_large"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("token"), dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    try:
        RCLONE_BACKUP.connect(payload["token"])
    except Exception as exc:
        # Avoid echoing OAuth secrets, Graph payloads or tokens to the client.
        return jsonify({"ok": False, "error": str(exc) if isinstance(exc, OneDriveBackupError)
                        else "setup_failed"}), 400
    return jsonify({"ok": True, "status": RCLONE_BACKUP.status()})

@app.post("/api/google-drive/pair")
def google_drive_pair():
    # Browser session is not used here: explicit dashboard password and HTTPS
    # are required, and this route cannot change trading control state.
    if not request.is_secure:
        return jsonify({"ok": False, "error": "https_required"}), 403
    now = time.monotonic()
    with _PAIR_LOCK:
        _PAIR_FAILURES[:] = [x for x in _PAIR_FAILURES if now - x < 3600]
        if len(_PAIR_FAILURES) >= 10:
            return jsonify({"ok": False, "error": "rate_limited"}), 429
        supplied = request.headers.get("X-Setup-Password", "")
        expected = os.getenv("DASHBOARD_PASSWORD", "").strip()
        if not expected or not hmac.compare_digest(supplied, expected):
            _PAIR_FAILURES.append(now)
            return jsonify({"ok": False, "error": "unauthorized"}), 401
    if not env_bool("ALPACA_PAPER", True):
        return jsonify({"ok": False, "error": "paper_only_required"}), 403
    if not request.is_json:
        return jsonify({"ok": False, "error": "json_required"}), 400
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("token"), dict):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    try:
        GOOGLE_BACKUP.connect(
            payload["token"], payload.get("client_id"), payload.get("client_secret")
        )
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc) if isinstance(exc, GoogleDriveBackupError)
                        else "setup_failed"}), 400
    return jsonify({"ok": True, "status": GOOGLE_BACKUP.status()})

@app.get("/api/google-drive/status")
def google_drive_status():
    return jsonify(GOOGLE_BACKUP.status())


@app.get("/api/onedrive/status")
def onedrive_status():
    response = jsonify(report_storage_status())
    response.headers["Cache-Control"] = "no-store"
    return response


ENGINE_THREAD: threading.Thread | None = None
MARKET_DISCOVERY = None
ENGINE_LOCK = threading.Lock()
STOP_EVENT = threading.Event()


def env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in {"1", "true", "yes", "y", "on"}


def set_engine_status(state: str, note: str = "") -> None:
    st = safe_read_json(STATUS_PATH, {})
    if not isinstance(st, dict):
        st = {}
    st["engine_state"] = state
    st["alpaca_edge_v49"] = ALPACA_EDGE.health()
    if note:
        st["notes"] = note
    st["last_update"] = trading_bot.utc_now_iso()
    safe_write_json(STATUS_PATH, st)


def engine_target() -> None:
    try:
        trading_bot.main()
        st = safe_read_json(STATUS_PATH, {})
        if isinstance(st, dict) and st.get("engine_state") == "AUTH_ERROR":
            return
        set_engine_status("STOPPED", "Trading engine avsluttet; watchdog vurderer restart.")
    except Exception as e:
        msg = str(e)
        if "Mangler Alpaca keys" in msg or "Alpaca keys" in msg and "mangler" in msg.lower():
            set_engine_status(
                "AUTH_ERROR",
                "Mangler Alpaca-noekler. Paa Render: Environment -> Secret Files -> "
                "legg til tradingbot.env med ALPACA_KEY og ALPACA_SECRET, saa redeploy.",
            )
            return
        traceback.print_exc()
        set_engine_status("CRASHED", f"Engine crash: {e}")


def start_engine() -> None:
    global ENGINE_THREAD
    with ENGINE_LOCK:
        if ENGINE_THREAD and ENGINE_THREAD.is_alive():
            return
        ENGINE_THREAD = threading.Thread(target=engine_target, name="trading-engine", daemon=True)
        ENGINE_THREAD.start()


def watchdog() -> None:
    autorestart = env_bool("ENGINE_AUTORESTART", True)
    while not STOP_EVENT.wait(8):
        if not autorestart:
            continue
        st = safe_read_json(STATUS_PATH, {})
        if isinstance(st, dict) and st.get("engine_state") == "AUTH_ERROR":
            continue
        t = ENGINE_THREAD
        if t is None or not t.is_alive():
            set_engine_status("RESTARTING", "Watchdog restarter trading engine.")
            time.sleep(2)
            start_engine()


def memory_monitor() -> None:
    from memory_runtime import memory_snapshot
    from memory_maintenance import MemoryMaintenance
    import json
    maintenance = MemoryMaintenance(trading_bot.STATE_DIR)
    from trading_intelligence_v6 import supervise
    last_ai_review=0.0
    print('MEMORY_MAINTENANCE_SCHEDULE ' + json.dumps(maintenance.schedule(), sort_keys=True), flush=True)
    while not STOP_EVENT.wait(60):
        print('MEMORY_RUNTIME ' + json.dumps(memory_snapshot(), sort_keys=True), flush=True)
        try:
            event = maintenance.tick()
            if event:
                print('MEMORY_MAINTENANCE ' + json.dumps(event, sort_keys=True), flush=True)
        except Exception as exc:
            print('MEMORY_MAINTENANCE_ERROR ' + type(exc).__name__, flush=True)
        if time.monotonic()-last_ai_review>=600 or not last_ai_review:
            last_ai_review=time.monotonic()
            try:
                from resource_policy import disk_budget
                from storage_inventory import state_file_inventory,learning_sqlite_pages
                from archive_relay import relay_status
                from research_archive import inventory as research_archive_inventory
                print('RESEARCH_ARCHIVE_STATUS '+json.dumps(research_archive_inventory(trading_bot.STATE_DIR),sort_keys=True),flush=True)
                print('STATE_STORAGE_MEASUREMENT '+json.dumps({'budget':disk_budget(trading_bot.STATE_DIR,refresh=True),
                    'inventory':state_file_inventory(trading_bot.STATE_DIR),'sqlite':learning_sqlite_pages(trading_bot.STATE_DIR),
                    'archive':relay_status(trading_bot.STATE_DIR)},sort_keys=True),flush=True)
            except Exception as exc:
                print('STATE_STORAGE_MEASUREMENT_DEFERRED '+type(exc).__name__,flush=True)
            try:
                cfg=trading_bot.load_cfg()
                if cfg.paper is True and cfg.trading_base.rstrip('/')=='https://paper-api.alpaca.markets':
                    ai=supervise(trading_bot.STATE_DIR)
                    if ai:
                        print('TRADING_AI_V6_REVIEW '+json.dumps(ai,sort_keys=True),flush=True)
            except Exception as exc:
                print('TRADING_AI_V6_REVIEW_DEFERRED '+type(exc).__name__,flush=True)
        print("ALPACA_API_BUDGET "+json.dumps(ALPACA_EDGE.budget.summary(),sort_keys=True),flush=True)
        if MARKET_DISCOVERY is not None:
            try:
                summary = MARKET_DISCOVERY.status()
                print('MARKET_DISCOVERY_STATUS ' + json.dumps({key: summary.get(key) for key in (
                    'state', 'last_error', 'catalog_count', 'scanned_24h', 'eligible_count',
                    'selected_count', 'database_bytes', 'last_catalog_at', 'last_scan_at')}, sort_keys=True), flush=True)
            except Exception as exc:
                print('MARKET_DISCOVERY_STATUS_DEFERRED ' + type(exc).__name__, flush=True)


def start_market_discovery() -> None:
    """Install the optional PAPER researcher after persistent state is restored."""
    global MARKET_DISCOVERY
    try:
        from market_discovery import MarketDiscovery
        def api_factory():
            cfg = trading_bot.load_cfg()
            cfg.stock_feed = 'iex'
            return trading_bot.AlpacaRest(cfg)
        MARKET_DISCOVERY = MarketDiscovery(
            trading_bot.STATE_DIR, api_factory=api_factory,
            budget_provider=lambda: ALPACA_EDGE.budget.summary_for("https://data.alpaca.markets/v2/stocks/snapshots"),
            budget_reserver=ALPACA_EDGE.budget.try_before,
            budget_rate_limited=ALPACA_EDGE.budget.note_429,
            status_provider=lambda: safe_read_json(STATUS_PATH, {}),
            core_symbols_provider=lambda: trading_bot.symbol_universe(
                safe_read_json(trading_bot.CONTROL_PATH, {})),
            enabled_provider=lambda: safe_read_json(trading_bot.CONTROL_PATH, {}).get(
                'market_discovery_enabled', True) is True,
        )
        app.extensions['market_discovery'] = MARKET_DISCOVERY
        trading_bot.MARKET_DISCOVERY = MARKET_DISCOVERY
        MARKET_DISCOVERY.start()
        print('MARKET_DISCOVERY enabled=PAPER feed=IEX batch_limit=100 additional_analysis_limit=25', flush=True)
    except Exception as exc:
        # An optional researcher must not delay existing position protection.
        print('MARKET_DISCOVERY_START_DEFERRED ' + type(exc).__name__, flush=True)


def initialise_state() -> None:
    trading_bot.ensure_control_file()
    safe_start = env_bool("CLOUD_SAFE_START", True)
    marker = Path(trading_bot.STATE_DIR) / ".cloud_initialized"
    if safe_start and not marker.exists():
        patch_control({"armed": False, "paused": True, "kill": False})
        try:
            marker.write_text("initialized\n", encoding="utf-8")
        except Exception:
            pass
    if not Path(STATUS_PATH).exists():
        set_engine_status("STARTING", "Cloud service starter.")


def research_worker():
    from datetime import datetime, timedelta, timezone
    from paper_research import SYMBOLS, RESEARCH_BARS

    def backfill():
        cfg = trading_bot.load_cfg()
        if not cfg.paper or cfg.trading_base.rstrip('/') != 'https://paper-api.alpaca.markets':
            raise RuntimeError('PAPER_ONLY_BLOCK')
        # Read-only data methods; no order calls. One symbol per request group,
        # at most 14 days, no more than once daily via persistent attempt marker.
        api = trading_bot.AlpacaRest(cfg)
        end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        start = end - timedelta(days=14)
        out = {}
        for symbol in SYMBOLS:
            from render_usage_guard import read_usage
            policy = read_usage(os.path.join(trading_bot.STATE_DIR, 'render_usage.json')).get('policy')
            if policy not in {'NORMAL', 'WARN', 'UNMETERED'}:
                break
            out[symbol] = api.crypto_bars([symbol], '1Min', RESEARCH_BARS, start.isoformat(), end.isoformat()).get(symbol, [])
        return out

    app.extensions['paper_research_backfill'] = backfill
    while not STOP_EVENT.wait(30):
        try:
            if feature_flags.enabled(trading_bot.CONTROL_PATH, 'research_worker_enabled'):
                app.extensions['paper_research_tick']()
        except Exception as exc:
            print('PAPER_RESEARCH_SCHEDULER ' + type(exc).__name__, flush=True)
        if STOP_EVENT.wait(270):
            return


def legacy_research_recovery_worker():
    from legacy_research_recovery import run
    import json
    # Separate from trading and training; bounded retry only if recovery
    # admission or the logs service is temporarily unavailable.
    for delay in (5,300,900):
        if STOP_EVENT.wait(delay):
            return
        try:
            cfg=trading_bot.load_cfg()
            if cfg.paper is not True or cfg.trading_base.rstrip('/')!='https://paper-api.alpaca.markets':
                return
            result=run(trading_bot.STATE_DIR)
            print('LEGACY_RESEARCH_RECOVERY '+json.dumps(result,sort_keys=True),flush=True)
            if result['state'] in ('ALREADY_RECORDED','COMPLETE','PARTIAL'):
                return
        except Exception as exc:
            print('LEGACY_RESEARCH_RECOVERY_DEFERRED '+type(exc).__name__,flush=True)


def ai_training_scheduler():
    from ai_training_worker import tick
    import json
    last_reported=None
    trend_reported=None
    crypto_trend_reported=None
    crypto_exp_reported=None
    stock_trend_reported=None
    spy_shelf_reported=None
    snapshot_at=-1e9
    fix_reported=None
    fee_summary_at=-1e9
    while not STOP_EVENT.wait(15):
        try:
            cfg=trading_bot.load_cfg()
            if cfg.paper is True and cfg.trading_base.rstrip('/')=='https://paper-api.alpaca.markets':
                from v7_history_recovery import fetch_alpaca_window
                try:
                    from v7_forward_shadow import tick as shadow_tick
                    if feature_flags.enabled(trading_bot.CONTROL_PATH,'v7_shadow_enabled'):
                        shadow=shadow_tick(trading_bot.STATE_DIR,paper=True)
                    else:
                        shadow={'state':'PAUSED_BY_FLAG'}
                    print('TRADING_V7_FORWARD_SHADOW '+json.dumps(shadow,sort_keys=True),flush=True)
                except Exception as exc:
                    print('TRADING_V7_FORWARD_SHADOW_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Longer-horizon trend shadow: virtual results only, never orders.
                    import trend_shadow
                    trend=trend_shadow.tick(trading_bot.STATE_DIR,paper=True,
                                            fetch=trend_shadow.alpaca_daily_fetch(cfg))
                    if trend.get('state')!='NOT_DUE' or trend_reported is None:
                        print('TREND_SHADOW '+json.dumps(trend,sort_keys=True),flush=True)
                    trend_reported=trend.get('state')
                except Exception as exc:
                    print('TREND_SHADOW_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Crypto trend engine, Alpaca PAPER only, owner-approved limits:
                    # 20 % of equity in total, 7 % per coin, stop after 15 % loss.
                    import crypto_trend_paper
                    import trend_shadow
                    ct_api=trading_bot.AlpacaRest(cfg)
                    try:
                        ct=crypto_trend_paper.tick(trading_bot.STATE_DIR,paper=cfg.paper,
                            trading_base=cfg.trading_base,api=ct_api,
                            fetch=trend_shadow.alpaca_daily_fetch(cfg))
                    finally:
                        ct_api.s.close()
                    ct_sig=(ct.get('state'),tuple(ct.get('owned') or ()),ct.get('pending_orders'))
                    if ct.get('orders_sent') or ct_sig!=crypto_trend_reported:
                        print('CRYPTO_TREND_PAPER '+json.dumps(ct,sort_keys=True),flush=True)
                    crypto_trend_reported=ct_sig
                except Exception as exc:
                    print('CRYPTO_TREND_PAPER_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Crypto experiment sleeve (short trend, own rules and own log), PAPER only:
                    # 5 % of equity, 2 % per coin, inside the shared 20 % / 7 % crypto limits.
                    import crypto_experiment_paper
                    import trend_shadow
                    ce_api=trading_bot.AlpacaRest(cfg)
                    try:
                        ce=crypto_experiment_paper.tick(trading_bot.STATE_DIR,paper=cfg.paper,
                            trading_base=cfg.trading_base,api=ce_api,
                            fetch=trend_shadow.alpaca_daily_fetch(cfg))
                    finally:
                        ce_api.s.close()
                    ce_sig=(ce.get('state'),tuple(ce.get('owned') or ()),ce.get('pending_orders'))
                    if ce.get('orders_sent') or ce_sig!=crypto_exp_reported:
                        print('CRYPTO_EXPERIMENT_PAPER '+json.dumps(ce,sort_keys=True),flush=True)
                    crypto_exp_reported=ce_sig
                except Exception as exc:
                    print('CRYPTO_EXPERIMENT_PAPER_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Stock/ETF trend engine, Alpaca PAPER only, shared trend risk rules:
                    # 20 % of equity in total, 2 % per name, stop after 15 % loss.
                    import stock_trend_paper
                    import trend_shadow
                    stt_api=trading_bot.AlpacaRest(cfg)
                    try:
                        stt=stock_trend_paper.tick(trading_bot.STATE_DIR,paper=cfg.paper,
                            trading_base=cfg.trading_base,api=stt_api,
                            fetch=trend_shadow.alpaca_daily_fetch(cfg))
                    finally:
                        stt_api.s.close()
                    stt_sig=(stt.get('state'),tuple(stt.get('owned') or ()),stt.get('pending_orders'))
                    if stt.get('orders_sent') or stt_sig!=stock_trend_reported:
                        print('STOCK_TREND_PAPER '+json.dumps(stt,sort_keys=True),flush=True)
                    stock_trend_reported=stt_sig
                except Exception as exc:
                    print('STOCK_TREND_PAPER_ERROR '+type(exc).__name__,flush=True)
                try:
                    # S&P 500 shelf (owner decision 28 Dec 2026), Alpaca PAPER only: 20 % of the idle
                    # cash in SPY while SPY is above its 200-day average. Own cap and own stop.
                    import spy_shelf
                    import trend_shadow
                    ss_api=trading_bot.AlpacaRest(cfg)
                    try:
                        ss=spy_shelf.tick(trading_bot.STATE_DIR,paper=cfg.paper,
                            trading_base=cfg.trading_base,api=ss_api,
                            fetch=trend_shadow.alpaca_daily_fetch(cfg))
                    finally:
                        ss_api.s.close()
                    ss_sig=(ss.get('state'),ss.get('signal'),tuple(ss.get('owned') or ()),ss.get('pending_orders'))
                    if ss.get('orders_sent') or ss_sig!=spy_shelf_reported:
                        print('SPY_SHELF '+json.dumps(ss,sort_keys=True),flush=True)
                    spy_shelf_reported=ss_sig
                except Exception as exc:
                    print('SPY_SHELF_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Owner-approved one-off (13 Dec 2026): close the legacy -1 XLV short on PAPER.
                    import paper_position_fix
                    fx_api=trading_bot.AlpacaRest(cfg)
                    try:
                        fx=paper_position_fix.tick(trading_bot.STATE_DIR,fx_api,paper=cfg.paper,
                                                   trading_base=cfg.trading_base)
                    finally:
                        fx_api.s.close()
                    if fx!=fix_reported:
                        print('XLV_SHORT_FIX '+json.dumps(fx,sort_keys=True),flush=True)
                    fix_reported=fx
                except Exception as exc:
                    print('XLV_SHORT_FIX_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Move old learning snapshots to OneDrive (quiet hours only).
                    import learning_offload
                    lo=learning_offload.prepare(trading_bot.STATE_DIR)
                    if lo.get('state') not in ('NOT_DUE','PENDING','DEFERRED_EQUITY_SESSION'):
                        print('LEARNING_OFFLOAD '+json.dumps(lo,sort_keys=True),flush=True)
                except Exception as exc:
                    print('LEARNING_OFFLOAD_ERROR '+type(exc).__name__,flush=True)
                try:
                    # Read-only summary of what the dashboard shows, for log-based checks.
                    import status_snapshot
                    if time.monotonic()-snapshot_at>=status_snapshot.INTERVAL_SEC:
                        from memory_runtime import memory_snapshot
                        print(status_snapshot.line(trading_bot.STATE_DIR,memory=memory_snapshot()),flush=True)
                        snapshot_at=time.monotonic()
                    weekly=status_snapshot.weekly_line(trading_bot.STATE_DIR)
                    if weekly:
                        print(weekly,flush=True)
                    if time.monotonic()-fee_summary_at>=3600:
                        print(status_snapshot.fee_line(trading_bot.STATE_DIR),flush=True)
                        fee_summary_at=time.monotonic()
                        import traffic_meter
                        print(traffic_meter.line(),flush=True)
                except Exception as exc:
                    print('STATUS_SNAPSHOT_ERROR '+type(exc).__name__,flush=True)
                if not feature_flags.enabled(trading_bot.CONTROL_PATH,'ai_training_enabled'):
                    if last_reported!='PAUSED_BY_FLAG':
                        print('TRADING_AI_V6_TRAINING {"state": "PAUSED_BY_FLAG"}',flush=True)
                    last_reported='PAUSED_BY_FLAG'
                    if STOP_EVENT.wait(285):
                        return
                    continue
                event=tick(trading_bot.STATE_DIR,history_fetch=lambda feed,symbol,at,n:
                    fetch_alpaca_window(cfg,feed,symbol,at,n))
                signature=(event.get('state'),event.get('model_id'),event.get('next_due_epoch'),
                           (event.get('private_report_learning') or {}).get('state'))
                if event['state']!='CURRENT' or signature!=last_reported:
                    print('TRADING_AI_V6_TRAINING '+json.dumps(event,sort_keys=True),flush=True)
                last_reported=signature
        except Exception as exc:
            print('TRADING_AI_V6_TRAINING_ERROR '+type(exc).__name__,flush=True)
        if STOP_EVENT.wait(285):
            return


def half_hour_ai_trial():
    from ai_half_hour_trial import tick
    import json
    while not STOP_EVENT.wait(15):
        try:
            cfg=trading_bot.load_cfg()
            if cfg.paper is not True or cfg.trading_base.rstrip('/')!='https://paper-api.alpaca.markets':
                return
            if not feature_flags.enabled(trading_bot.CONTROL_PATH,'ai_pilot_trial_enabled'):
                if STOP_EVENT.wait(285):
                    return
                continue
            event=tick(trading_bot.STATE_DIR)
            if event['state'] in ('ALREADY_FINISHED','EXPIRED'):
                return
            print('AI_HALF_HOUR_TRIAL '+json.dumps(event,sort_keys=True),flush=True)
            if event['state'] in ('FINISHED','STOPPED_SAFETY','INVALID_PRESERVED'):
                return
        except Exception as exc:
            print('AI_HALF_HOUR_TRIAL_ERROR '+type(exc).__name__,flush=True)
            return


def main() -> None:
    from state_storage import StateBackup

    # Restore all evidence databases before Edge V4.9 opens its SQLite recorder.
    backup = StateBackup(trading_bot.STATE_DIR)
    backup.restore()
    # Offline maintenance must finish before any Edge/engine/backup writer opens
    # the legacy database. Archives preserve every moved snapshot in full.
    from storage_maintenance import archive_legacy_edge_snapshots
    archive_legacy_edge_snapshots(trading_bot.STATE_DIR)
    from resource_policy import disk_budget
    from storage_inventory import state_file_inventory
    print('STATE_FILE_INVENTORY ' + __import__('json').dumps(
        state_file_inventory(trading_bot.STATE_DIR), sort_keys=True), flush=True)
    print('STATE_STORAGE_BUDGET ' + __import__('json').dumps(
        disk_budget(trading_bot.STATE_DIR, refresh=True), sort_keys=True), flush=True)
    from storage_inventory import learning_sqlite_pages
    print('LEARNING_SQLITE_PAGES ' + __import__('json').dumps(
        learning_sqlite_pages(trading_bot.STATE_DIR), sort_keys=True), flush=True)
    print('ONEDRIVE_STORAGE_STATUS ' + __import__('json').dumps({
        'destination': RCLONE_BACKUP.folder,
        'rclone_drive_configured': bool(RCLONE_BACKUP.drive_id),
        'rclone_binary_ready': bool(RCLONE_BACKUP.binary),
        'rclone_connected': RCLONE_BACKUP.connected(),
        'graph_configured': ONEDRIVE_BACKUP.configured(),
        'graph_connected': ONEDRIVE_BACKUP.connected(),
    }, sort_keys=True), flush=True)
    initialise_state()
    ALPACA_EDGE.start()
    RENDER_USAGE_GUARD.start()
    SAXO_SIM.start()
    start_engine()
    start_market_discovery()
    threading.Thread(target=legacy_research_recovery_worker,name="legacy-paper-recovery",daemon=True).start()
    threading.Thread(target=half_hour_ai_trial, name="paper-ai-half-hour-trial", daemon=True).start()
    threading.Thread(target=ai_training_scheduler, name="paper-ai-training", daemon=True).start()
    threading.Thread(target=research_worker, name="paper-research-scheduler", daemon=True).start()
    backup.start()
    # OneDrive pairing does not start a second archival worker. Preserve
    # the existing encrypted GitHub relay and every local historical copy.
    RCLONE_BACKUP.start()
    GOOGLE_BACKUP.start()
    threading.Thread(target=watchdog, name="engine-watchdog", daemon=True).start()
    threading.Thread(target=memory_monitor, name="memory-monitor", daemon=True).start()
    host = "0.0.0.0"
    port = int(os.getenv("PORT", "10000"))
    print(f"Tradingbot remote dashboard listening on {host}:{port}")
    serve(app, host=host, port=port, threads=8, channel_timeout=30)


if __name__ == "__main__":
    main()

