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


    def test_hidden_incomplete_records_are_reported_even_without_recent_exit(self):
        report = self.report({"HIST": {"realized_state":"INCOMPLETE",
                                          "realized_reason":"MISSING_OPENING_COST_BASIS"},
                              "AAPL":self.closed(-2)})
        rows, meta = self.attach({}, report, [])
        self.assertNotIn("HIST",rows)
        self.assertEqual(meta["report_incomplete_rows"],1)
        self.assertEqual(meta["reconciliation_state"],"INCOMPLETE")
        self.assertEqual(meta["realized_value_rows"],1)
        self.assertEqual(meta["positions_status"],"OK")
        self.assertEqual(meta["open_unverified_rows"],0)

    def test_read_only_supervisor_checks_coverage_and_freshness_not_transport_ok(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from trading_intelligence_v6 import supervise
        from symbol_pnl_view import reconciliation_health
        _, good=self.attach({},self.report(),[])
        variants=[
            (good,"OK"),
            ({**good,"incomplete_rows":2},"INCOMPLETE"),
            ({**good,"report_incomplete_rows":1},"INCOMPLETE"),
            ({**good,"history_rows_omitted":1},"INCOMPLETE"),
            ({**good,"reason":"CRYPTO_FEE_SCOPE_INCOMPLETE"},"INCOMPLETE"),
            ({**good,"asof":(self.now-timedelta(minutes=12)).isoformat()},"STALE"),
            ({"status":"OK","asof":self.stamp},"UNAVAILABLE"),
        ]
        for meta,state in variants:
            with self.subTest(state=state,meta=meta), tempfile.TemporaryDirectory() as folder:
                self.assertEqual(reconciliation_health(meta,self.now),state)
                root=Path(folder)
                (root/"status.json").write_text(json.dumps({"paper":True,"auth_ok":True,
                    "last_update":self.stamp,"symbol_pnl":meta,"symbols":{}}))
                with patch("resource_policy.disk_budget",return_value={"telemetry_allowed":False,
                           "small_research_allowed":False}), patch("memory_runtime.memory_snapshot",
                           return_value={"cgroup_working_set_headroom_bytes":256*1048576}):
                    result=supervise(root,self.now.timestamp())
                self.assertEqual("PNL_NOT_VERIFIED" in result["alerts"],state!="OK")

    def test_cash_only_crypto_fee_does_not_invalidate_gross_inventory(self):
        from symbol_pnl import build_realized_report
        from pnl_activity_recovery import missing_fields
        b={"id":"buy","activity_type":"FILL","symbol":"BTCUSD","asset_class":"crypto",
           "transaction_time":(self.now-timedelta(days=2)).isoformat(),
           "side":"buy","qty":"1","price":"100"}
        s={**b,"id":"sell","side":"sell","price":"110",
           "transaction_time":(self.now-timedelta(days=1)).isoformat()}
        fee={"id":"cash_fee","activity_type":"CFEE","currency":"USD",
             "net_amount":"-0.25","status":"executed","date":self.now.date().isoformat()}
        def report(extra):
            return build_realized_report([b,s,extra],[],asof=self.now,
                       history_since=self.now-timedelta(days=35))
        good=report(fee)
        self.assertEqual(good["symbols"]["BTCUSD"]["realized_gross_usd"],10)
        self.assertFalse(missing_fields(fee))
        self.assertEqual(good["cash_crypto_fee_count"],1)
        for bad in ({**fee,"qty":"-0.001"},{**fee,"currency":"ETH"},
                    {**fee,"status":"pending"},{**fee,"net_amount":"0"}):
            self.assertIsNone(report(bad)["symbols"]["BTCUSD"]["realized_gross_usd"])
            self.assertTrue(missing_fields(bad))
        coin={**fee,"symbol":"BTCUSD","qty":"-0.001","price":"100","net_amount":"0"}
        self.assertIsNone(report(coin)["symbols"]["BTCUSD"]["realized_gross_usd"])

    def test_documented_equity_short_is_read_only_inventory_not_invalid_fill(self):
        from symbol_pnl import build_realized_report
        from pnl_activity_recovery import fill_issues
        short={"id":"s","activity_type":"FILL","symbol":"TEST","asset_class":"us_equity",
               "transaction_time":(self.now-timedelta(days=2)).isoformat(),
               "side":"sell_short","qty":"2","price":"110"}
        cover={**short,"id":"c","side":"buy","qty":"1","price":"100",
               "transaction_time":(self.now-timedelta(days=1)).isoformat()}
        def report(rows,qty,**extra):
            positions=[{"symbol":"TEST","qty":str(qty),"asset_class":"us_equity","side":"short"}] if qty else []
            return build_realized_report(rows,positions,asof=self.now,history_since=self.now-timedelta(days=35),
                                         include_sales=True,**extra)
        self.assertFalse(fill_issues(short))
        opened=report([short],-2)
        self.assertEqual(opened["symbols"]["TEST"]["realized_state"],"NO_CLOSED_TRADES")
        closed=report([short,cover],-1)
        self.assertEqual(closed["symbols"]["TEST"]["realized_gross_usd"],10)
        self.assertEqual(closed["symbols"]["TEST"]["closed_count"],1)
        self.assertEqual(closed["sales"],{})
        unknown=report([cover],-1)["symbols"]["TEST"]
        self.assertEqual(unknown["realized_state"],"INCOMPLETE")
        unclassified={k:v for k,v in short.items() if k!="asset_class"}
        self.assertIsNone(report([unclassified,cover],-1)["symbols"]["TEST"]["realized_gross_usd"])
        uncertain_cover={k:v for k,v in cover.items() if k!="asset_class"}
        self.assertIsNone(report([short,uncertain_cover],-1)["symbols"]["TEST"]["realized_gross_usd"])
        self.assertIsNone(report([short,{**cover,"asset_class":"crypto"}],-1)["symbols"]["TEST"]["realized_gross_usd"])
        # An exact archived order with the same symbol can supply missing class.
        exact={**uncertain_cover,"order_id":"cover_order"}
        known=report([short,exact],-1,orders=[{"id":"cover_order","symbol":"TEST","asset_class":"us_equity"}])
        self.assertEqual(known["symbols"]["TEST"]["realized_gross_usd"],10)



class OpenMaxAgeTests(unittest.TestCase):
    def test_slow_poll_widens_client_freshness_window(self):
        now = datetime(2026, 12, 24, 11, 0, tzinfo=UTC)
        pos = [{"symbol": "AAA", "qty": "1", "unrealized_pl": "2", "unrealized_plpc": "0.01"}]
        for poll, expected in ((None, 30), (1, 30), (60, 135), (600, 300)):
            display, _ = dashboard_symbol_pnl({"AAA": {"pnl": {}}}, {}, pos, now, now=now, poll_sec=poll)
            self.assertEqual(display["AAA"]["pnl"]["open_max_age_sec"], expected)


if __name__ == "__main__":
    unittest.main()
