import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from adaptive_edge import ShadowLab
from intelligence_engine import SignalJournal
from profit_engine import ProfitEngine


class DiagnosticSummaryCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name

    def shadow_row(self, lab, result):
        with sqlite3.connect(lab.path) as db:
            db.execute("INSERT INTO shadow_signals(ts,symbol,model,outcome_15m) VALUES(?,?,?,?)",
                       ("2026-01-01T00:00:00+00:00", "MSFT", "champion_gate", result))

    def test_shadow_counts_refresh_after_ttl_and_cached_values_cannot_be_mutated(self):
        lab = ShadowLab(self.root)
        self.shadow_row(lab, .01)
        with patch("adaptive_edge.time.monotonic", return_value=100) as clock:
            first = lab.summary()
            self.assertEqual(first["models"]["champion_gate"]["samples"], 1)
            first["models"]["champion_gate"]["samples"] = 999
            self.shadow_row(lab, -.01)
            clock.return_value = 159
            with patch("adaptive_edge.sqlite3.connect", side_effect=AssertionError("unexpected scan")):
                second = lab.summary()
            self.assertEqual(second["models"]["champion_gate"]["samples"], 1)
            clock.return_value = 160
            refreshed = lab.summary()
            self.assertEqual(refreshed["models"]["champion_gate"]["samples"], 2)
            self.assertEqual(refreshed["models"]["champion_gate"]["avg_return_bps"], 0)

    def test_shadow_error_is_visible_and_is_not_cached_as_success(self):
        lab = ShadowLab(self.root)
        with patch("adaptive_edge.sqlite3.connect", side_effect=sqlite3.OperationalError("private path")):
            failed = lab.summary()
        self.assertFalse(failed["available"])
        self.assertEqual(failed["error"], "OperationalError")
        self.assertNotIn("private path", str(failed))
        self.assertTrue(lab.summary()["available"])

    def entry(self, journal, market, outcome):
        journal.log({"ts": "2026-01-01T00:00:00+00:00", "symbol": "MSFT", "market": market,
                     "signal": 1, "action": "BUY 1", "event_type": "ENTRY", "probability_up": .6,
                     "price": 100})
        with sqlite3.connect(journal.path) as db:
            db.execute("UPDATE decisions SET outcome_15m=? WHERE id=(SELECT MAX(id) FROM decisions)", (outcome,))

    def test_calibration_cache_is_per_market_and_does_not_replace_order_calibrator(self):
        journal = SignalJournal(str(Path(self.root) / "learning_v3.sqlite"))
        self.entry(journal, "STOCK", .01)
        self.entry(journal, "CRYPTO", -.01)
        engine = ProfitEngine(self.root)
        with patch("profit_engine.time.monotonic", return_value=100) as clock:
            displayed = engine.calibration_summary("STOCK")
            self.assertEqual(displayed["samples"], 1)
            displayed["buckets"][0]["n"] = 999
            self.entry(journal, "STOCK", -.01)
            with patch("profit_engine.sqlite3.connect", side_effect=AssertionError("unexpected scan")):
                self.assertEqual(engine.calibration_summary("STOCK")["buckets"][0]["n"], 1)
            crypto = engine.calibration_summary("CRYPTO")
            self.assertEqual(crypto["samples"], 1)
            # The trading probability query has its own cache and reads both
            # actual entries immediately, independent of display freshness.
            self.assertEqual(len(engine.calibrator._query("STOCK", "outcome_15m")), 2)
            clock.return_value = 160
            self.assertEqual(engine.calibration_summary("STOCK")["samples"], 2)

    def test_calibration_error_not_replaced_by_stale_success_after_ttl(self):
        journal = SignalJournal(str(Path(self.root) / "learning_v3.sqlite"))
        engine = ProfitEngine(self.root)
        with patch("profit_engine.time.monotonic", return_value=100) as clock:
            self.assertNotIn("error", engine.calibration_summary())
            clock.return_value = 160
            with patch("profit_engine.sqlite3.connect", side_effect=sqlite3.OperationalError("private")):
                failed = engine.calibration_summary()
            self.assertEqual(failed["error"], "OperationalError")
            self.assertNotIn("private", str(failed))
            self.assertNotIn("error", engine.calibration_summary())


if __name__ == "__main__":
    unittest.main()
