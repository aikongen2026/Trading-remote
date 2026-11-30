import unittest
import threading
import tempfile
import sqlite3
from unittest.mock import patch
from research_worker import ResearchWorker
from saxo_sim import SaxoSimEngine, SaxoHttpError
from intelligence_engine import SignalJournal
from adaptive_edge import ShadowLab

class LatencyRegression(unittest.TestCase):
    def test_slow_worker_does_not_block_submission(self):
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        worker = ResearchWorker(capacity=2)
        def slow():
            entered.set()
            release.wait(5)
        try:
            worker.submit("slow", slow)
            self.assertTrue(entered.wait(2))
            self.assertTrue(worker.submit("next", done.set))
            self.assertFalse(done.is_set())
            release.set()
            self.assertTrue(done.wait(2))
        finally:
            release.set()
            worker.close()
    def test_bounded_queue_coalesces_and_rejects_overflow(self):
        worker = ResearchWorker(capacity=2, start=False)
        self.assertTrue(worker.submit("a", lambda: None))
        self.assertTrue(worker.submit("a", lambda: None))
        self.assertTrue(worker.submit("b", lambda: None))
        self.assertFalse(worker.submit("c", lambda: None))
        self.assertEqual(worker.summary()["pending"], 2)
        self.assertEqual(worker.summary()["coalesced"], 1)
        self.assertEqual(worker.summary()["dropped"], 1)
        worker.close()
    def test_worker_recovers_after_failure(self):
        done = threading.Event()
        worker = ResearchWorker()
        def fail():
            raise RuntimeError("test")
        try:
            worker.submit("fail", fail)
            worker.submit("next", done.set)
            self.assertTrue(done.wait(2))
            self.assertEqual(worker.summary()["failed"], 1)
        finally:
            worker.close()
    def test_chart_403_backoff_no_repeat_no_stale_cache(self):
        with tempfile.TemporaryDirectory() as root:
            engine = SaxoSimEngine(root)
            engine.chart_cache["2"] = {"closes": [1,2,3]}
            with patch.object(engine, "_request", side_effect=SaxoHttpError(403, "/chart/v3/charts")) as req:
                for uic in (1,2,3):
                    with self.assertRaises(SaxoHttpError):
                        engine._chart(uic)
                self.assertEqual(req.call_count, 1)
                self.assertFalse(engine.chart_cache)
                engine.chart_denied_until = 0
                with self.assertRaises(SaxoHttpError):
                    engine._chart(1)
                self.assertEqual(req.call_count, 2)
    def test_calibration_index_preserves_results(self):
        with tempfile.TemporaryDirectory() as root:
            path = root + "/learning_v3.sqlite"
            journal = SignalJournal(path)
            self.assertTrue(journal._enabled)
            with sqlite3.connect(path) as db:
                db.executemany("INSERT INTO decisions(ts,symbol,market,signal,event_type,action,outcome_15m) VALUES(?,?,?,?,?,?,?)",
                    [("2026-01-01","AAPL","STOCK",1,"SNAPSHOT","WAIT",0.1)]*2000 +
                    [("2026-01-01","AAPL","STOCK",1,"ENTRY","BUY",0.02)])
                sql = "SELECT id,outcome_15m FROM decisions WHERE market=? AND outcome_15m IS NOT NULL AND signal>0 AND action LIKE 'BUY%' AND event_type='ENTRY' ORDER BY id DESC LIMIT 1200"
                indexed = db.execute(sql, ("STOCK",)).fetchall()
                plan = db.execute("EXPLAIN QUERY PLAN "+sql, ("STOCK",)).fetchall()
                self.assertIn("idx_entry_calibration", str(plan))
                db.execute("DROP INDEX idx_entry_calibration")
                self.assertEqual(indexed, db.execute(sql, ("STOCK",)).fetchall())
    def test_shadow_keeps_original_timestamp(self):
        with tempfile.TemporaryDirectory() as root:
            lab = ShadowLab(root)
            ts = "2026-11-30T10:00:00+00:00"
            lab.observe(symbol="AAPL",price=100,signal=1,intel={"score":80},plan={"probability_up":0.7,"expected_value_bps":20},router_mode="trend",sector={"ok":True},champion_allowed=True,bot_version="test",observed_at=ts)
            with sqlite3.connect(lab.path) as db:
                self.assertEqual(db.execute("SELECT DISTINCT ts FROM shadow_signals").fetchall(), [(ts,)])
