"""One news transport, bounded local consumers, original publication times."""
import json
import math
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import websocket

from alpaca_v49 import AlpacaEdgeV49, EventRecorder, LiveNews, headline_score
from intelligence_engine import IntelligenceEngine, compact_alpaca_news

UTC = timezone.utc


def article(now, identity=1, *, age=0, headline="Acme raises guidance", symbols=None, **changes):
    created = (now-timedelta(seconds=age)).isoformat()
    return {"T": "n", "id": identity, "created_at": created, "updated_at": created,
            "headline": headline, "summary": "", "symbols": symbols or ["XOM"],
            "source": "fixture", "url": "https://news.example/"+str(identity), **changes}


class NewsFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime.now(UTC)
        self.cfg = SimpleNamespace(stock_feed="iex", data_base="https://data.example",
                                   key="fixture-key", secret="fixture-secret")
        self.recorder = Mock()
        self.news = LiveNews("fixture-key", "fixture-secret", self.recorder)
        self.addCleanup(self.news.close)

    def engine(self, sink=None, resolver=None):
        with patch.object(IntelligenceEngine, "_start_news_stream"), \
             patch.object(IntelligenceEngine, "_start_market_streams"):
            obj = IntelligenceEngine(Mock(), self.cfg, self.temp.name, ["XOM"], [],
                                     news_sink=sink, news_resolver=resolver)
        self.addCleanup(obj.session.close)
        self.addCleanup(obj.close)
        return obj

    def frozen(self, now=None):
        now = now or self.now
        stack = ExitStack()
        stack.enter_context(patch("intelligence_engine.utc_now", return_value=now))
        stack.enter_context(patch("alpaca_v49.utc_now", return_value=now))
        stack.enter_context(patch("alpaca_v49.time.time", return_value=now.timestamp()))
        return stack


class LiveNewsBoundsTests(NewsFixture):
    def test_rest_recovery_decays_from_publication_not_receipt(self):
        row = article(self.now, age=40*60)
        with self.frozen():
            self.assertTrue(self.news._consume(row, transport="rest"))
            self.assertAlmostEqual(self.news.modifier("XOM"), headline_score(row)*.65*.25)
        cached = self.news.by_symbol["XOM"]
        self.assertEqual(cached["created_at"], row["created_at"])
        self.assertEqual(cached["received_at"], self.now.isoformat())
        self.assertNotEqual(self.news.health["state"], "CONNECTED")

    def test_duplicate_replay_does_not_reset_age_or_write_again(self):
        row = article(self.now, age=60)
        with self.frozen():
            self.news._consume(row)
        later = self.now+timedelta(minutes=20)
        with self.frozen(later):
            for _ in range(5):
                self.assertFalse(self.news._consume(row, transport="rest"))
            self.assertAlmostEqual(self.news.modifier("XOM"),
                                   headline_score(row)*.65*math.pow(.5, 21/20))
        self.assertEqual(self.news.health["articles"], 1)
        self.recorder.news_item.assert_called_once()

    def test_revision_replaces_signal_and_removed_symbols_without_reaging(self):
        original = article(self.now, age=600, symbols=["XOM", "MSFT"])
        revised = {**original, "headline": "Acme cuts guidance", "symbols": ["XOM"],
                   "created_at": (self.now-timedelta(seconds=20)).isoformat(),
                   "updated_at": self.now.isoformat()}
        with self.frozen():
            self.news._consume(original)
            self.assertTrue(self.news._consume(revised, transport="rest"))
            self.assertFalse(self.news._consume(original))
            self.assertLess(self.news.modifier("XOM"), 0)
            self.assertEqual(self.news.modifier("MSFT"), 0)
        self.assertEqual(self.news.by_symbol["XOM"]["created_at"], original["created_at"])
        self.assertEqual(self.recorder.news_item.call_count, 2)
        self.assertEqual(self.recorder.news_item.call_args.args[0]["created_at"], original["created_at"])

    def test_old_high_score_recovery_cannot_displace_newer_symbol_event(self):
        with self.frozen():
            self.news._consume(article(self.now, headline="Acme beats estimates"))
            self.news._consume(article(self.now, 2, age=3600,
                                       headline="Acme raises guidance and beats estimates"), transport="rest")
        self.assertEqual(self.news.by_symbol["XOM"]["id"], "1")

    def test_lru_eviction_does_not_allow_old_revision_to_rollback_resident_signal(self):
        self.news.MAX_ARTICLES = 1
        original = article(self.now, age=600)
        revised = {**original, "headline": "Acme cuts guidance", "updated_at": self.now.isoformat()}
        with self.frozen():
            self.news._consume(original)
            self.news._consume(revised)
            expected = self.news.modifier("XOM")
            self.news._consume(article(self.now, 2, symbols=["MSFT"]))
            self.assertNotIn("1", self.news._articles)
            self.assertFalse(self.news._consume(original, transport="rest"))
            self.assertEqual(self.news.modifier("XOM"), expected)
            self.assertEqual(self.news.by_symbol["XOM"]["created_at"], original["created_at"])
        self.assertEqual(self.recorder.news_item.call_count, 3)

    def test_persisted_revision_protects_journal_and_signal_after_both_caches_evict_id(self):
        recorder = EventRecorder(self.temp.name)
        self.news.recorder = recorder
        self.news.MAX_ARTICLES = 1
        engine = self.engine(self.news._consume)
        original = article(self.now, age=600)
        revised = {**original, "headline": "Acme cuts guidance", "updated_at": self.now.isoformat()}
        # Equal publication timestamps are legitimate. Without the durable
        # version guard, the replay could also replace ID2's active modifier.
        second = article(self.now, 2, age=600, headline="Another firm cuts guidance")
        with patch("resource_policy.telemetry_allowed", return_value=True), self.frozen():
            engine._ingest_alpaca_news([original], transport="stream")
            engine._ingest_alpaca_news([revised], transport="stream")
            engine._ingest_alpaca_news([second], transport="stream")
            self.assertNotIn("1", self.news._articles)
            self.assertEqual(self.news.by_symbol["XOM"]["id"], "2")
            expected = self.news.modifier("XOM")
            engine._ingest_alpaca_news([original], transport="rest")
            self.assertEqual(self.news.modifier("XOM"), expected)
            self.assertLess(expected, 0)
        with closing(sqlite3.connect(recorder.path)) as db:
            saved = db.execute("SELECT created_at,received_at,payload FROM news WHERE article_id='1'").fetchone()
        self.assertEqual(json.loads(saved[2])["headline"], revised["headline"])
        self.assertEqual(saved[0], original["created_at"])
        self.assertEqual(saved[1], self.now.isoformat())
        self.assertEqual(next(item for item in engine.items if item.uid == "alpaca:1").headline, revised["headline"])

    def test_new_process_restores_equal_persisted_revision_without_rewriting_or_reaging(self):
        recorder = EventRecorder(self.temp.name)
        self.news.recorder = recorder
        original = article(self.now, age=600)
        revised = {**original, "headline": "Acme cuts guidance", "updated_at": self.now.isoformat()}
        with patch("resource_policy.telemetry_allowed", return_value=True), self.frozen():
            self.news._consume(original)
            self.news._consume(revised)
        with closing(sqlite3.connect(recorder.path)) as db:
            before = db.execute("SELECT created_at,received_at,payload FROM news WHERE article_id='1'").fetchone()
        restored_recorder = EventRecorder(self.temp.name)
        restored = LiveNews("fixture", "fixture", restored_recorder)
        self.addCleanup(restored.close)
        later = self.now+timedelta(minutes=20)
        # Same id/version with mismatching content must restore canonical data.
        replay = {**revised, "headline": original["headline"], "created_at": revised["updated_at"]}
        with patch("resource_policy.telemetry_allowed", return_value=True), self.frozen(later):
            self.assertTrue(restored._consume(replay, transport="rest"))
            self.assertAlmostEqual(restored.modifier("XOM"), headline_score(revised)*.65*math.pow(.5, 30/20))
        with closing(sqlite3.connect(recorder.path)) as db:
            after = db.execute("SELECT created_at,received_at,payload FROM news WHERE article_id='1'").fetchone()
        self.assertEqual(before, after)
        self.assertIsNone(restored_recorder.last_write_utc)
        self.assertEqual(restored.by_symbol["XOM"]["created_at"], original["created_at"])
        self.assertEqual(restored.by_symbol["XOM"]["received_at"], self.now.isoformat())
        self.assertEqual(restored.health["last_event_utc"], later.isoformat())

    def test_recorder_failure_does_not_stop_new_news_signal(self):
        self.recorder.news_item.side_effect = sqlite3.OperationalError("fixture locked journal")
        with self.frozen():
            self.assertTrue(self.news._consume(article(self.now)))
            self.assertGreater(self.news.modifier("XOM"), 0)

    def test_hard_caps_keep_newest_symbols_and_ttl_prunes_without_new_articles(self):
        self.news.MAX_SYMBOLS, self.news.MAX_ARTICLES = 4, 6
        with self.frozen():
            for i in range(12):
                self.news._consume(article(self.now, i, age=i, symbols=["S"+str(i)]))
                self.assertLessEqual(len(self.news.by_symbol), 4)
                self.assertLessEqual(len(self.news._articles), 6)
            self.assertEqual(set(self.news.by_symbol), {"S0", "S1", "S2", "S3"})
        with self.frozen(self.now+timedelta(seconds=self.news.SYMBOL_TTL+1)):
            self.assertEqual(self.news.modifier("S0"), 0)
            self.assertFalse(self.news.by_symbol)
            self.assertEqual(self.news.health["cached_symbols"], 0)
        with self.frozen(self.now+timedelta(seconds=self.news.ARTICLE_TTL+1)):
            self.news.modifier("S0")
            self.assertFalse(self.news._articles)

    def test_missing_invalid_and_future_publication_never_becomes_now(self):
        rows = [article(self.now, created_at=None), article(self.now, created_at="invalid"),
                article(self.now, age=-180), article(self.now, age=49*3600),
                article(self.now, updated_at=(self.now-timedelta(minutes=1)).isoformat())]
        with self.frozen():
            for row in rows:
                with self.subTest(row=row):
                    self.assertFalse(self.news._consume(row))
        self.assertFalse(self.news.by_symbol)
        self.recorder.news_item.assert_not_called()

    def test_only_compact_metadata_reaches_recorder(self):
        row = article(self.now, content="x"*100000, images=[{"original": "large"}],
                      summary="s"*5000, headline="h"*1000,
                      symbols=["S"+str(i) for i in range(200)])
        with self.frozen():
            self.news._consume(row)
        stored = self.recorder.news_item.call_args.args[0]
        self.assertNotIn("content", stored)
        self.assertNotIn("images", stored)
        self.assertEqual(len(stored["headline"]), 500)
        self.assertEqual(len(stored["summary"]), 1000)
        self.assertEqual(len(stored["symbols"]), 128)
        self.assertLess(len(json.dumps(stored)), 6000)


class SharedNewsIntegrationTests(NewsFixture):
    def test_engine_restart_resolves_stale_replay_before_both_consumers(self):
        recorder = EventRecorder(self.temp.name)
        self.news.recorder = recorder
        original = article(self.now, age=600)
        revised = {**original, "headline": "Acme cuts guidance", "updated_at": self.now.isoformat()}
        with patch("resource_policy.telemetry_allowed", return_value=True), self.frozen():
            self.news._consume(original)
            self.news._consume(revised)
        with closing(sqlite3.connect(recorder.path)) as db:
            before = db.execute("SELECT created_at,received_at,payload FROM news WHERE article_id='1'").fetchone()
        later = self.now+timedelta(minutes=20)
        for cold_sidecar in (False, True):
            with self.subTest(cold_sidecar=cold_sidecar):
                sidecar = LiveNews("fixture", "fixture", recorder) if cold_sidecar else self.news
                self.addCleanup(sidecar.close)
                engine = self.engine(lambda item, *, transport: sidecar._consume(item, transport=transport, record=False),
                                     resolver=sidecar.resolve_article)
                engine.live_quotes["XOM"] = {"bid": 100, "ask": 101, "ts": later.isoformat(), "market": "STOCK"}
                with patch("resource_policy.telemetry_allowed", return_value=True), self.frozen(later):
                    rows, accepted = engine._ingest_alpaca_news([original], transport="rest")
                    self.assertEqual(accepted, 1)
                    self.assertEqual(engine.items[0].headline, revised["headline"])
                    self.assertLess(engine.items[0].base_score, 0)
                    self.assertEqual(engine.items[0].ts, original["created_at"])
                    self.assertEqual(engine.items[0].received_at, self.now.isoformat())
                    self.assertEqual(engine.items[0].market_observation, {})
                    self.assertAlmostEqual(sidecar.modifier("XOM"), headline_score(revised)*.65*math.pow(.5, 30/20))
                    self.assertEqual(rows[0]["headline"], revised["headline"])
        with closing(sqlite3.connect(recorder.path)) as db:
            after = db.execute("SELECT created_at,received_at,payload FROM news WHERE article_id='1'").fetchone()
        self.assertEqual(before, after)

    def test_stream_and_rest_replay_are_one_article_and_one_modifier(self):
        engine = self.engine(self.news._consume)
        row = article(self.now, age=30)
        with self.frozen():
            with ThreadPoolExecutor(max_workers=8) as pool:
                accepted = list(pool.map(lambda i: engine._ingest_alpaca_news(
                    [row], transport="stream" if i % 2 else "rest")[1], range(20)))
        self.assertEqual(sum(accepted), 1)
        self.assertEqual(len(engine.items), 1)
        self.assertEqual(self.news.health["articles"], 1)
        self.recorder.news_item.assert_called_once()

    def test_new_revision_replaces_original_intelligence_item(self):
        engine = self.engine(self.news._consume)
        first = article(self.now, age=600)
        second = {**first, "updated_at": self.now.isoformat(), "headline": "Acme cuts guidance"}
        with self.frozen():
            engine._ingest_alpaca_news([first], transport="stream")
            receipt = engine.items[0].received_at
            engine._ingest_alpaca_news([second], transport="rest")
            engine._ingest_alpaca_news([first], transport="stream")
        self.assertEqual(len(engine.items), 1)
        self.assertEqual(engine.items[0].headline, second["headline"])
        self.assertEqual(engine.items[0].ts, first["created_at"])
        self.assertEqual(engine.items[0].received_at, receipt)
        self.assertEqual(engine.items[0].updated_at, second["updated_at"])
        self.assertLess(engine.items[0].base_score, 0)
        self.assertEqual(self.news.health["articles"], 2)

    def test_optional_sink_failure_does_not_break_intelligence(self):
        engine = self.engine(Mock(side_effect=RuntimeError("fixture failure")))
        with self.frozen():
            rows, accepted = engine._ingest_alpaca_news([article(self.now)], transport="stream")
        self.assertEqual(accepted, 1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(engine.source_health["alpaca_news_sink"], "ERR:RuntimeError")

    def test_rest_is_one_bounded_page_and_discloses_partial_recovery(self):
        engine = self.engine(self.news._consume)
        engine.api._req.return_value = {"news": [article(self.now, i) for i in range(55)],
                                        "next_page_token": "more"}
        with self.frozen():
            engine._poll_alpaca_news()
        engine.api._req.assert_called_once()
        params = engine.api._req.call_args.kwargs["params"]
        self.assertEqual(params["limit"], 50)
        self.assertEqual(params["include_content"], "false")
        self.assertEqual(params["start"], (self.now-timedelta(hours=48)).isoformat())
        self.assertEqual(engine.source_diagnostics["alpaca_news_rest"]["fetched_items"], 50)
        self.assertFalse(engine.source_diagnostics["alpaca_news_rest"]["history_complete"])
        self.assertEqual(self.recorder.news_item.call_count, 50)

    def test_ack_and_liveness_reduce_polling_but_silence_keeps_fallback(self):
        engine = self.engine()
        with self.frozen():
            self.assertEqual(engine._news_rest_interval(), 45)
            engine._news_stream_confirmed_at = self.now.timestamp()-60
            engine._news_stream_live_at = self.now.timestamp()-20
            self.assertEqual(engine._news_rest_interval(), 300)
            engine._news_stream_live_at = self.now.timestamp()-121
            self.assertEqual(engine._news_rest_interval(), 45)
            engine._news_stream_live_at = self.now.timestamp()
            engine._news_stream_confirmed_at = 0
            self.assertEqual(engine._news_rest_interval(), 45)

    def test_installed_edge_binds_callback_before_first_message_and_opens_no_socket(self):
        class Rest:
            def _req(self, *args, **kwargs):
                return {}
            def clock(self):
                return {}

        module = SimpleNamespace(AlpacaRest=Rest, STATE_DIR=self.temp.name)
        original_score = IntelligenceEngine.news_score
        with ExitStack() as stack:
            for name in ("__init__", "news_score", "score_symbol", "record_decision"):
                stack.enter_context(patch.object(IntelligenceEngine, name, getattr(IntelligenceEngine, name)))
            stack.enter_context(patch.dict(os.environ, {"ALPACA_KEY": "fixture", "ALPACA_SECRET": "fixture"}))
            stack.enter_context(patch.dict(sys.modules, {"broker_history": None, "state_storage": None}))
            edge = AlpacaEdgeV49(module)
            self.addCleanup(edge.http.close)
            edge.install_patches()
            self.assertTrue(edge._shared_news)
            with patch("alpaca_v49.EventRecorder", return_value=self.recorder), \
                 patch("alpaca_v49.CorporateActionGuard"), patch("alpaca_v49.SessionAuthority"), \
                 patch("alpaca_v49.OvernightShadow"), patch("alpaca_v49.threading.Thread"), \
                 patch.object(LiveNews, "start") as separate_socket:
                edge.start()
                edge.start()
            separate_socket.assert_not_called()
            def first_message(obj):
                self.assertTrue(callable(obj._alpaca_news_sink))
                obj._ingest_alpaca_news([article(self.now)], transport="stream")
            with self.frozen(), patch.object(IntelligenceEngine, "_start_market_streams"), \
                 patch.object(IntelligenceEngine, "_start_news_stream", autospec=True, side_effect=first_message) as owner:
                engine = IntelligenceEngine(Mock(), self.cfg, self.temp.name, ["XOM"], [])
                try:
                    owner.assert_called_once()
                    self.assertIs(edge.intelligence_instance, engine)
                    self.assertEqual(edge.news.health["articles"], 1)
                    self.assertAlmostEqual(engine.news_score("XOM"),
                                           max(-30, min(30, original_score(engine, "XOM")+edge.news.modifier("XOM"))))
                    self.recorder.news_item.assert_called_once()
                finally:
                    engine.close()
                    engine.session.close()
            self.assertEqual(edge.health()["news_stream"]["state"], "STOPPED")
            edge.news.close()


class NewsTransportLifecycleTests(NewsFixture):
    def test_close_aborts_socket_and_stops_delivery_and_rest(self):
        sink = Mock()
        engine = self.engine(sink)
        socket = Mock()
        engine._news_socket = socket
        engine.close()
        engine._ingest_alpaca_news([article(self.now)], transport="stream")
        engine._poll_alpaca_news()
        self.assertTrue(engine._stop.is_set())
        socket.abort.assert_called_once()
        socket.close.assert_called_once_with(timeout=1)
        sink.assert_not_called()
        engine.api._req.assert_not_called()

    def test_stop_during_connect_closes_unclaimed_socket_without_subscribing(self):
        engine = self.engine()
        socket = Mock()
        def connect(*args, **kwargs):
            engine.close()
            return socket
        with patch("intelligence_engine.websocket.create_connection", side_effect=connect):
            engine._news_stream_loop()
        socket.send.assert_not_called()
        socket.close.assert_called_once_with(timeout=1)
        self.assertIsNone(engine._news_socket)

    def test_standalone_auth_ack_timeout_and_close_still_work(self):
        socket = Mock()
        messages = [json.dumps([{"T": "success", "msg": "connected"}]),
                    json.dumps([{"T": "success", "msg": "authenticated"}]),
                    json.dumps([{"T": "subscription", "news": ["*"]}]),
                    websocket.WebSocketTimeoutException(), json.dumps([article(self.now)])]
        socket.recv.side_effect = messages
        consume = self.news._consume
        def stop_after_article(message):
            result = consume(message)
            self.news.stop.set()
            return result
        with self.frozen(), patch("alpaca_v49.websocket.create_connection", return_value=socket) as connect, \
             patch.object(self.news, "_consume", side_effect=stop_after_article):
            self.news.run()
        connect.assert_called_once()
        self.assertEqual(json.loads(socket.send.call_args_list[0].args[0])["action"], "auth")
        self.assertEqual(json.loads(socket.send.call_args_list[1].args[0]), {"action": "subscribe", "news": ["*"]})
        socket.ping.assert_called_once()
        socket.close.assert_called_once_with(timeout=1)
        self.assertEqual(self.news.health["state"], "STOPPED")
        self.recorder.news_item.assert_called_once()

    def test_standalone_close_during_connect_cannot_start_subscription(self):
        socket = Mock()
        def connect(*args, **kwargs):
            self.news.close()
            return socket
        with patch("alpaca_v49.websocket.create_connection", side_effect=connect):
            self.news.run()
        socket.send.assert_not_called()
        socket.close.assert_called_once_with(timeout=1)
        self.assertEqual(self.news.health["state"], "STOPPED")


if __name__ == "__main__":
    unittest.main()
