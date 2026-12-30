"""Synthetic regressions for the provider's coin-denominated CFEE schema.

The documented legacy symbol has no slash or mandatory asset_class.
A fee's posting timestamp is not the execution time. Gross fill P/L
excludes fees, but the acquired quantity must be reduced on the correct lot.
"""
import unittest
from datetime import UTC, datetime, timedelta
from symbol_pnl import build_realized_report


class ConfirmedCoinFeeTests(unittest.TestCase):
    now = datetime(2026, 1, 20, 18, tzinfo=UTC)
    start = now - timedelta(days=35)
    day = datetime(2026, 1, 18, 12, tzinfo=UTC)

    def fill(self, identity, side, qty, price, minutes, symbol="BTC/USD"):
        return {"id": identity, "activity_type": "FILL", "symbol": symbol,
                "side": side, "qty": str(qty), "price": str(price),
                "transaction_time": (self.day + timedelta(minutes=minutes)).isoformat(),
                "type": "fill", "order_id": "order-" + identity}

    def fee(self, identity="fee", qty="-.0025", price="100", minutes=1,
            symbol="BTCUSD", **overrides):
        row = {"id": identity, "activity_type": "CFEE", "symbol": symbol,
               "qty": str(qty), "price": str(price), "net_amount": "0",
               "currency": "USD", "status": "executed",
               "date": self.day.date().isoformat(),
               "description": "Coin Pair Transaction Fee (Non USD)",
               "created_at": (self.day + timedelta(minutes=minutes)).isoformat()}
        return dict(row, **overrides)

    def report(self, rows, positions=None, **kwargs):
        return build_realized_report(rows, [] if positions is None else positions,
                                     asof=self.now, history_since=self.start,
                                     include_sales=True, **kwargs)

    def roundtrip(self):
        return [self.fill("b", "buy", "1", "100", 0),
                self.fill("s", "sell", ".9975", "110", 5)]

    def test_documented_legacy_symbol_and_same_day_closed_inventory(self):
        for symbol in ("BTC", "ETH"):
            rows = [self.fill("b", "buy", "1", "100", 0, symbol + "/USD"),
                    self.fill("s", "sell", ".9975", "110", 5, symbol + "/USD"),
                    self.fee(symbol=symbol + "USD")]
            report = self.report(list(reversed(rows)))
            row = report["symbols"][symbol + "USD"]
            self.assertEqual(row["realized_state"], "OK")
            self.assertEqual(row["realized_gross_usd"], 9.975)
            self.assertEqual(row["missing_basis_qty"], 0)
            self.assertEqual(report["sales"]["s"]["gross_usd"], 9.975)

    def test_fee_posted_after_same_day_sale_reduces_acquired_quantity(self):
        report = self.report(self.roundtrip() + [self.fee(minutes=60)])
        self.assertEqual(report["symbols"]["BTCUSD"]["realized_gross_usd"], 9.975)

    def test_fee_reduces_matching_buy_not_oldest_unrelated_lot(self):
        rows = [self.fill("a", "buy", "1", "100", 0),
                self.fill("b", "buy", "1", "200", 1),
                self.fee(price="200", minutes=2),
                self.fill("s1", "sell", "1", "120", 3),
                self.fill("s2", "sell", ".9975", "220", 4)]
        result = self.report(rows)
        self.assertEqual(result["symbols"]["BTCUSD"]["realized_gross_usd"], 39.95)
        self.assertEqual(result["sales"]["s1"]["gross_usd"], 20)
        self.assertEqual(result["sales"]["s2"]["gross_usd"], 19.95)

    def test_identical_fee_duplicate_does_not_double_deduct(self):
        fee = self.fee()
        self.assertEqual(self.report(self.roundtrip() + [fee, dict(fee)])
                         ["symbols"]["BTCUSD"]["realized_gross_usd"], 9.975)

    def test_fee_dated_in_eastern_time_just_after_utc_midnight_is_accepted(self):
        # created 00:01 UTC, but Alpaca dates it in US/Eastern: previous calendar day.
        self.day = datetime(2026, 1, 18, 0, tzinfo=UTC)
        eastern = (self.day - timedelta(days=1)).date().isoformat()
        row = self.report(self.roundtrip() + [self.fee(date=eastern)])["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["realized_gross_usd"], 9.975)
        # two days off is still rejected
        far = (self.day - timedelta(days=2)).date().isoformat()
        row = self.report(self.roundtrip() + [self.fee(date=far)])["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "INCOMPLETE")

    def test_fee_price_truncated_to_cents_matches_the_lot(self):
        rows = [self.fill("b", "buy", "100", "4.61846", 0, "UNI/USD"),
                self.fill("s", "sell", "99.75", "5", 5, "UNI/USD"),
                self.fee(symbol="UNIUSD", qty="-.25", price="4.61")]
        row = self.report(rows)["symbols"]["UNIUSD"]
        self.assertEqual(row["realized_state"], "OK")
        # a price that is not the truncation of any buy is still unknown
        rows[2] = self.fee(symbol="UNIUSD", qty="-.25", price="4.70")
        self.assertEqual(self.report(rows)["symbols"]["UNIUSD"]["realized_state"], "INCOMPLETE")

    def test_conflicting_fee_duplicate_does_not_publish_a_number(self):
        fee = self.fee()
        for bad in (dict(fee, qty="-.003"), dict(fee, status="pending"),
                    dict(fee, symbol="ETHUSD")):
            row = self.report(self.roundtrip() + [fee, bad])["symbols"]["BTCUSD"]
            self.assertEqual(row["realized_state"], "INCOMPLETE")
            self.assertIsNone(row["realized_gross_usd"])

    def test_missing_or_malformed_fee_evidence_stays_unknown(self):
        for bad in ({"net_amount": None}, {"net_amount": "-1"},
                    {"currency": "EUR"}, {"status": "pending"},
                    {"created_at": None}, {"price": "101"},
                    {"qty": "-1"}, {"asset_class": "us_equity"},
                    {"created_at": (self.day-timedelta(minutes=1)).isoformat()}):
            row = self.report(self.roundtrip() + [self.fee(**bad)])["symbols"]["BTCUSD"]
            self.assertEqual(row["realized_state"], "INCOMPLETE", bad)
            self.assertIsNone(row["realized_gross_usd"], bad)

    def test_equal_price_buys_without_exact_identity_are_ambiguous(self):
        rows = [self.fill("a", "buy", "1", "100", 0),
                self.fill("b", "buy", "1", "100", 1),
                self.fill("s", "sell", "1.9975", "110", 5),
                self.fee(minutes=2)]
        row = self.report(rows)["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])

    def test_unverified_instrument_and_conflicting_order_metadata_are_unknown(self):
        rows = self.roundtrip() + [self.fee()]
        raw = [dict(x, symbol="BTCUSD") if x.get("activity_type") == "FILL" else x for x in rows]
        self.assertIsNone(self.report(raw)["symbols"]["BTCUSD"]["realized_gross_usd"])
        orders = [{"id": "order-b", "symbol": "BTCUSD", "asset_class": "us_equity"}]
        self.assertIsNone(self.report(rows, orders=orders)["symbols"]["BTCUSD"]["realized_gross_usd"])

    def test_conflicting_duplicate_fill_provenance_never_authorizes_fee_match(self):
        buy, sell = self.roundtrip()
        for changed in (dict(buy, order_id="another-order"),
                        dict(buy, asset_class="us_equity"),
                        dict(buy, symbol="BTCUSD")):
            for pair in ([buy, changed], [changed, buy]):
                row = self.report(pair + [sell, self.fee()])["symbols"]["BTCUSD"]
                self.assertEqual(row["realized_state"], "INCOMPLETE")
                self.assertIsNone(row["realized_gross_usd"])

    def test_explicit_conflicting_price_currency_is_not_usd_evidence(self):
        for field in ("currency", "price_currency"):
            rows = self.roundtrip()
            rows[0] = dict(rows[0], currency="USD", price_currency="USD")
            rows[0][field] = "EUR"
            row = self.report(rows + [self.fee()])["symbols"]["BTCUSD"]
            self.assertEqual(row["realized_state"], "INCOMPLETE")
            self.assertIsNone(row["realized_gross_usd"])

    def test_same_price_order_linked_fees_have_bounded_candidate_comparisons(self):
        class CountedTime(datetime):
            comparisons = 0

            def __ge__(self, other):
                type(self).comparisons += 1
                return super().__ge__(other)

        count = 600
        stamp = CountedTime(2026, 1, 18, 12, 1, tzinfo=UTC)
        rows = []
        for i in range(count):
            rows.append(self.fill("b"+str(i), "buy", "1", "100", 0))
            rows.append(self.fee("f"+str(i), order_id="order-b"+str(i), created_at=stamp))
        rows.append(self.fill("s", "sell", "598.5", "110", 5))
        row = self.report(rows)["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["realized_gross_usd"], 5985)
        # Count comparisons, not CI machine wall-clock time. A full rescan
        # for each fee takes count*count comparisons; indexed lookup is linear.
        self.assertLess(CountedTime.comparisons, count * 50)

    def test_earlier_fully_reconciled_trades_are_not_zero_profit(self):
        rows = self.roundtrip() + [self.fee()]
        later = self.now + timedelta(days=10)
        row = build_realized_report(rows, [], asof=later,
                                    history_since=later-timedelta(days=35))["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "NO_CLOSED_TRADES")
        self.assertIsNone(row["realized_gross_usd"])

    def test_unknown_opening_inventory_is_not_assigned_to_later_buy(self):
        row = self.report(self.roundtrip() + [self.fee()],
                          [{"symbol": "BTC/USD", "qty": "1"}])["symbols"]["BTCUSD"]
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])


if __name__ == "__main__":
    unittest.main()
