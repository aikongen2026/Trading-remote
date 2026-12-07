"""Authenticated on-demand PAPER research. Local data only, bounded work/cache."""
from __future__ import annotations

import json
import os
import sqlite3
import statistics
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from paper_research import SYMBOLS, RESEARCH_BARS, comparison, load_candles, load_long_history, save_long_history, clean_bars
from research_calibration import calibration_review
from decision_evidence import decision_evidence_review
from trading_intelligence_v6 import read_json as read_ai_json, SUPERVISOR, MODEL_FILE, read_current_model
from resource_policy import disk_budget, small_research_allowed


def realized_review(state_dir, now=None):
    """Separate exact bot attribution from manual/unknown matched FIFO legs.

    Uses broker-recorded activities; never fabricates fills from signals.
    A missing fee record is not proof of zero fees.
    """
    root = Path(state_dir)
    path = root / 'broker_history.sqlite'
    out = {'days': 7, 'available': False, 'bot_closed_legs': 0, 'bot_gross_usd': 0,
           'manual_or_unattributed_closed_legs': 0, 'manual_or_unattributed_gross_usd': 0,
           'recorded_usd_fee_cashflow': 0, 'non_usd_fee_rows': 0,
           'bot_net_usd': None, 'fee_status': 'not_verified',
           'note': 'Matched FIFO legs, gross before fees. Unmatched exits and missing fees are not assumed zero.'}
    if not path.exists():
        return out
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=7)
    try:
        from trade_export import _trade_ledger, _parse_ts
        with closing(sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=2)) as db:
            payloads = db.execute('SELECT payload FROM activities LIMIT 50001').fetchall()
        if len(payloads) > 50000:
            return {**out, 'error': 'archive_sample_limit'}
        activities = [json.loads(r[0]) for r in payloads]
        fills = [a for a in activities if str(a.get('activity_type')).upper() == 'FILL']
        bot_orders = set()
        learning = root / 'learning_v3.sqlite'
        if learning.exists():
            with closing(sqlite3.connect('file:' + learning.as_posix() + '?mode=ro', uri=True, timeout=2)) as db:
                entries = db.execute("SELECT order_id, client_order_id FROM decisions WHERE event_type='ENTRY' AND action LIKE 'BUY%' ORDER BY id DESC LIMIT 10000").fetchall()
            bot_orders.update(str(r[0]) for r in entries if r[0])
            cids = {r[1] for r in entries if r[1]}
            with closing(sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=2)) as db:
                orders = [json.loads(r[0]) for r in db.execute('SELECT payload FROM orders LIMIT 50000')]
            bot_orders.update(str(o['id']) for o in orders if o.get('id') and o.get('client_order_id') in cids)
        trades = [t for t in _trade_ledger(fills) if _parse_ts(t['exit_time']) and since <= _parse_ts(t['exit_time']) <= now]
        for t in trades:
            bot = t['entry_order_id'] in bot_orders
            prefix = 'bot' if bot else 'manual_or_unattributed'
            out[prefix + '_closed_legs'] += 1
            out[prefix + '_gross_usd'] += t['gross_pnl_usd']
        for a in activities:
            stamp = _parse_ts(a.get('transaction_time') or a.get('created_at') or a.get('date'))
            if str(a.get('activity_type')).upper() not in {'FEE', 'CFEE'} or not stamp or not since <= stamp <= now:
                continue
            if a.get('qty') is not None or str(a.get('currency') or 'USD').upper() != 'USD':
                out['non_usd_fee_rows'] += 1
            else:
                out['recorded_usd_fee_cashflow'] += float(a.get('net_amount') or 0)
        out['bot_gross_usd'] = round(out['bot_gross_usd'], 4)
        out['manual_or_unattributed_gross_usd'] = round(out['manual_or_unattributed_gross_usd'], 4)
        out['available'] = True
    except (sqlite3.Error, ValueError, KeyError, TypeError):
        out['error'] = 'archive_unavailable'
    return out


def edge_diagnostics(state_dir, days=7):
    path = Path(state_dir) / 'learning_v3.sqlite'
    out = {'days': days, 'recorded_decisions': 0, 'crypto_observations': 0,
           'crypto_positive_net_ev': 0, 'stale_quotes': 0, 'stale_bars': 0,
           'render_blocked_candidates': 0, 'sample_limited': False,
           'probability_note': 'P(up) is not a validated probability of target before stop.'}
    if not path.exists():
        return out
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        with closing(sqlite3.connect('file:' + path.as_posix() + '?mode=ro', uri=True, timeout=2)) as db:
            rows = db.execute('SELECT market,action,expected_value_bps,estimated_cost_bps,quote_age_sec FROM decisions WHERE ts>=? ORDER BY id DESC LIMIT 10000', (since,)).fetchall()
        out['recorded_decisions'] = len(rows)
        out['sample_limited'] = len(rows) == 10000
        crypto = [r for r in rows if r[0] == 'CRYPTO' and r[2] is not None]
        out['crypto_observations'] = len(crypto)
        out['crypto_positive_net_ev'] = sum(float(r[2]) > 0 for r in crypto)
        out['stale_quotes'] = sum(str(r[1]).startswith('QUOTE_STALE') for r in rows)
        out['stale_bars'] = sum(r[1] == 'WAIT_FRESH_BARS' for r in rows)
        out['render_blocked_candidates'] = sum(r[1] == 'RENDER_USAGE_GUARD' for r in rows)
        if crypto:
            out['best_crypto_net_ev_bps'] = round(max(float(r[2]) for r in crypto), 2)
            costs = [float(r[3]) for r in crypto if r[3] is not None]
            out['median_crypto_cost_bps'] = round(statistics.median(costs), 2) if costs else None
    except (sqlite3.Error, ValueError, TypeError):
        out['error'] = 'journal_unavailable'
    return out


def register_research(app, state_dir, read_json, same_origin):
    from flask import jsonify, request
    root = Path(state_dir)
    lock = threading.Lock()
    state = {'busy': False, 'last_started': 0, 'error': ''}
    review_cache = {'at': 0, 'data': {}}
    cache_path = root / 'paper_research_results.json'

    def is_paper():
        return os.getenv('ALPACA_PAPER', 'true').strip().lower() in {'true', '1', 'yes', 'on'}

    def read_results():
        saved = read_json(cache_path, {})
        return saved if isinstance(saved, dict) else {}

    def run():
        from memory_runtime import HEAVY_WORK_LOCK, export_memory_status
        acquired = HEAVY_WORK_LOCK.acquire(blocking=False)
        if not acquired:
            with lock:
                state.update(busy=False, last_started=0,
                             error='heavy_work_in_progress')
            return
        try:
            try:
                memory = export_memory_status(reserve_mb=128)
            except Exception:
                memory = {'allowed': False, 'error': 'MEMORY_STATUS_UNAVAILABLE'}
            if not memory['allowed']:
                with lock:
                    state.update(last_started=0, error=memory['error'])
                return
            if not is_paper():
                raise ValueError('paper_only_required')
            storage = disk_budget(root, refresh=True)
            if not small_research_allowed(storage):
                with lock:
                    state.update(last_started=0, error='storage_budget')
                return
            full_history = storage.get('telemetry_allowed') is True
            candles = load_candles(root)
            history = load_long_history(root)
            control = read_json(root / 'control.json', {})
            status = read_json(root / 'status.json', {})
            # Bounded backfill only when authenticated PAPER is running and
            # resource budgets allow it. Persist attempt before network calls.
            backfill = app.extensions.get('paper_research_backfill')
            usage = read_json(root / 'render_usage.json', {})
            policy = str(usage.get('policy') or 'UNKNOWN').upper()
            marker = root / 'paper_research_backfill_attempt.json'
            previous = read_json(marker, {})
            needs_history = any(len(history.get(s, [])) < RESEARCH_BARS - 720 for s in SYMBOLS)
            if (full_history and backfill and needs_history and status.get('paper') is True and status.get('auth_ok') is True
                    and policy in {'NORMAL', 'WARN', 'UNMETERED'} and disk_budget(root)['remaining_mb'] > 64
                    and time.time() - float(previous.get('at', 0)) >= 86400):
                marker.write_text(json.dumps({'at': time.time()}), encoding='utf-8')
                try:
                    received = backfill()
                    from research_archive import archive_bars
                    archive_bars(root,received,'crypto_rest_backfill')
                    for symbol in SYMBOLS:
                        history[symbol] = clean_bars(history.get(symbol, []) + received.get(symbol, []), limit=RESEARCH_BARS)
                except Exception as exc:
                    print('PAPER_RESEARCH_BACKFILL degraded=' + type(exc).__name__, flush=True)
            for symbol in SYMBOLS:
                history[symbol] = clean_bars(history.get(symbol, []) + candles.get(symbol, []), limit=RESEARCH_BARS)
            history_persisted = False
            if full_history and disk_budget(root, refresh=True).get('telemetry_allowed') is True:
                save_long_history(root, history)
                history_persisted = True
            candles = history
            symbols = status.get('symbols') or {}
            reports = {}
            for symbol in SYMBOLS:
                if not export_memory_status(reserve_mb=128)['allowed']:
                    raise RuntimeError('research_memory_pressure')
                spread = (symbols.get(symbol) or {}).get('debug', {}).get('spread_bps')
                # A missing spread is an explicit assumption, not zero cost.
                spread = max(10, float(spread)) if spread is not None else 10
                reports[symbol] = comparison(candles.get(symbol, []),
                    fee_bps=max(0, float(control.get('crypto_taker_fee_bps', 25))),
                    spread_bps=spread,
                    slippage_bps=max(0, float(control.get('crypto_slippage_bps', 4))))
                reports[symbol]['spread_assumption_bps'] = spread
            evidence = decision_evidence_review(root,history=candles,
                memory_ok=lambda:export_memory_status(reserve_mb=128)['allowed'])
            from crypto_archive_evidence import history_report_from_archive
            archive_history=history_report_from_archive(root,time.time(),
                memory_ok=lambda:export_memory_status(reserve_mb=128)['allowed'])
            from adaptive_v7 import report as adaptive_report
            adaptive=adaptive_report(root,time.time(),
                may_archive=disk_budget(root,refresh=True).get('telemetry_allowed') is True,
                memory_ok=lambda:export_memory_status(reserve_mb=128)['allowed'])
            data = {'paper': True, 'mode': 'RESEARCH_ONLY', 'auto_promotion': False,
                    'adaptive_v7':adaptive,
                    'independent_market_archive':archive_history,
                    'decision_evidence': evidence,
                    'updated_at': datetime.now(timezone.utc).isoformat(), 'symbols': reports,
                    'storage_mode': 'full_history' if history_persisted else 'bounded_existing_history',
                    'history_persisted': history_persisted,
                    'edge_diagnostics': edge_diagnostics(root), 'calibration_review': calibration_review(root),
                    'storage_budget': disk_budget(root, refresh=True)}
            raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
            if len(raw.encode()) > 256 * 1024 and 'recorded_stock_plan_paths' in evidence:
                evidence['recorded_stock_plan_paths']={'state':'REPORT_SIZE_DEFERRED','order_authority':False,'auto_promotion':False}
                raw=json.dumps(data,ensure_ascii=False,separators=(',', ':'),allow_nan=False)
            if len(raw.encode()) > 256 * 1024:
                data['adaptive_v7']={'state':'REPORT_SIZE_DEFERRED','order_authority':False,'auto_promotion':False}
                raw=json.dumps(data,ensure_ascii=False,separators=(',', ':'),allow_nan=False)
            if len(raw.encode()) > 256 * 1024 and 'recorded_plan_paths' in evidence:
                # The optional report must not prevent the original research
                # or model archive from being published within its bound.
                evidence['recorded_plan_paths']={'state':'REPORT_SIZE_DEFERRED','order_authority':False,'auto_promotion':False}
                raw=json.dumps(data,ensure_ascii=False,separators=(',', ':'),allow_nan=False)
            if len(raw.encode()) > 256 * 1024:
                raise ValueError('research_result_budget')
            if not small_research_allowed(disk_budget(root, refresh=True)):
                with lock:
                    state.update(last_started=0, error='storage_budget')
                return
            # Preserve the previous report before replacing the display cache.
            if disk_budget(root,refresh=True).get('telemetry_allowed') is True:
                from research_archive import archive_json
                archive_json(root,'research_report',cache_path.name,data)
            elif cache_path.exists():
                with lock:
                    state.update(last_started=0,error='research_archive_budget')
                return
            tmp = cache_path.with_suffix('.tmp')
            try:
                tmp.write_text(raw, encoding='utf-8')
                os.replace(tmp, cache_path)
            finally:
                tmp.unlink(missing_ok=True)
            state['error'] = ''
            print('PAPER_ARCHIVE_EVIDENCE '+json.dumps({k:archive_history.get(k) for k in
                ('state','source','requested_days','span_days','coverage_days','common_slots',
                 'dataset_sha256','validation_passed','error_type')},sort_keys=True),flush=True)
            print('TRADING_V7_EVIDENCE '+json.dumps({k:adaptive.get(k) for k in
                ('version','state','evidence','periods_utc','validation_passed','test_passed',
                 'activation_ready','order_authority','error_type')},sort_keys=True),flush=True)
            pre=(data.get('adaptive_v7') or {}).get('preliminary')
            if pre is not None:
                print('TRADING_V7_PRELIMINARY_FIT '+json.dumps({k:pre.get(k) for k in
                    ('state','asof','windows','pretrial_windows','eligible_measured','rejected_measured',
                     'invalid_records','order_authority','auto_promotion')},sort_keys=True),flush=True)
            print('PAPER_RESEARCH_STORAGE_MODE ' + data['storage_mode'], flush=True)
            print('PAPER_DECISION_EVIDENCE ' + json.dumps({
                'state':evidence.get('state'), 'recorded_rows':evidence.get('recorded_rows'),
                'error':evidence.get('error'), 'sample_read_complete':evidence.get('sample_read_complete'),
                'sample_capped':evidence.get('sample_capped'), 'markets':evidence.get('markets',{}),
                'barrier_ceiling':evidence.get('barrier_ceiling',{})
            },sort_keys=True),flush=True)
            paths=evidence.get('recorded_plan_paths') or {}
            print('PAPER_RECORDED_PLAN_PATHS '+json.dumps({k:paths.get(k) for k in
                ('state','opportunities','coverage','variants','by_cohort','paired_opportunities','paired_delta_bps','empirical','journal_sample_complete')},sort_keys=True),flush=True)
            stock_paths=evidence.get('recorded_stock_plan_paths') or {}
            print('TRADING_V7_STOCK_PATHS '+json.dumps({k:stock_paths.get(k) for k in
                ('state','market','feed','opportunities','coverage','variants','by_cohort','paired_opportunities','paired_delta_bps','empirical','journal_sample_complete','order_authority')},sort_keys=True),flush=True)
            print('PAPER_RESEARCH_COMPLETE ' + json.dumps({s: {'bars': reports[s]['bars'], 'selection': reports[s]['selection']['state']} for s in SYMBOLS}), flush=True)
        except Exception as exc:
            state['error'] = type(exc).__name__
            print('PAPER_RESEARCH_ERROR ' + type(exc).__name__, flush=True)
        finally:
            HEAVY_WORK_LOCK.release()
            with lock:
                state['busy'] = False

    @app.get('/api/research')
    def research_status():
        if not is_paper():
            return jsonify({'error': 'paper_only_required'}), 403
        if time.monotonic() - review_cache['at'] > 60:
            review_cache.update(at=time.monotonic(), data=realized_review(root))
        results=read_results()
        ai=read_current_model(root)
        if ai:
            results['trading_ai_v6']=ai
            results.pop('ai_error',None)
        engine_status=read_ai_json(root/'status.json',2*1024*1024)
        return jsonify({'paper': True, 'busy': state['busy'], 'error': state['error'],
                        'independent_market_learning':engine_status.get('independent_market_learning') or {},
                        'results': results, 'realized_review': review_cache['data'],
                        'ai_supervisor':read_ai_json(root/SUPERVISOR,32*1024),
                        'paper_ai_stock_pilot':(engine_status.get('paper_ai_stock_pilot') or {}),
                        'storage_measurement':disk_budget(root,refresh=True),
                        'archive_relay':__import__('archive_relay').relay_status(root),
                        'half_hour_trial': __import__('ai_half_hour_trial').report(trial) if (trial:=read_ai_json(root/'ai_half_hour_trial_20261204.json',64*1024)) and 'portfolios' in trial else {}})

    @app.post('/api/research/run')
    def research_run():
        if not is_paper():
            return jsonify({'error': 'paper_only_required'}), 403
        if not same_origin():
            return jsonify({'error': 'same_origin_required'}), 403
        if not request.is_json:
            return jsonify({'error': 'json_required'}), 400
        with lock:
            if state['busy']:
                return jsonify({'paper': True, 'busy': True}), 202
            if state['last_started'] and time.monotonic() - state['last_started'] < 900:
                return jsonify({'error': 'research_cooldown', 'retry_after_sec': 900}), 429
            if not small_research_allowed(disk_budget(root)):
                return jsonify({'error': 'storage_budget'}), 429
            state.update(busy=True, last_started=time.monotonic())
        threading.Thread(target=run, name='paper-research', daemon=True).start()
        return jsonify({'paper': True, 'busy': True}), 202


    def automatic_tick():
        # Runs only in cloud worker; never starts automatically from a request/import.
        if not is_paper() or not small_research_allowed(disk_budget(root)):
            return False
        status = read_json(root / 'status.json', {})
        usage = read_json(root / 'render_usage.json', {})
        if status.get('paper') is not True or status.get('auth_ok') is not True:
            return False
        if str(usage.get('policy') or 'UNKNOWN').upper() not in {'NORMAL', 'WARN', 'UNMETERED'}:
            return False
        with lock:
            if state['busy'] or state['last_started'] and time.monotonic() - state['last_started'] < 6*3600:
                return False
            state.update(busy=True, last_started=time.monotonic())
        threading.Thread(target=run, name='paper-research-auto', daemon=True).start()
        return True

    app.extensions['paper_research_tick'] = automatic_tick
