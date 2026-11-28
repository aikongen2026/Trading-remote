import unittest
from trade_health import quote_health, bar_health, order_activity
from datetime import datetime, timezone

class TradeHealthTests(unittest.TestCase):
    def test_quote_book_and_age(self):
        self.assertTrue(quote_health(10, 11, 90, 100, 30)["fresh"])
        for bid, ask, ts in [(11,10,90),(float("nan"),11,90),(10,11,69),(10,11,103),(10,11,None)]:
            self.assertFalse(quote_health(bid,ask,ts,100,30)["fresh"])
    def test_bar_age(self):
        self.assertTrue(bar_health([{"timestamp": 90}],100,60)["fresh"])
        self.assertFalse(bar_health([{"t": 90}],400,60)["fresh"])
        self.assertFalse(bar_health([],400,60)["fresh"])
    def test_order_counts(self):
        rows=[{"id":"1","created_at":90,"filled_at":95,"status":"filled"},{"id":"2","created_at":90,"status":"new"}]
        result=order_activity(rows+rows,100,True)
        self.assertEqual(result["orders_24h"],2)
        self.assertEqual(result["filled_orders_24h"],1)
        self.assertIsNone(order_activity(rows,100,False)["filled_orders_24h"])
    def test_previous_fill(self):
        result=order_activity([{"id":"1","created_at":90,"filled_at":95,"status":"filled"}],100000,True)
        self.assertEqual(result["filled_orders_24h"],0)
        self.assertIsNotNone(result["last_fill_utc"])
