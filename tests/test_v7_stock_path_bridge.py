"""Stock path research reuses the existing IEX audit; no broker or network."""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from decision_plan_evidence import review_stock_paths


AT = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp()


def bar(t, base=100.):
    return {"t": datetime.fromtimestamp(t, timezone.utc).isoformat(),
            "o": base, "h": base * 1.012, "l": base * .998,
            "c": base * 1.001, "v": 100.}


def seed(root, missing=None, include_iex=True):
    path = Path(root) / "runtime_audit.sqlite"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))")
        for i in range(-61, 51):
            if i == missing:
                continue
            t = AT + i * 60
            if include_iex:
                b = bar(t)
                db.execute("INSERT INTO bars VALUES(?,?,?,?)", ("SPY", b["t"], "iex", json.dumps(b)))
            # Decoy feed must never be substituted for IEX.
            b = bar(t, 200.)
            db.execute("INSERT INTO bars VALUES(?,?,?,?)", ("SPY", b["t"], "sip", json.dumps(b)))
    return path


def candidate(market="STOCK", symbol="SPY", t=AT):
    return (t, 1, market, symbol, "SNAPSHOT", "edge_blocked", 12.,
            {"take_profit_pct": .01, "stop_loss_pct": .02})


class StockPathBridgeTests(unittest.TestCase):
    def test_stock_research_reuses_iex_without_writing_or_mixing_markets(self):
        with tempfile.TemporaryDirectory() as root:
            path = seed(root)
            before = path.read_bytes()
            report = review_stock_paths([candidate(), candidate("CRYPTO")], root, AT+3600)
            self.assertEqual(report["market"], "STOCK")
            self.assertEqual(report["state"], "EVALUATED_RESEARCH_ONLY")
            self.assertEqual(report["opportunities"], 1)
            m = report["variants"]["immediate_45m"]
            self.assertEqual(m["outcomes"]["TARGET"], 1)
            self.assertEqual(m["measured"], 1)
            self.assertAlmostEqual(m["mean_net_bps"], 88.)
            self.assertFalse(report["order_authority"])
            self.assertFalse(report["auto_promotion"])
            self.assertEqual(before, path.read_bytes())

    def test_missing_iex_bar_is_not_replaced_with_sip_or_zero(self):
        with tempfile.TemporaryDirectory() as root:
            seed(root, missing=1)
            report = review_stock_paths([candidate()], root, AT+3600)
            self.assertEqual(report["opportunities"], 1)
            m = report["variants"]["immediate_45m"]
            self.assertEqual(m["missing"], 1)
            self.assertIsNone(m["net_per_opportunity_bps"])
            self.assertFalse(report["empirical"]["validation_passed"])

    def test_sip_only_is_missing_not_measured(self):
        with tempfile.TemporaryDirectory() as root:
            seed(root, include_iex=False)
            report = review_stock_paths([candidate()], root, AT+3600)
            self.assertEqual(report["variants"]["immediate_45m"]["measured"], 0)
            self.assertEqual(report["variants"]["immediate_45m"]["missing"], 1)

    def test_unmatured_path_not_used(self):
        with tempfile.TemporaryDirectory() as root:
            seed(root)
            report = review_stock_paths([candidate()], root, AT+600)
            self.assertEqual(report["opportunities"], 0)
            self.assertEqual(report["coverage"]["not_mature"], 1)

    def test_resource_and_missing_audit_are_explicit(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(review_stock_paths([candidate()], root, AT+3600)["state"],
                             "AUDIT_UNAVAILABLE")
            seed(root)
            self.assertEqual(review_stock_paths([candidate()], root, AT+3600,
                                               memory_ok=lambda:False)["state"],
                             "RESOURCE_DEFERRED")


if __name__ == "__main__":
    unittest.main()
