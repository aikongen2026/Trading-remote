"""Real SQLite and HTTP regressions for read-only bounded PAPER charts."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, jsonify, session

import market_chart as chart

NOW = datetime(2026, 12, 2, 18, 30, tzinfo=UTC).timestamp()


def bars(count=600, step=60):
    return [{"t": chart.iso(NOW - (count - i) * step), "o": 100, "h": 102,
             "l": 99, "c": 101 + i / 10000, "v": i + 1} for i in range(count)]


class ChartTests(unittest.TestCase):
    def setUp(self):
        self.clock = patch.object(chart.time, "time", return_value=NOW)
        self.wall_time = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.status = {"paper": True, "last_update": chart.iso(NOW), "stock_session": "REGULAR",
                       "broker_history": {"sync_complete": True, "last_sync_utc": chart.iso(NOW - 60)},
                       "trade_activity": {"broker_fresh": True}, "symbols": {"AAPL": {
                           "market": "STOCK", "pos_qty": 2, "avg_entry": 100,
                           "pnl": {"open_state": "OK", "open_asof": chart.iso(NOW - 2),
                                   "unrealized_usd": 2, "unrealized_pct": .01}}}}
        self.write("status.json", self.status)
        self.api = SimpleNamespace(cfg=SimpleNamespace(paper=True, trading_base="https://paper-api.alpaca.markets", stock_feed="iex"))
        self.api._req = Mock(return_value={"bars": {"AAPL": list(reversed(bars()))}, "next_page_token": "must_not_follow"})
        self.factory = Mock(return_value=self.api)
        self.app = Flask(__name__)
        self.app.secret_key = "synthetic-test-session"

        @self.app.before_request
        def existing_auth_guard():
            if not session.get("auth"):
                return jsonify(ok=False, error="login_required"), 401

        self.service = chart.register_market_chart(self.app, self.root, self.read, self.factory)
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["auth"] = True
        self.memory = patch.object(chart, "export_memory_status", return_value={"allowed": True})
        self.memory.start()
        self.addCleanup(self.memory.stop)

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value))

    @staticmethod
    def read(path, default):
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return default

    def get(self, symbol="AAPL", interval="1m"):
        return self.client.get("/api/market-chart", query_string={"symbol": symbol, "interval": interval})

    def activity_db(self, rows):
        with closing(sqlite3.connect(self.root / "broker_history.sqlite")) as db, db:
            db.execute("CREATE TABLE activities(id TEXT,payload TEXT)")
            db.execute("CREATE TABLE trade_events(id TEXT,ts TEXT,payload TEXT)")
            db.executemany("INSERT INTO activities VALUES(?,?)", [(str(i), json.dumps(row)) for i, row in enumerate(rows)])

    def test_single_native_page_is_bounded_ordered_canonical_and_read_only(self):
        raw = list(reversed(bars(700)))
        raw.insert(1, dict(raw[0]))
        raw[3] = {**raw[3], "v": float("nan")}
        self.api._req.return_value["bars"]["AAPL"] = raw
        result = self.get()
        self.assertEqual(result.status_code, 200)
        data = result.json
        self.assertLessEqual(len(data["candles"]), 600)
        times = [row["time"] for row in data["candles"]]
        self.assertEqual(times, sorted(set(times)))
        self.assertGreater(data["coverage"]["invalid_bars"], 0)
        self.assertFalse(data["coverage"]["history_complete"])
        self.assertEqual(data["source"]["id"], "alpaca_iex")
        self.assertEqual(self.api._req.call_count, 1)
        args, kwargs = self.api._req.call_args
        self.assertEqual(args[0], "GET")
        self.assertEqual(kwargs["params"]["sort"], "desc")
        self.assertEqual(kwargs["params"]["limit"], 600)
        self.assertNotIn("page_token", kwargs["params"])
        self.assertEqual(kwargs["timeout"], (2, 5))
        self.assertEqual(self.api._chart_budget_reserve, 10)
        self.assertFalse((self.root / "broker_history.sqlite").exists())
        self.assertFalse(data["coverage"]["marker_history_available"])

    def test_cache_reuses_client_limits_lru_and_rechecks_position_freshness(self):
        self.get()
        first = self.api._req.call_count
        cached = self.get().json
        self.assertTrue(cached["cached"])
        self.assertEqual(self.api._req.call_count, first)
        with patch.object(chart.time, "time", return_value=NOW + 20):
            aged = self.get().json
        self.assertEqual(aged["position"]["state"], "STALE")
        self.assertIsNone(aged["position"]["qty"])
        self.assertEqual(aged["levels"], [])
        for symbol in ["MSFT", "META", "AMD", "KO", "NVDA", "TSLA", "GOOG"]:
            self.service.last_api_attempt = -float("inf")
            self.api._req.return_value = {"bars": {symbol: bars(3)}}
            self.assertEqual(self.get(symbol).status_code, 200)
        self.assertEqual(len(self.service.cache), 6)
        self.assertEqual(self.factory.call_count, 1)

    def test_auth_head_invalid_input_and_live_mode_never_fetch(self):
        with self.client.session_transaction() as sess:
            sess.clear()
        self.assertEqual(self.get().status_code, 401)
        with self.client.session_transaction() as sess:
            sess["auth"] = True
        self.assertEqual(self.client.head("/api/market-chart?symbol=AAPL").status_code, 405)
        for symbol, interval in [("../../secret", "1m"), ("AAPL'", "1m"), ("A" * 30, "1m"), ("AAPL", "2m")]:
            self.assertEqual(self.get(symbol, interval).status_code, 400)
        self.status["paper"] = False
        self.write("status.json", self.status)
        self.assertEqual(self.get().status_code, 403)
        self.api._req.assert_not_called()

    def test_no_live_provider_endpoint_can_escape_paper_guard(self):
        self.api.cfg.paper = False
        self.api.cfg.trading_base = "https://api.alpaca.markets"
        self.assertEqual(self.get().status_code, 403)
        self.api._req.assert_not_called()

    def test_memory_and_collection_admission_recover_without_source_work(self):
        with patch.object(chart, "export_memory_status", return_value={"allowed": False}):
            self.assertEqual(self.get().json["error"], "chart_memory_pressure")
        self.assertFalse(self.service.collection_lock.locked())
        self.service.collection_lock.acquire()
        try:
            self.assertEqual(self.get().json["error"], "chart_busy")
        finally:
            self.service.collection_lock.release()
        self.api._req.assert_not_called()
        self.assertEqual(self.get().status_code, 200)

    def test_failed_fetch_is_scrubbed_and_throttles_different_symbols(self):
        self.api._req.side_effect = RuntimeError("secret /private/path must never reach browser")
        first = self.get()
        second = self.get("MSFT")
        self.assertEqual(first.status_code, 503)
        self.assertEqual(first.json["error"], "market_data_unavailable")
        self.assertNotIn("secret", first.get_data(as_text=True))
        self.assertEqual(second.json["error"], "chart_refresh_limited")
        self.assertEqual(self.api._req.call_count, 1)
        self.assertFalse(self.service.collection_lock.locked())

    def test_native_aggregation_requested_for_long_intervals_and_crypto(self):
        for symbol, interval, timeframe, endpoint in [("AAPL", "1d", "1Day", "/v2/stocks/bars"),
                                                     ("BTCUSD", "1h", "1Hour", "/v1beta3/crypto/us/bars")]:
            self.service.last_api_attempt = -float("inf")
            canonical = "BTC/USD" if symbol == "BTCUSD" else symbol
            self.api._req.return_value = {"bars": {canonical: bars(5, chart.INTERVALS[interval][1])}}
            self.assertEqual(self.get(symbol, interval).status_code, 200)
            args, kwargs = self.api._req.call_args
            self.assertTrue(args[1].endswith(endpoint))
            self.assertEqual(kwargs["params"]["timeframe"], timeframe)
            self.assertEqual(kwargs["params"]["symbols"], canonical)

    def test_fresh_existing_minute_cache_needs_no_network(self):
        self.service.live_bars_provider = lambda symbol: {"bars": bars(180), "source": "existing_alpaca_stream"}
        data = self.get().json
        self.assertEqual(len(data["candles"]), 180)
        self.assertFalse(data["source"]["fallback"])
        self.api._req.assert_not_called()

    def test_busy_budget_renders_default_five_minute_chart_from_bot_cache(self):
        self.service.live_bars_provider = lambda symbol: {
            "bars": bars(180), "source": "alpaca_iex_bot_cache", "interval": "1m", "feed": "iex"}
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        with patch.dict(chart.os.environ, {"RENDER": "true"}):
            result = self.get(interval="5m")
        self.assertEqual(result.status_code, 200)
        data = result.json
        self.assertEqual(len(data["candles"]), 36)
        self.assertEqual(data["candles"][-1]["time"], NOW - 300)
        self.assertEqual(data["candles"][-1]["volume"], sum(range(176, 181)))
        self.assertEqual(data["source"]["id"], "alpaca_iex_bot_cache")
        self.assertEqual(data["source"]["feed"], "iex")
        self.assertEqual(data["coverage"]["local_price_bars"], 36)
        self.assertFalse(data["coverage"]["history_complete"])
        self.assertIn("chart_api_budget", data["warnings"])
        self.assertIn("local_chart_aggregated", data["warnings"])
        self.assertIn("local_chart_partial_history", data["warnings"])
        self.factory.assert_not_called()
        self.api._req.assert_not_called()

    def test_local_aggregation_omits_partial_missing_and_forming_windows(self):
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        raw = bars(29)  # First 5m window starts before available observations.
        del raw[5]  # A second window has a missing minute; never fill it in.
        raw.append({**raw[-1], "t": chart.iso(NOW), "h": 9999})  # Forming minute.
        self.service.live_bars_provider = lambda symbol: {"bars": raw, "interval": "1m", "feed": "iex"}
        data = self.get(interval="5m").json
        self.assertEqual(len(data["candles"]), 4)
        self.assertEqual(data["candles"][0]["time"], NOW - 1200)
        self.assertEqual(data["candles"][-1]["time"], NOW - 300)
        self.assertEqual(max(row["high"] for row in data["candles"]), 102)
        self.assertIn("local_chart_gaps", data["warnings"])
        self.api._req.assert_not_called()

    def test_local_timeframe_provenance_cannot_be_assumed_or_turned_into_a_day(self):
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        for supplied_interval, requested_interval in [("5m", "5m"), ("unknown", "1m"), ("1m", "1d")]:
            self.service.live_bars_provider = lambda symbol: {"bars": bars(180), "interval": supplied_interval, "feed": "iex"}
            result = self.get(interval=requested_interval)
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json["error"], "chart_api_budget")
            self.assertEqual(result.json["retry_after_sec"], 15)
            self.assertEqual(result.headers["Retry-After"], "15")
        self.api._req.assert_not_called()

    def test_sparse_iex_history_offers_explicit_minute_view_without_fake_aggregates(self):
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        raw = bars(160, 120)  # Genuine minutes with no eligible trade in between.
        provider = Mock(return_value={"bars": raw, "interval": "1m", "feed": "iex"})
        self.service.live_bars_provider = provider
        for interval in ("5m", "15m", "1h", "1d"):
            result = self.get(interval=interval)
            self.assertEqual(result.status_code, 503)
            self.assertEqual(result.json["available_interval"], "1m")
            self.assertEqual(result.json["available_intervals"], ["1m"])
            self.assertEqual(result.json["available_bars"], 160)
            self.assertNotIn("candles", result.json)
        self.assertEqual(provider.call_count, 4)  # One bounded snapshot per request.
        minute = self.get(interval="1m")
        self.assertEqual(minute.status_code, 200)
        self.assertEqual(minute.json["interval"], "1m")
        self.assertEqual(len(minute.json["candles"]), 160)
        self.assertEqual(minute.json["candles"][1]["time"] - minute.json["candles"][0]["time"], 120)
        self.factory.assert_not_called()

    def test_unknown_cache_provenance_does_not_offer_minute_fallback(self):
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        self.service.live_bars_provider = lambda symbol: {"bars": bars(160), "interval": "unknown", "feed": "iex"}
        result = self.get(interval="5m")
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("available_interval", result.json)
        self.assertNotIn("available_bars", result.json)

    def test_short_local_history_does_not_prevent_deeper_native_history_when_available(self):
        self.service.live_bars_provider = lambda symbol: {"bars": bars(120), "interval": "1m", "feed": "iex"}
        self.api._req.return_value = {"bars": {"AAPL": bars(600, 300)}}
        data = self.get(interval="5m").json
        self.assertEqual(len(data["candles"]), 600)
        self.assertFalse(data["source"]["local"])
        self.assertNotIn("local_chart_partial_history", data["warnings"])
        self.api._req.assert_called_once()

    def test_existing_native_history_keeps_depth_and_extends_with_same_feed_local_bars(self):
        self.api._req.return_value = {"bars": {"AAPL": bars(100, 300)}}
        first = self.get(interval="5m").json
        key = ("AAPL", "5m")
        original = self.service.cache[key]
        self.service.cache[key] = (original[0] - 31, original[1])
        self.wall_time.return_value = NOW + 300
        new_minutes = [{**row, "t": chart.iso(chart.stamp(row["t"]) + 300)} for row in bars(120)]
        self.service.live_bars_provider = lambda symbol: {"bars": new_minutes, "interval": "1m", "feed": "iex"}
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        self.service.last_api_attempt = -float("inf")
        data = self.get(interval="5m").json
        self.assertEqual(len(data["candles"]), 101)
        self.assertEqual(data["candles"][0], first["candles"][0])
        self.assertEqual(data["candles"][-1]["time"], NOW)
        self.assertTrue(data["cached"])
        self.assertIn("cached_chart_fallback", data["warnings"])
        self.assertFalse(data["coverage"]["history_complete"])
        self.assertEqual(self.api._req.call_count, 1)

    def test_native_history_never_blends_a_different_feed_local_price(self):
        self.api._req.return_value = {"bars": {"AAPL": bars(100, 300)}}
        first = self.get(interval="5m").json
        key = ("AAPL", "5m")
        original = self.service.cache[key]
        self.service.cache[key] = (original[0] - 31, original[1])
        self.wall_time.return_value = NOW + 300
        new_minutes = [{**row, "t": chart.iso(chart.stamp(row["t"]) + 300)} for row in bars(120)]
        self.service.live_bars_provider = lambda symbol: {"bars": new_minutes, "interval": "1m", "feed": "sip"}
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        data = self.get(interval="5m").json
        self.assertEqual(data["candles"], first["candles"])
        self.assertEqual(data["source"]["feed"], "iex")
        self.assertEqual(self.service.cache[key][0], original[0] - 31)

    def test_provider_429_is_distinct_and_respects_retry_after_without_extra_requests(self):
        class Limited(RuntimeError):
            status_code = 429
            payload = {"retry_in_sec": 120}
        self.api._req.side_effect = Limited("private provider response")
        first = self.get()
        self.assertEqual(first.status_code, 503)
        self.assertEqual(first.json["error"], "chart_provider_rate_limited")
        self.assertGreaterEqual(first.json["retry_after_sec"], 119)
        self.assertEqual(first.headers["Retry-After"], str(first.json["retry_after_sec"]))
        self.service.last_api_attempt = -float("inf")
        second = self.get("MSFT")
        self.assertEqual(second.json["error"], "chart_provider_rate_limited")
        self.assertEqual(self.api._req.call_count, 1)
        self.assertNotIn("private", second.get_data(as_text=True))

    def test_archive_without_interval_provenance_is_not_mislabelled_or_changed(self):
        path = self.root / "runtime_audit.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))")
            for raw in bars(3):
                raw["t"] = chart.iso(chart.stamp(raw["t"]) - 86400)
                db.execute("INSERT INTO bars VALUES(?,?,?,?)", ("AAPL", raw["t"], "iex", json.dumps(raw)))
        before = path.read_bytes()
        self.api._req.side_effect = OSError("network unavailable")
        response = self.get()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json["error"], "market_data_unavailable")
        self.assertEqual(path.read_bytes(), before)

    def test_expired_native_cache_fallback_is_explicit_and_does_not_extend_ttl(self):
        self.assertEqual(self.get().status_code, 200)
        key = ("AAPL", "1m")
        original = self.service.cache[key]
        self.service.cache[key] = (original[0] - 31, original[1])
        self.service.last_api_attempt = -float("inf")
        self.api._req.side_effect = OSError("network unavailable")
        response = self.get()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["stale"])
        self.assertTrue(response.json["cached"])
        self.assertTrue(response.json["source"]["fallback"])
        self.assertIn("cached_chart_fallback", response.json["warnings"])
        self.assertEqual(self.service.cache[key][0], original[0] - 31)

    def test_render_requires_live_budget_and_defers_when_reserved_quota_reached(self):
        self.status["alpaca_edge_v49"] = {"api_budget": {"calls_last_60s": 0, "soft_limit_per_min": 175}}
        self.write("status.json", self.status)
        with patch.dict(chart.os.environ, {"RENDER": "true"}):
            self.assertEqual(self.get().json["error"], "chart_api_budget_unavailable")
            self.service.api_budget_provider = lambda: {"calls_last_60s": 165, "soft_limit_per_min": 175}
            self.assertEqual(self.get().json["error"], "chart_api_budget")
            self.api._req.assert_not_called()
            self.service.api_budget_provider = lambda: {"calls_last_60s": 0, "soft_limit_per_min": 175}
            self.assertEqual(self.get().status_code, 200)

    def test_slow_fetch_cannot_make_aged_broker_position_look_current(self):
        def fetch(*args, **kwargs):
            self.wall_time.return_value = NOW + 20
            return {"bars": {"AAPL": bars(5)}}
        self.api._req.side_effect = fetch
        data = self.get().json
        self.assertEqual(data["position"]["state"], "STALE")
        self.assertIsNone(data["position"]["qty"])
        self.assertEqual(data["levels"], [])
        self.assertEqual(data["age_sec"], 80)

    def test_fill_markers_use_actual_partial_executions_and_do_not_cross_gaps(self):
        raw = bars(5)
        del raw[2]
        self.api._req.return_value = {"bars": {"AAPL": raw}}
        fill = {"activity_type": "FILL", "symbol": "AAPL", "price": "101", "qty": ".5", "side": "buy", "order_id": "same-order"}
        rows = [{**fill, "id": "one", "transaction_time": chart.iso(NOW - 295)},
                {**fill, "id": "two", "transaction_time": chart.iso(NOW - 285)},
                {**fill, "id": "two", "transaction_time": chart.iso(NOW - 285)},
                {**fill, "id": "gap", "transaction_time": chart.iso(NOW - 175)},
                {**fill, "id": "bad", "transaction_time": chart.iso(NOW - 100), "price": "NaN"},
                {**fill, "id": "not-a-fill", "transaction_time": chart.iso(NOW - 100), "activity_type": "ORDER"}]
        self.activity_db(rows)
        data = self.get().json
        self.assertEqual([m["id"] for m in data["markers"]], ["one", "two"])
        self.assertEqual(data["markers"][0]["time"], int(NOW - 300))
        self.assertEqual(data["markers"][0]["fill_epoch"], NOW - 295)
        self.assertEqual(data["coverage"]["invalid_fills"], 1)
        self.assertEqual(data["coverage"]["markers_omitted"], 1)

    def test_fill_limit_and_unknown_positions_are_not_synthetic_zero(self):
        rows = [{"id": str(i), "order_id": "order-" + str(i), "activity_type": "FILL", "symbol": "AAPL", "side": "sell", "qty": 1,
                 "price": 101, "transaction_time": chart.iso(NOW - 60 - i)} for i in range(140)]
        self.activity_db(rows)
        self.status["symbols"]["AAPL"]["pnl"] = {"open_state": "UNAVAILABLE"}
        self.write("status.json", self.status)
        data = self.get().json
        self.assertEqual(len(data["markers"]), 120)
        self.assertGreater(data["coverage"]["markers_omitted"], 0)
        self.assertIsNone(data["position"]["qty"])
        self.assertIsNone(data["position"]["unrealized_usd"])
        self.assertEqual(data["levels"], [])

    def test_execution_correction_omits_affected_order_instead_of_inventing_fill(self):
        fill = {"activity_type": "FILL", "symbol": "AAPL", "price": "101", "qty": ".5", "side": "buy"}
        self.activity_db([{**fill, "id": "old", "order_id": "corrected", "transaction_time": chart.iso(NOW - 110)},
                          {**fill, "id": "correction", "order_id": "corrected", "transaction_time": chart.iso(NOW - 100), "execution_type": "trade_correct"},
                          {**fill, "id": "good", "order_id": "good", "transaction_time": chart.iso(NOW - 90)}])
        data = self.get().json
        self.assertEqual([row["id"] for row in data["markers"]], ["good"])
        self.assertIn("fill_correction_unresolved", data["warnings"])
        self.assertEqual(data["coverage"]["markers_omitted"], 2)

    def test_later_stream_bust_suppresses_original_archived_activity(self):
        self.api._req.return_value = {"bars": {"AAPL": bars(5)[:-1]}}
        self.activity_db([{"id": "old-fill", "order_id": "busted-order", "activity_type": "FILL", "symbol": "AAPL",
                           "price": 101, "qty": 1, "side": "buy", "transaction_time": chart.iso(NOW - 150)}])
        at = chart.iso(NOW - 10)  # After the last candle, still relevant to its fill.
        event = {"event": "trade_bust", "timestamp": at, "order": {"id": "busted-order"}}
        with closing(sqlite3.connect(self.root / "broker_history.sqlite")) as db, db:
            db.execute("INSERT INTO trade_events VALUES(?,?,?)", ("bust", at, json.dumps(event)))
        data = self.get().json
        self.assertEqual(data["markers"], [])
        self.assertIn("fill_correction_unresolved", data["warnings"])
        self.assertTrue(data["coverage"]["marker_corrections_verified"])

    def test_cached_prices_refresh_later_archived_fills_even_when_budget_is_busy(self):
        fill = {"id": "first", "order_id": "first-order", "activity_type": "FILL", "symbol": "AAPL",
                "price": 101, "qty": 1, "side": "buy", "transaction_time": chart.iso(NOW - 150)}
        self.activity_db([fill])
        self.api._req.return_value = {"bars": {"AAPL": bars(5)}}
        first = self.get().json
        key = ("AAPL", "1m")
        original = self.service.cache[key]
        self.service.cache[key] = (original[0] - 31, original[1])
        later = {**fill, "id": "late-sync", "order_id": "later-order", "side": "sell", "transaction_time": chart.iso(NOW - 90)}
        with closing(sqlite3.connect(self.root / "broker_history.sqlite")) as db, db:
            db.execute("INSERT INTO activities VALUES(?,?)", ("later", json.dumps(later)))
        self.status["broker_history"]["last_sync_utc"] = chart.iso(NOW)
        self.write("status.json", self.status)
        self.service.api_budget_provider = lambda: {"calls_last_60s": 175, "soft_limit_per_min": 175}
        data = self.get().json
        self.assertEqual(data["candles"], first["candles"])
        self.assertEqual([row["id"] for row in data["markers"]], ["first", "late-sync"])
        self.assertEqual(data["coverage"]["marker_asof"], chart.iso(NOW))
        self.assertEqual(self.api._req.call_count, 1)
        self.assertEqual(self.service.cache[key][0], original[0] - 31)

    def test_fresh_price_cache_hit_revalidates_later_trade_bust(self):
        fill = {"id": "first", "order_id": "first-order", "activity_type": "FILL", "symbol": "AAPL",
                "price": 101, "qty": 1, "side": "buy", "transaction_time": chart.iso(NOW - 150)}
        self.activity_db([fill])
        first = self.get().json
        self.assertEqual([row["id"] for row in first["markers"]], ["first"])
        at = chart.iso(NOW - 5)
        event = {"event": "trade_bust", "timestamp": at, "order": {"id": "first-order"}}
        with closing(sqlite3.connect(self.root / "broker_history.sqlite")) as db, db:
            db.execute("INSERT INTO trade_events VALUES(?,?,?)", ("later-bust", at, json.dumps(event)))
        cached = self.get().json
        self.assertTrue(cached["cached"])
        self.assertEqual(cached["markers"], [])
        self.assertIn("fill_correction_unresolved", cached["warnings"])
        self.assertEqual(self.api._req.call_count, 1)

    def test_cached_position_freshness_is_rechecked_after_archive_read(self):
        self.get()
        original = self.service.fill_markers
        def delayed(*args, **kwargs):
            result = original(*args, **kwargs)
            self.wall_time.return_value = NOW + 20
            return result
        with patch.object(self.service, "fill_markers", side_effect=delayed):
            cached = self.get().json
        self.assertEqual(cached["position"]["state"], "STALE")
        self.assertEqual(cached["levels"], [])
        self.assertEqual(cached["age_sec"], 80)

    def test_unavailable_correction_evidence_does_not_present_unverified_fill(self):
        self.activity_db([{"id": "fill", "order_id": "order", "activity_type": "FILL", "symbol": "AAPL",
                           "price": 101, "qty": 1, "side": "buy", "transaction_time": chart.iso(NOW - 150)}])
        with closing(sqlite3.connect(self.root / "broker_history.sqlite")) as db, db:
            db.execute("DROP TABLE trade_events")
        data = self.get().json
        self.assertEqual(data["markers"], [])
        self.assertIn("fill_archive_unavailable", data["warnings"])
        self.assertFalse(data["coverage"]["marker_corrections_verified"])

    def test_reconciled_flat_state_overrides_stale_quantity_fields(self):
        self.status["symbols"]["AAPL"]["pnl"]["open_state"] = "FLAT"
        self.write("status.json", self.status)
        data = self.get().json
        self.assertEqual(data["position"]["qty"], 0)
        self.assertIsNone(data["position"]["avg_entry"])
        self.assertEqual(data["levels"], [])

    def test_only_fresh_remaining_closing_orders_create_protection_lines(self):
        stop = {"id": "stop", "symbol": "AAPL", "side": "sell", "status": "new", "type": "stop", "qty": 2, "filled_qty": 0, "stop_price": 95}
        target = {**stop, "id": "target", "type": "limit", "limit_price": 110}
        self.status["orders"] = [stop, {**target, "legs": [stop]}, {**stop, "id": "cancelled", "status": "canceled"},
                                 {**stop, "id": "filled", "filled_qty": 2}, {**stop, "id": "entry", "side": "buy"}]
        self.write("status.json", self.status)
        data = self.get().json
        self.assertEqual([(row["kind"], row["price"]) for row in data["levels"]], [("entry", 100), ("stop", 95), ("target", 110)])
        self.assertFalse(data["coverage"]["levels_complete"])
        self.status["trade_activity"]["broker_fresh"] = False
        self.write("status.json", self.status)
        cached = self.get().json
        self.assertEqual([row["kind"] for row in cached["levels"]], ["entry"])
        self.assertFalse(cached["coverage"]["levels_snapshot_verified"])


if __name__ == "__main__":
    unittest.main()
