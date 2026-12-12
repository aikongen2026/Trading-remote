"""Regression: Alpaca crypto coin-denominated fees reduce received inventory.

Buy 0.01 BTC credits 0.01 minus the coin fee. A later full sale of the
credited quantity must not be treated as a phantom short with unknown basis.
Source: https://docs.alpaca.markets/us/docs/crypto-fees
"""
import unittest
from datetime import UTC, datetime, timedelta

from symbol_pnl import build_realized_report


class CoinFeeInventoryTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 18, tzinfo=UTC)
        self.start = self.now - timedelta(days=35)

    def fill(self, identity, side, qty, price, days, symbol="BTC/USD"):
        return {"id": identity, "activity_type": "FILL", "symbol": symbol,
                "side": side, "qty": str(qty), "price": str(price),
                "transaction_time": (self.now - timedelta(days=days)).isoformat()}

    def fee(self, identity, qty, days, symbol="BTC/USD", price="90000"):
        return {"id": identity, "activity_type": "CFEE", "symbol": symbol,
                "qty": str(qty), "price": str(price), "net_amount": "0",
                "currency": "USD", "status": "executed", "asset_class": "crypto",
                "date": (self.now - timedelta(days=days)).date().isoformat()}

    def report(self, rows, positions):
        return build_realized_report(rows, positions, asof=self.now,
                                     history_since=self.start)["symbols"]["BTCUSD"]

    def test_fee_sized_remainder_with_posted_coin_fee_is_complete(self):
        rows = [self.fill("b", "buy", "0.01", 90000, 3), self.fill("s", "sell", "0.009975", 91000, 2),
                self.fee("f", "-0.000025", 3)]
        row = self.report(rows, [])
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["missing_basis_qty"], 0)
        self.assertEqual(row["realized_gross_usd"], 9.975)  # (91000-90000)*0.009975

    def test_two_round_trips_do_not_accumulate_phantom_shorts(self):
        rows = [self.fill("b1", "buy", "0.01", 90000, 5), self.fill("s1", "sell", "0.009975", 91000, 4),
                self.fee("f1", "-0.000025", 5),
                self.fill("b2", "buy", "0.01", 90000, 3), self.fill("s2", "sell", "0.009975", 91000, 2),
                self.fee("f2", "-0.000025", 3)]
        row = self.report(rows, [])
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["closed_count"], 2)

    def test_open_remainder_uses_fee_adjusted_opening_inventory(self):
        rows = [self.fill("b", "buy", "0.01", 90000, 3), self.fill("s", "sell", "0.005", 91000, 2),
                self.fee("f", "-0.000025", 3)]
        row = self.report(rows, [{"symbol": "BTC/USD", "qty": "0.004975"}])
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["missing_basis_qty"], 0)

    def test_fee_larger_than_inventory_gap_stays_incomplete(self):
        # Fee posted but sale exceeds credited inventory by more than the fee.
        rows = [self.fill("b", "buy", "0.01", 90000, 3), self.fill("s", "sell", "0.0102", 91000, 2),
                self.fee("f", "-0.000025", 3)]
        row = self.report(rows, [])
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])

    def test_no_fee_row_yet_stays_incomplete_never_guessed(self):
        rows = [self.fill("b", "buy", "0.01", 90000, 3), self.fill("s", "sell", "0.009975", 91000, 2)]
        row = self.report(rows, [])
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])

    def test_fee_without_price_or_wrong_sign_is_not_a_documented_deduction(self):
        for bad in ({"price": None}, {"qty": "0.000025"}, {"status": "pending"}):
            fee = self.fee("f", "-0.000025", 3)
            fee.update(bad)
            rows = [self.fill("b", "buy", "0.01", 90000, 3), self.fill("s", "sell", "0.009975", 91000, 2), fee]
            row = self.report(rows, [])
            self.assertEqual(row["realized_state"], "INCOMPLETE", bad)
            self.assertIsNone(row["realized_gross_usd"], bad)

    def test_fee_for_equity_symbol_still_blocks_symbol(self):
        fee = self.fee("f", "-0.01", 3, symbol="XLV")
        fee["asset_class"] = "us_equity"
        rows = [self.fill("b", "buy", 2, 100, 3, symbol="XLV"), fee]
        out = build_realized_report(rows, [{"symbol": "XLV", "qty": "2"}], asof=self.now,
                                    history_since=self.start)["symbols"]["XLV"]
        self.assertEqual(out["realized_state"], "INCOMPLETE")


if __name__ == "__main__":
    unittest.main()
