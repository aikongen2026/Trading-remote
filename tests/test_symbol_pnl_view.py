"""Account-result presentation must not change trading inputs or invent money."""
import copy
import unittest
from datetime import UTC, datetime, timedelta

from symbol_pnl_view import dashboard_symbol_pnl
from resource_policy import compact_status


class SymbolPnlViewTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 18, tzinfo=UTC)
        self.stamp = self.now.isoformat()

    def report(self, rows=None, **extra):
        return {"status": "OK", "asof": self.stamp, "by_symbol": rows or {}, **extra}

    def closed(self, amount, **extra):
        return {"realized_state": "OK", "realized_gross_usd": amount,
                "closed_count": 1, "last_exit_at": self.stamp, **extra}

    def attach(self, symbols, report, positions, **extra):
        return dashboard_symbol_pnl(symbols, report, positions, self.stamp,
                                    now=self.now, **extra)

    def test_open_result_comes_only_from_broker_not_buy_signal_or_table_price(self):
        symbols = {"AAPL": {"signal": 1, "price": 999, "avg_entry": 100, "pos_qty": 2}}
        positions = [{"symbol": "AAPL", "qty": "2", "unrealized_pl": "-5.25", "unrealized_plpc": "-0.02625"}]
        rows, _ = self.attach(symbols, self.report(), positions)
        pnl = rows["AAPL"]["pnl"]
        self.assertEqual((pnl["open_state"], pnl["unrealized_usd"], pnl["unrealized_pct"]),
                         ("OK", -5.25, -.02625))
        self.assertEqual(pnl["realized_state"], "NO_CLOSED_TRADES")
        self.assertNotIn("pnl", symbols["AAPL"])

    def test_sold_loss_and_zero_profit_remain_visible_without_position(self):
        report = self.report({"AAPL": self.closed(-12), "MSFT": self.closed(0)})
        rows, meta = self.attach({"AAPL": {"pos_qty": 0}}, report, [])
        self.assertEqual(rows["AAPL"]["pnl"]["realized_gross_usd"], -12)
        self.assertEqual(rows["AAPL"]["pnl"]["open_state"], "FLAT")
        self.assertEqual(rows["MSFT"]["pnl"]["realized_gross_usd"], 0)
        self.assertEqual(rows["MSFT"]["pnl"]["realized_state"], "OK")
        self.assertEqual(meta["realized_value_rows"], 2)

    def test_missing_basis_never_displays_known_partial_amount_as_total(self):
        report = self.report({"AAPL": self.closed(99, realized_state="INCOMPLETE", matched_gross_usd=99)})
        rows, meta = self.attach({"AAPL": {}}, report, [])
        self.assertIsNone(rows["AAPL"]["pnl"]["realized_gross_usd"])
        self.assertNotIn("matched_gross_usd", rows["AAPL"]["pnl"])
        self.assertEqual(meta["incomplete_rows"], 1)

    def test_historical_and_manual_holdings_only_extend_copied_presentation(self):
        symbols = {"AAPL": {"signal": -1, "debug": {"score": 20}}}
        original = copy.deepcopy(symbols)
        report = self.report({"MSFT": self.closed(13)})
        positions = [{"symbol": "AEP", "qty": "2", "avg_entry_price": "80", "unrealized_pl": "3"}]
        rows, _ = self.attach(symbols, report, positions)
        self.assertEqual(symbols, original)
        self.assertEqual(set(rows), {"AAPL", "AEP", "MSFT"})
        self.assertEqual(rows["AEP"]["action"], "POSISJON")
        self.assertEqual(rows["MSFT"]["action"], "HISTORIKK")
        self.assertTrue(rows["MSFT"]["display_only"])
        self.assertIsNone(rows["MSFT"]["signal"])

    def test_aliases_match_without_duplicate_crypto_row(self):
        report = self.report({"BTCUSD": self.closed(-1.5)})
        positions = [{"symbol": "BTCUSD", "asset_class": "crypto", "qty": ".1", "unrealized_pl": "5"}]
        rows, _ = self.attach({"BTC/USD": {}}, report, positions, crypto_symbols=["BTC/USD"])
        self.assertEqual(list(rows), ["BTC/USD"])
        self.assertEqual(rows["BTC/USD"]["pnl"]["realized_gross_usd"], -1.5)
        self.assertEqual(rows["BTC/USD"]["pnl"]["unrealized_usd"], 5)

    def test_pending_stale_and_future_reports_cannot_show_a_known_profit(self):
        for report in (
            self.report({"AAPL": self.closed(100)}, status="PENDING"),
            self.report({"AAPL": self.closed(100)}, asof=(self.now-timedelta(minutes=12)).isoformat()),
            self.report({"AAPL": self.closed(100)}, asof=(self.now+timedelta(seconds=1)).isoformat()),
        ):
            rows, meta = self.attach({"AAPL": {}}, report, [])
            self.assertIsNone(rows["AAPL"]["pnl"]["realized_gross_usd"])
            self.assertNotEqual(meta["status"], "OK")

    def test_stale_or_unreconciled_positions_do_not_claim_flat_or_open_profit(self):
        for positions in ([], [{"symbol": "AAPL", "qty": "1", "unrealized_pl": "20"}]):
            rows, _ = self.attach({"AAPL": {}}, self.report(), positions, positions_reconciled=False)
            self.assertEqual(rows["AAPL"]["pnl"]["open_state"], "STALE")
            rows, _ = dashboard_symbol_pnl({"AAPL": {}}, self.report(), positions,
                                          self.now-timedelta(seconds=16), now=self.now)
            self.assertEqual(rows["AAPL"]["pnl"]["open_state"], "STALE")
            self.assertIsNone(rows["AAPL"]["pnl"]["unrealized_usd"])

    def test_invalid_snapshot_and_nonfinite_amounts_remain_unknown(self):
        for positions in (None, {}, [{"symbol": "AAPL", "qty": "nan"}],
                          [{"symbol": "AAPL", "qty": "1", "unrealized_pl": "nan"}]):
            rows, _ = self.attach({"AAPL": {}}, self.report(), positions)
            self.assertEqual(rows["AAPL"]["pnl"]["open_state"], "UNAVAILABLE")
            self.assertIsNone(rows["AAPL"]["pnl"]["unrealized_usd"])

    def test_usd_valuation_and_signed_short_result_are_not_reinterpreted(self):
        positions = [{"symbol": "AAPL", "qty": "-2", "side": "short", "currency": "EUR",
                      "unrealized_pl": "70", "usd": {"unrealized_pl": "75", "unrealized_plpc": ".05"}}]
        rows, _ = self.attach({"AAPL": {}}, self.report(), positions)
        self.assertEqual(rows["AAPL"]["pnl"]["unrealized_usd"], 75)
        positions[0].pop("usd")
        rows, _ = self.attach({"AAPL": {}}, self.report(), positions)
        self.assertIsNone(rows["AAPL"]["pnl"]["unrealized_usd"])

    def test_extra_history_rows_are_bounded_and_compact_status_keeps_result(self):
        report = self.report({f"TEST{i}": self.closed(-i) for i in range(205)})
        rows, meta = self.attach({}, report, [])
        self.assertEqual(len(rows), 200)
        self.assertEqual(meta["history_rows_omitted"], 5)
        status = compact_status({"symbols": rows, "symbol_pnl": meta})
        self.assertEqual(status["symbols"], rows)
        self.assertEqual(status["symbol_pnl"], meta)


if __name__ == "__main__":
    unittest.main()
