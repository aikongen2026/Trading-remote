"""Regression: a bounded journal read must not starve later crypto symbols."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from market_learning import UNIVERSE
from trading_intelligence_v6 import (
    EMBARGO, JFEATURES, crypto_snapshot_rows, iso, readonly,
)

BASE = 1704067200


class InterruptedBucketReader:
    """Real read-only SQLite connection with a deterministic query interruption."""
    def __init__(self, path, deadline, completed_buckets):
        self.db = readonly(path, deadline)
        self.remaining = completed_buckets

    def execute(self, sql, params=()):
        if "AND market='CRYPTO'" in sql:
            if self.remaining == 0:
                raise sqlite3.OperationalError("interrupted")
            self.remaining -= 1
        return self.db.execute(sql, params)

    def close(self):
        self.db.close()


class BalancedCryptoCoverageTests(unittest.TestCase):
    def fixture(self, folder):
        path = Path(folder) / "learning_v3.sqlite"
        keys = [
            "id INTEGER PRIMARY KEY", "ts", "symbol", "market",
            "signal", "price", "position_qty", "event_type", "quote_age_sec",
            *JFEATURES, "outcome_60m", "outcome_15m", "action", "expected_value_bps",
        ]
        with sqlite3.connect(path) as db:
            db.execute("CREATE TABLE decisions(" + ",".join(keys) + ")")
            db.execute("CREATE INDEX idx_decisions_sym_ts ON decisions(symbol,ts)")
            rows = []
            for i, symbol in enumerate(UNIVERSE):
                for bucket in range(27):
                    rows.append([
                        i * 100 + bucket + 1, iso(BASE + bucket * 7200), symbol,
                        "CRYPTO", 1, 100, 0, "SNAPSHOT", 1,
                        *([1] * len(JFEATURES)), None, None, "WAIT_EDGE", -4,
                    ])
            db.executemany(
                "INSERT INTO decisions VALUES(" + ",".join("?" for _ in keys) + ")",
                rows,
            )
        return path

    def test_partial_read_includes_each_symbol_before_second_bucket(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.fixture(folder)
            before = path.read_bytes()
            with patch(
                "trading_intelligence_v6.readonly",
                side_effect=lambda p, d: InterruptedBucketReader(p, d, 7),
            ):
                rows, meta = crypto_snapshot_rows(path, BASE + 26 * 7200 + EMBARGO)
            self.assertTrue(meta["partial"])
            self.assertEqual(meta["state"], "PARTIAL")
            self.assertEqual(len(rows), 7)
            self.assertEqual(
                {r["symbol"] for r in rows},
                {"BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "DOGE/USD", "LINK/USD", "AVAX/USD"},
            )
            self.assertEqual(before, path.read_bytes())

    def test_complete_read_keeps_same_fixed_calendar_sample(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.fixture(folder)
            before = path.read_bytes()
            rows, meta = crypto_snapshot_rows(path, BASE + 26 * 7200 + EMBARGO)
            self.assertEqual(meta["state"], "SAMPLED")
            self.assertFalse(meta["partial"])
            self.assertEqual(len(rows), 189)
            self.assertEqual(
                {r["id"] for r in rows},
                {i * 100 + j for i in range(7) for j in range(1, 28)},
            )
            self.assertEqual(before, path.read_bytes())


if __name__ == "__main__":
    unittest.main()
