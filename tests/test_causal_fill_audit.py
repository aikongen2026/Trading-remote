import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from trade_export import (_trade_ledger, _decision_window, _pre_fill_decision_price,
                          _metric_block, _fetch_orders, _fetch_activities)

T = datetime(2026,10,16,15,0,tzinfo=timezone.utc)

def fill(id, side, qty, price, ts):
    return dict(id=id, symbol="TEST", side=side, qty=qty, price=price,
                transaction_time=ts, order_id=id)

class FillAuditRegression(unittest.TestCase):
    def test_fifo_partial_duplicate_and_unmatched(self):
        rows = [
            fill("s0","sell",1,100,"2026-10-16T14:59:00Z"),
            fill("b1","buy",2,100,"2026-10-16T15:00:00Z"),
            fill("b2","buy",1,101,"2026-10-16T15:01:00Z"),
            fill("s1","sell",2.5,102,"2026-10-16T15:02:00Z"),
            fill("s1","sell",2.5,102,"2026-10-16T15:02:00Z"),
            fill("bad","buy",1,"nan","2026-10-16T15:03:00Z"),
        ]
        cov={}
        trades=_trade_ledger(rows,cov)
        self.assertEqual(len(trades),2)
        self.assertAlmostEqual(sum(t["gross_pnl_usd"] for t in trades),4.5)
        self.assertEqual(cov["unmatched_sell_fills"],1)
        self.assertEqual(cov["unmatched_sell_qty_by_symbol"],{"TEST":1})
        self.assertEqual(cov["unclosed_buy_qty_by_symbol"],{"TEST":0.5})
        self.assertEqual(cov["duplicate_fill_ids"],1)
        self.assertEqual(cov["invalid_fill_rows"],1)

    def test_offsets_sorted_by_actual_instant(self):
        trades=_trade_ledger([
            fill("s","sell",1,102,"2026-10-16T15:01:00Z"),
            fill("b","buy",1,100,"2026-10-16T17:00:00+02:00")])
        self.assertEqual(len(trades),1)
        self.assertEqual(trades[0]["hold_sec"],60)

    def test_future_signal_never_used(self):
        before=dict(symbol="TEST",ts=(T-timedelta(seconds=10)).isoformat(),price=100)
        after=dict(symbol="TEST",ts=(T+timedelta(seconds=1)).isoformat(),price=999)
        self.assertEqual(_decision_window([before,after],"TEST",T)["price"],100)
        self.assertIsNone(_decision_window([after],"TEST",T))
        self.assertEqual(_pre_fill_decision_price(after,T),0)
        self.assertEqual(_pre_fill_decision_price(before,T),100)

    def test_median_excludes_missing_invalid(self):
        rows=[dict(hold_sec=x,gross_pnl_usd=1) for x in (10,30,None,"nan")]
        self.assertEqual(_metric_block(rows)["median_hold_sec"],20)

    def test_bad_api_shape_fails_closed(self):
        api=SimpleNamespace(cfg=SimpleNamespace(trading_base="https://paper-api.alpaca.markets"),
                            _req=lambda *args,**kwargs: {"error":"invalid"})
        for fn in (_fetch_orders,_fetch_activities):
            with self.assertRaisesRegex(RuntimeError,"unexpected response"):
                if fn is _fetch_orders: fn(api,T,until=T+timedelta(days=1))
                else: fn(api,T,T+timedelta(days=1))

if __name__ == "__main__":
    unittest.main()
