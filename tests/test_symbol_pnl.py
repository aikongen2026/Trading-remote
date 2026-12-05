"""Accounting regressions for the read-only per-symbol result column."""
import unittest
from datetime import UTC, datetime, timedelta

from symbol_pnl import build_realized_report, canonical_symbol, position_quantities


class SymbolPnlTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 18, tzinfo=UTC)
        self.start = self.now - timedelta(days=35)

    def fill(self, identity, side, qty, price, days=0, symbol="AAPL", seconds=0):
        return {"id": identity, "activity_type": "FILL", "symbol": symbol,
                "side": side, "qty": str(qty), "price": str(price),
                "transaction_time": (self.now - timedelta(days=days, seconds=seconds)).isoformat()}

    def report(self, rows, positions=None, **kwargs):
        return build_realized_report(rows, [] if positions is None else positions,
                                     asof=self.now, history_since=self.start, **kwargs)

    def test_both_gains_and_losses_are_counted_from_completed_sales(self):
        rows = [self.fill("b", "buy", 2, 100, 3), self.fill("s1", "sell", 1, 110, 2),
                self.fill("s2", "sell", 1, 95, 1)]
        row = self.report(rows)["symbols"]["AAPL"]
        self.assertEqual(row["realized_state"], "OK")
        self.assertEqual(row["realized_gross_usd"], 5)
        self.assertEqual(row["closed_count"], 2)

    def test_per_sale_gross_only_when_entire_symbol_verified(self):
        rows=[self.fill("b","buy",2,100,3),self.fill("s1","sell",1,110,2),self.fill("s2","sell",1,95,1)]
        report=self.report(rows,include_sales=True)
        self.assertEqual(report["sales"]["s1"]["gross_usd"],10)
        self.assertEqual(report["sales"]["s2"]["gross_usd"],-5)
        self.assertNotIn("sales",self.report(rows))
        self.assertEqual(self.report(rows,positions=[{"symbol":"AAPL","qty":"2"}],include_sales=True)["sales"],{})

    def test_fifo_partial_lots_and_fractional_quantities(self):
        rows = [self.fill("b1", "buy", "1.2", 100, 5), self.fill("b2", "buy", ".8", 110, 4),
                self.fill("s", "sell", "1.5", 120, 1)]
        report = self.report(rows, [{"symbol": "AAPL", "qty": ".5", "side": "long"}])
        self.assertEqual(report["symbols"]["AAPL"]["realized_gross_usd"], 27)

    def test_earlier_buy_basis_available_but_only_last_seven_days_sales_count(self):
        rows = [self.fill("b", "buy", 2, 100, 30), self.fill("s0", "sell", 1, 200, 8),
                self.fill("s1", "sell", 1, 90, 1)]
        self.assertEqual(self.report(rows)["symbols"]["AAPL"]["realized_gross_usd"], -10)

    def test_old_opening_inventory_is_not_repriced_to_recent_buy(self):
        rows = [self.fill("new_buy", "buy", 5, 100, 5), self.fill("sell", "sell", 2, 120, 1)]
        row = self.report(rows, [{"symbol": "AAPL", "qty": "13"}])["symbols"]["AAPL"]
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])
        self.assertEqual(row["missing_basis_qty"], 2)

    def test_unknown_opening_inventory_cannot_create_partial_total(self):
        rows = [self.fill("b", "buy", 2, 100, 5), self.fill("s", "sell", 5, 120, 1)]
        row = self.report(rows)["symbols"]["AAPL"]
        self.assertEqual(row["missing_basis_qty"], 3)
        self.assertEqual(row["matched_qty"], 2)
        self.assertIsNone(row["realized_gross_usd"])

    def test_opening_inventory_closed_before_window_allows_later_known_roundtrip(self):
        rows = [self.fill("old_sell", "sell", 3, 100, 20), self.fill("b", "buy", 1, 90, 5),
                self.fill("s", "sell", 1, 95, 1)]
        row = self.report(rows)["symbols"]["AAPL"]
        self.assertEqual(row["realized_gross_usd"], 5)
        self.assertEqual(row["realized_state"], "OK")

    def test_short_cover_does_not_become_long_cost_basis(self):
        rows = [self.fill("short", "sell", 1, 110, 6), self.fill("cover", "buy", 1, 100, 5),
                self.fill("b", "buy", 1, 200, 2), self.fill("s", "sell", 1, 201, 1)]
        row = self.report(rows)["symbols"]["AAPL"]
        self.assertEqual(row["realized_state"], "INCOMPLETE")
        self.assertIsNone(row["realized_gross_usd"])
        self.assertEqual(row["matched_qty"], 1)

    def test_duplicates_out_of_order_and_crypto_aliases(self):
        buy = self.fill("b", "buy", ".1", 100, 2, "BTC/USD")
        sell = self.fill("s", "sell", ".1", 90, 1, "BTCUSD")
        report = self.report([sell, buy, sell])
        self.assertEqual(report["duplicate_fill_ids"], 1)
        self.assertEqual(report["symbols"]["BTCUSD"]["realized_gross_usd"], -1)

    def test_conflicting_duplicate_fill_id_is_not_arbitrarily_chosen(self):
        buy = self.fill("b", "buy", 1, 100, 2)
        altered = {**buy, "price": "200"}
        rows = [buy, altered, self.fill("s", "sell", 1, 110, 1)]
        for ordered in (rows, list(reversed(rows))):
            row = self.report(ordered)["symbols"]["AAPL"]
            self.assertIsNone(row["realized_gross_usd"])
            self.assertIn("CONFLICTING_FILL_ID", row["realized_reason"])

    def test_break_even_is_real_zero_but_no_sales_is_not_zero_profit(self):
        report = self.report([self.fill("b", "buy", 1, 100, 2), self.fill("s", "sell", 1, 100, 1)])
        self.assertEqual(report["symbols"]["AAPL"]["realized_gross_usd"], 0)
        row = self.report([self.fill("b", "buy", 1, 100, 2)], [{"symbol": "AAPL", "qty": "1"}])["symbols"]["AAPL"]
        self.assertEqual(row["realized_state"], "NO_CLOSED_TRADES")
        self.assertIsNone(row["realized_gross_usd"])

    def test_bad_basis_adjustment_and_crypto_coin_fee_remain_unknown(self):
        for kind in ("SPLIT", "ACATS", "JNLS", "CFEE", "FUTURE_UNKNOWN_CODE"):
            with self.subTest(kind=kind):
                rows = [self.fill("b", "buy", 1, 100, 2), self.fill("s", "sell", 1, 110, 1),
                        {"id": "event", "activity_type": kind, "symbol": "AAPL", "date": "2026-11-30"}]
                row = self.report(rows)["symbols"]["AAPL"]
                self.assertIsNone(row["realized_gross_usd"])
                self.assertIn("QUANTITY_OR_BASIS_ADJUSTMENT", row["realized_reason"])

    def test_unallocated_crypto_fee_isolated_to_crypto_and_unclassified(self):
        equities = [dict(self.fill("b", "buy", 1, 100, 2), order_id="ob"),
                    dict(self.fill("s", "sell", 1, 110, 1), order_id="os")]
        crypto = [dict(self.fill("cb", "buy", 1, 100, 2, "ETH/USD"), asset_class="crypto"),
                  dict(self.fill("cs", "sell", 1, 110, 1, "ETHUSD"), asset_class="crypto")]
        unknown = [self.fill("ub", "buy", 1, 100, 2, "MSFT"),
                   self.fill("us", "sell", 1, 110, 1, "MSFT")]
        fee = {"id":"fee", "activity_type":"CFEE", "symbol":None,
               "net_amount":"0", "qty":"-0.001", "date":"2026-11-30"}
        orders = [{"id":"ob", "symbol":"AAPL", "asset_class":"us_equity",
                   "legs":[{"id":"os", "symbol":"AAPL", "asset_class":"us_equity"}]}]
        for rows in (equities+crypto+unknown+[fee], [fee]+unknown+crypto+equities):
            result = self.report(rows, orders=orders)
            self.assertEqual(result["state"], "OK")
            self.assertEqual(result["reason"], "CRYPTO_FEE_SCOPE_INCOMPLETE")
            self.assertEqual(result["unscoped_activity_counts"], {"CFEE":1})
            self.assertEqual(result["symbols"]["AAPL"]["realized_gross_usd"], 10)
            for symbol in ("ETHUSD", "MSFT"):
                row = result["symbols"][symbol]
                self.assertIsNone(row["realized_gross_usd"])
                self.assertEqual(row["realized_state"], "INCOMPLETE")
                self.assertIn("UNALLOCATED_CRYPTO_FEE", row["realized_reason"])

    def test_unallocated_fee_never_infers_equity_from_name_or_conflicting_order(self):
        fee = {"activity_type":"CFEE", "date":"2026-11-30"}
        rows = [dict(self.fill("b", "buy", 1, 100, 2), order_id="ob"),
                dict(self.fill("s", "sell", 1, 110, 1), order_id="os"), fee]
        buy = {"id":"ob", "symbol":"AAPL", "asset_class":"us_equity"}
        sell = {"id":"os", "symbol":"AAPL", "asset_class":"us_equity"}
        for orders in ([], [buy], [buy, dict(sell, symbol="MSFT")],
                       [buy, sell, dict(sell, asset_class="crypto")]):
            row = self.report(rows, orders=orders)["symbols"]["AAPL"]
            self.assertIsNone(row["realized_gross_usd"])
            self.assertIn("UNALLOCATED_CRYPTO_FEE", row["realized_reason"])
        explicit = [dict(r, asset_class="us_equity") for r in rows[:2]]
        self.assertEqual(self.report(explicit+[fee])["symbols"]["AAPL"]["realized_gross_usd"],10)
        mixed = [explicit[0], dict(explicit[1], asset_class="crypto"), fee]
        self.assertIsNone(self.report(mixed, orders=[buy,sell])["symbols"]["AAPL"]["realized_gross_usd"])

    def test_unscoped_noncrypto_adjustment_still_invalidates_account_report(self):
        rows = [dict(self.fill("b","buy",1,100,2),asset_class="us_equity"),
                dict(self.fill("s","sell",1,110,1),asset_class="us_equity")]
        for event in ({"activity_type":"SPLIT"}, {"activity_type":"FUTURE_CODE"},
                      {"activity_type":"CFEE","asset_class":"us_equity"},
                      {"activity_type":"CFEE","activity_sub_type":"CORR"}):
            report = self.report(rows+[dict(event,date="2026-11-30")])
            self.assertEqual(report["state"],"UNAVAILABLE")
            self.assertEqual(report["symbols"],{})

    def test_cash_dividends_and_fees_do_not_create_trade_profit(self):
        rows = [self.fill("b", "buy", 1, 100, 2), self.fill("s", "sell", 1, 110, 1),
                {"activity_type": "DIV", "symbol": "AAPL", "net_amount": "500", "date": "2026-11-30"},
                {"activity_type": "FEE", "net_amount": "-2", "date": "2026-11-30"}]
        row = self.report(rows)["symbols"]["AAPL"]
        self.assertEqual(row["realized_gross_usd"], 10)
        self.assertEqual(row["basis"], "FIFO_GROSS_USD")

    def test_invalid_fill_and_ambiguous_time_never_display_known_total(self):
        for bad in ({"price": "NaN"}, {"qty": "-1"}, {"transaction_time": "2026-11-30"}, {"id": ""}):
            with self.subTest(bad=bad):
                row = self.report([self.fill("b", "buy", 1, 100, 2),
                                   {**self.fill("s", "sell", 1, 110, 1), **bad}])["symbols"]["AAPL"]
                self.assertIsNone(row["realized_gross_usd"])
        same_time = [self.fill("b", "buy", 1, 100, 1), self.fill("s", "sell", 1, 110, 1)]
        self.assertIn("AMBIGUOUS_FILL_ORDER", self.report(same_time)["symbols"]["AAPL"]["realized_reason"])

    def test_stock_dividend_or_malformed_cash_record_invalidates_basis(self):
        for adjustment in ({'activity_type':'DIV','activity_sub_type':'SDIV','net_amount':'0','qty':'2','per_share_amount':'0'},
                           {'activity_type':'DIV','qty':'2'}, {'activity_type':'CSD','qty':'1'},
                           {'activity_type':'ACATC','net_amount':'NaN'}):
            with self.subTest(adjustment=adjustment):
                rows = [self.fill('b', 'buy', 1, 100, 2), self.fill('s', 'sell', 1, 110, 1),
                        {**adjustment, 'symbol':'AAPL', 'date':'2026-11-30'}]
                self.assertEqual(self.report(rows)['symbols']['AAPL']['realized_state'], 'INCOMPLETE')

    def test_documented_cash_dividend_quantity_is_entitlement_not_new_inventory(self):
        # Official NTA example's numeric fields, adapted to this fixture's
        # symbol/date. The dividend itself is excluded from trading gross P/L.
        dividend = {'activity_type':'DIV', 'id':'dividend', 'date':'2026-11-30',
                    'net_amount':'1.02', 'symbol':'AAPL', 'qty':'2', 'per_share_amount':'0.51'}
        for exit_price in (110, 95):
            for optional in (dividend, {k:v for k,v in dividend.items() if k != 'per_share_amount'}):
                rows = [self.fill('b', 'buy', 1, 100, 2), self.fill('s', 'sell', 1, exit_price, 1), optional]
                row = self.report(rows)['symbols']['AAPL']
                self.assertEqual(row['realized_state'], 'OK')
                self.assertEqual(row['realized_gross_usd'], exit_price-100)

    def test_documented_cash_codes_do_not_poison_completed_trade_results(self):
        for kind in ('TRANS', 'ACATC', 'DIVFEE', 'INTTW', 'CGD'):
            with self.subTest(kind=kind):
                cash = {'activity_type':kind, 'net_amount':'-1.02', 'date':'2026-11-30'}
                rows = [self.fill('b', 'buy', 1, 100, 2), self.fill('s', 'sell', 1, 110, 1), cash]
                report = self.report(rows)
                self.assertEqual(report['state'], 'OK')
                self.assertEqual(report['symbols']['AAPL']['realized_gross_usd'], 10)
        cash = {'activity_type':'DIVFEE', 'net_amount':'-.04', 'qty':'2', 'per_share_amount':'-.02',
                'symbol':'AAPL', 'date':'2026-11-30'}
        report = self.report([self.fill('b', 'buy', 1, 100, 2), self.fill('s', 'sell', 1, 110, 1), cash])
        self.assertEqual(report['symbols']['AAPL']['realized_gross_usd'], 10)

    def test_fill_creation_time_cannot_replace_execution_time(self):
        sale = self.fill('s', 'sell', 1, 110, 1)
        sale['created_at'] = sale.pop('transaction_time')
        row = self.report([self.fill('b', 'buy', 1, 100, 2), sale])['symbols']['AAPL']
        self.assertIsNone(row['realized_gross_usd'])
        self.assertIn('INVALID_FILL', row['realized_reason'])

    def test_option_contracts_and_foreign_currency_are_not_counted_as_usd_shares(self):
        for symbol, extra in (('AAPL261218C00200000', {}), ('AAPL', {'asset_class':'us_option'}),
                              ('AAPL', {'currency':'EUR'})):
            with self.subTest(symbol=symbol, extra=extra):
                rows = [{**self.fill('b', 'buy', 1, 5, 2, symbol), **extra},
                        {**self.fill('s', 'sell', 1, 6, 1, symbol), **extra}]
                row = self.report(rows)['symbols'][symbol]
                self.assertIsNone(row['realized_gross_usd'])
                self.assertIn('UNSUPPORTED_INSTRUMENT_OR_CURRENCY', row['realized_reason'])

    def test_busted_or_corrected_fill_cannot_report_a_confirmed_profit(self):
        for field in ('execution_type', 'type', 'event'):
            for flag in ('trade_bust', 'trade_correct'):
                with self.subTest(field=field, flag=flag):
                    rows = [{**self.fill('b', 'buy', 1, 100, 2), field:flag},
                            {**self.fill('s', 'sell', 1, 110, 1), field:flag}]
                    row = self.report(rows)['symbols']['AAPL']
                    self.assertIsNone(row['realized_gross_usd'])
                    self.assertEqual(row['realized_state'], 'INCOMPLETE')
                    self.assertIn('EXECUTION_CORRECTION_UNRESOLVED', row['realized_reason'])

    def test_incomplete_history_or_position_snapshot_is_unavailable(self):
        for kwargs in ({"history_complete": False}, {"positions_reconciled": False}):
            self.assertEqual(self.report([], **kwargs)["state"], "UNAVAILABLE")
        self.assertEqual(build_realized_report([], None, asof=self.now, history_since=self.start)["state"], "UNAVAILABLE")
        self.assertEqual(build_realized_report([], [], asof=self.now, history_since=self.now-timedelta(days=7))["state"], "UNAVAILABLE")

    def test_future_and_older_records_are_not_imported_into_window(self):
        rows = [self.fill("old", "sell", 1, 1, 40), self.fill("future", "buy", 1, 999, -1),
                self.fill("b", "buy", 1, 100, 2), self.fill("s", "sell", 1, 110, 1)]
        self.assertEqual(self.report(rows)["symbols"]["AAPL"]["realized_gross_usd"], 10)

    def test_position_shape_and_short_quantity_are_explicit(self):
        self.assertIsNone(position_quantities([{"symbol": "AAPL", "qty": "nan"}]))
        self.assertIsNone(position_quantities([{"symbol": "AAPL", "qty": "1"}, {"symbol": "AAPL", "qty": "2"}]))
        self.assertEqual(position_quantities([{"symbol": "AAPL", "qty": "2", "side": "short"}])["AAPL"], -2)
        self.assertEqual(canonical_symbol(" btc/usd "), "BTCUSD")


class BrokerPnlSnapshotTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        from broker_history import BrokerHistory
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.history = BrokerHistory(self.temp.name)
        self.now = datetime(2026, 12, 1, 18, tzinfo=UTC)
        self.rows = [
            {"id": "b", "activity_type": "FILL", "symbol": "AAPL", "side": "buy", "qty": "1", "price": "100", "transaction_time": (self.now-timedelta(days=2)).isoformat()},
            {"id": "s", "activity_type": "FILL", "symbol": "AAPL", "side": "sell", "qty": "1", "price": "110", "transaction_time": (self.now-timedelta(days=1)).isoformat()},
        ]

    def sync(self, positions, activities=None):
        from unittest.mock import Mock, patch
        api = Mock()
        api.positions.side_effect = positions
        with patch('trade_export._fetch_orders', return_value=[]), patch('trade_export._fetch_activities', return_value=self.rows if activities is None else activities):
            self.history.sync(api, self.now)
        return api

    def test_specific_activity_endpoint_only_enriches_exact_missing_fields(self):
        from unittest.mock import Mock,patch
        from types import SimpleNamespace
        from pnl_activity_recovery import ActivityRecovery
        api=Mock()
        api.cfg=SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets')
        missing={**self.rows[1],'price':None}
        api._req.return_value=[self.rows[1],{**self.rows[0],'id':'other'}]
        rows=[self.rows[0],missing]
        repair=ActivityRecovery()
        effective,diag=repair.enrich(api,rows,self.now,clock=lambda:1)
        self.assertEqual(effective,self.rows)
        self.assertEqual(diag['enriched_rows'],1)
        self.assertIsNone(missing['price'])
        self.assertEqual(api._req.call_args.args[:2],('GET','https://paper-api.alpaca.markets/v2/account/activities/FILL'))
        api._req.reset_mock()
        self.assertEqual(repair.enrich(api,rows,self.now,clock=lambda:2)[0],self.rows)
        api._req.assert_not_called()
        changed=[self.rows[0],{**missing,'qty':'2'}]
        effective,diag=repair.enrich(api,changed,self.now,clock=lambda:3)
        self.assertEqual(effective,changed)
        self.assertEqual(diag['conflicts'],1)
        api.cfg.paper=False
        effective,diag=repair.enrich(api,rows,self.now,clock=lambda:4)
        self.assertEqual(effective,rows)
        self.assertEqual(diag['state'],'PAPER_ENDPOINT_UNVERIFIED')

    def test_missing_fee_never_invents_scope_and_conflicting_duplicates_fail(self):
        from unittest.mock import Mock
        from types import SimpleNamespace
        from pnl_activity_recovery import ActivityRecovery,input_diagnostics
        from trade_export import _fetch_activities
        api=Mock()
        api.cfg=SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets')
        fee={'id':'fee','activity_type':'CFEE','qty':'-.01','symbol':None,'net_amount':'0'}
        api._req.return_value=[{**fee,'symbol':'BTCUSD','qty':'-.02'}]
        effective,diag=ActivityRecovery().enrich(api,[fee],self.now)
        self.assertEqual(effective,[fee])
        self.assertEqual(diag['conflicts'],1)
        self.assertEqual(input_diagnostics(effective)['crypto_fee_field_coverage']['with_symbol'],0)
        api._req.return_value=[self.rows[0],{**self.rows[0],'price':'999'}]
        with self.assertRaisesRegex(RuntimeError,'conflicting duplicate ID'):
            _fetch_activities(api,self.now-timedelta(days=35),self.now)

    def test_cached_read_is_network_free_and_snapshot_matches_stable_positions(self):
        api = self.sync([[], []])
        result = self.history.symbol_pnl_snapshot(self.now)
        self.assertEqual(result['status'], 'OK')
        self.assertEqual(result['by_symbol']['AAPL']['realized_gross_usd'], 10)
        self.history.symbol_pnl_snapshot(self.now)
        self.assertEqual(api.positions.call_count, 2)
        result['by_symbol']['AAPL']['realized_gross_usd'] = 999
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)['by_symbol']['AAPL']['realized_gross_usd'], 10)

    def test_backfill_preserves_equity_results_with_unallocated_crypto_fee(self):
        from unittest.mock import Mock, patch
        api = Mock()
        api.positions.return_value = []
        rows = [dict(row, order_id="order-"+row["id"]) for row in self.rows]
        rows.append({"id":"fee","activity_type":"CFEE","date":"2026-11-30",
                     "symbol":None,"qty":"-0.01","net_amount":"0"})
        orders = [{"id":"order-"+row["id"],"symbol":"AAPL","asset_class":"us_equity"}
                  for row in self.rows]
        with patch("trade_export._fetch_orders", return_value=orders), patch(
                "trade_export._fetch_activities", return_value=rows):
            self.history.sync(api, self.now)
        result = self.history.symbol_pnl_snapshot(self.now)
        self.assertEqual(result["status"],"OK")
        self.assertEqual(result["reason"],"CRYPTO_FEE_SCOPE_INCOMPLETE")
        self.assertEqual(result["unscoped_activity_counts"],{"CFEE":1})
        self.assertEqual(result["by_symbol"]["AAPL"]["realized_gross_usd"],10)

    def test_archived_order_ids_recover_equity_class_without_guessing(self):
        import sqlite3,json
        from unittest.mock import Mock,patch
        api=Mock()
        api.positions.return_value=[]
        rows=[dict(row,order_id="order-"+row["id"]) for row in self.rows]
        with sqlite3.connect(self.history.path) as db,db:
            for row in rows:
                order={"id":row["order_id"],"symbol":"AAPL","asset_class":"us_equity"}
                db.execute("INSERT INTO orders VALUES(?,?)",(order["id"],json.dumps(order)))
        rows.append({"id":"fee","activity_type":"CFEE","date":"2026-11-30"})
        with patch("trade_export._fetch_orders",return_value=[]),patch("trade_export._fetch_activities",return_value=rows):
            self.history.sync(api,self.now)
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)["by_symbol"]["AAPL"]["realized_gross_usd"],10)
        self.assertEqual(self.history._sale_pnl["s"]["gross_usd"],10)

    def test_exit_audit_exact_order_identity_and_invalidation(self):
        import sqlite3
        from pathlib import Path
        from unittest.mock import Mock,patch
        from broker_history import BrokerHistory
        rows=[dict(row,order_id="order-"+row["id"]) for row in self.rows]
        with sqlite3.connect(Path(self.temp.name)/"learning_v3.sqlite") as db,db:
            db.execute("CREATE TABLE decisions(symbol,ts,order_id,event_type,exit_reason,held_sec)")
            db.execute("CREATE INDEX idx_decisions_sym_ts ON decisions(symbol,ts)")
            db.execute("INSERT INTO decisions VALUES(?,?,?,?,?,?)",("AAPL",rows[1]["transaction_time"],"order-s","EXIT_REQUEST","MAX_HOLD",1801))
        self.sync([[],[]],rows)
        self.assertEqual(self.history._exit_audit["by_symbol"]["AAPL"]["MAX_HOLD"]["gross_usd"],10)
        marker={"id":"s","side":"sell","price":110,"qty":1,"fill_epoch":datetime.fromisoformat(rows[1]["transaction_time"]).timestamp()}
        with patch.dict(BrokerHistory._instances,{self.history.path:self.history}):
            BrokerHistory.chart_sales(self.temp.name,"AAPL",[marker],self.now.timestamp())
            self.assertEqual(marker["realized_gross_usd"],10)
            self.history.ingest({"stream":"trade_updates","data":{"event":"fill","execution_id":"new","order":{"id":"new-order","symbol":"AAPL"}}})
            self.assertEqual(self.history.symbol_pnl_snapshot(self.now)["status"],"PENDING")
            marker.pop("realized_gross_usd")
            BrokerHistory.chart_sales(self.temp.name,"AAPL",[marker],self.now.timestamp())
            self.assertNotIn("realized_gross_usd",marker)

    def test_quantity_change_or_same_quantity_boundary_roundtrip_is_pending(self):
        self.sync([[], [{"symbol": "AAPL", "qty": "1"}]])
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)['status'], 'PENDING')
        rows = self.rows + [{**self.rows[0], 'id':'b2', 'transaction_time':self.now.isoformat()},
                            {**self.rows[1], 'id':'s2', 'transaction_time':self.now.isoformat()}]
        self.sync([[], []], rows)
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)['status'], 'PENDING')
        self.assertFalse(self.history.symbol_pnl_snapshot(self.now)['by_symbol'])

    def test_incoming_fill_while_snapshot_is_captured_invalidates_it(self):
        from unittest.mock import Mock, patch
        api = Mock()
        api.positions.return_value = []
        def activities(*args):
            self.history.ingest({'stream':'trade_updates','data':{'event':'fill','execution_id':'racing',
                'timestamp':self.now.isoformat(),'qty':'1','price':'100',
                'order':{'id':'racing-order','symbol':'AAPL'}}})
            return self.rows
        with patch('trade_export._fetch_orders',return_value=[]), patch('trade_export._fetch_activities',side_effect=activities):
            self.history.sync(api, self.now)
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)['status'], 'PENDING')

    def test_failed_position_read_preserves_archive_but_withholds_old_pnl(self):
        self.sync([[], []])
        self.sync([RuntimeError('offline'), []])
        result = self.history.symbol_pnl_snapshot(self.now)
        self.assertEqual(result['status'], 'UNAVAILABLE')
        self.assertEqual(result['last_success_at'], self.now.isoformat())
        self.assertFalse(result['by_symbol'])
        self.assertTrue(self.history.summary()['sync_complete'])

    def test_stale_or_failed_history_cannot_be_displayed_as_current(self):
        from unittest.mock import Mock, patch
        self.sync([[], []])
        result = self.history.symbol_pnl_snapshot(self.now+timedelta(minutes=11))
        self.assertEqual(result['status'], 'STALE')
        self.assertFalse(result['by_symbol'])
        with patch('trade_export._fetch_orders',side_effect=RuntimeError('offline')):
            with self.assertRaises(RuntimeError):
                self.history.sync(Mock(), self.now)
        self.assertEqual(self.history.symbol_pnl_snapshot(self.now)['status'], 'UNAVAILABLE')


if __name__ == "__main__":
    unittest.main()
