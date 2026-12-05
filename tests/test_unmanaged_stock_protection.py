"""Read-only protection diagnostics for unknown positions, including AEP.

No broker order may be sent, cancelled or modified by these tests.
"""
import unittest

from runtime_audit import manual_stop_coverage, supervise_stocks


class ReadOnlyApi:
    def __getattr__(self, name):
        raise AssertionError("Unexpected broker API action: " + name)


class ReadOnlyGuard:
    def __getattr__(self, name):
        raise AssertionError("Unknown holdings cannot be managed: " + name)


class UnmanagedStockTests(unittest.TestCase):
    def run_case(self, extra_open_orders=None, historical_orders=None):
        positions=[{"symbol":"AEP","qty":"2","asset_class":"us_equity",
                    "avg_entry_price":"131.43"}]
        result=supervise_stocks(
            ReadOnlyApi(),positions,historical_orders or [],{},ReadOnlyGuard(),
            {"armed":True,"kill":False,"test_mode":False,
             "broker_bracket_enabled":True},
            {"is_open":True},None,open_orders=extra_open_orders or [])
        self.assertEqual(result["unknown_positions"],["AEP"])
        self.assertEqual(result["actions"],{})
        return result["unmanaged_positions"]["AEP"]

    def test_missing_stop_is_explicit(self):
        self.assertEqual(self.run_case()["protection_status"],"NO_STOP_ORDER")

    def test_open_stop_protects_observed_qty_not_ownership(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"new","qty":"2",
                             "filled_qty":"0","stop_price":"120.0"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_PRESENT")
        self.assertEqual(data["open_stop_qty"],2)

    def test_partial_stop_is_not_safe(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop_limit","status":"new","qty":"1",
                             "filled_qty":"0"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_PARTIAL")

    def test_expired_stop_is_not_counted(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"canceled","qty":"2"}])
        self.assertEqual(data["protection_status"],"NO_STOP_ORDER")

    def test_same_order_in_two_sources_not_double_counted(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"new","qty":"1"},
                            {"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"new","qty":"1"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_PARTIAL")
        self.assertEqual(data["open_stop_qty"],1)

    def test_authoritative_empty_open_orders_ignore_historical_stop(self):
        old = {"id":"s1","symbol":"AEP","side":"sell","type":"stop",
               "status":"accepted","qty":"2","filled_qty":"0"}
        data=self.run_case([], historical_orders=[old])
        self.assertEqual(data["protection_status"],"NO_STOP_ORDER")
        self.assertEqual(data["open_stop_qty"],0)

    def test_fresh_partial_order_is_not_overridden_by_historical_quantity(self):
        old = {"id":"s1","symbol":"AEP","side":"sell","type":"stop",
               "status":"accepted","qty":"2","filled_qty":"0"}
        fresh = {**old,"qty":"1"}
        data=self.run_case([fresh], historical_orders=[old])
        self.assertEqual(data["protection_status"],"STOP_ORDER_PARTIAL")
        self.assertEqual(data["open_stop_qty"],1)

    def test_pending_cancel_is_not_confirmed_protection(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"pending_cancel","qty":"2",
                             "filled_qty":"0"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_UNCERTAIN")

    def test_nonfinite_quantity_is_not_confirmed_protection(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell",
                             "type":"stop","status":"accepted","qty":"NaN",
                             "filled_qty":"0"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_UNCERTAIN")

    def test_missing_or_capped_open_order_snapshot_is_unknown(self):
        for snapshot in (None, [{}] * 500):
            result=manual_stop_coverage("AEP", 2, snapshot)
            self.assertEqual(result["protection_status"],"STOP_ORDER_UNCERTAIN")
            self.assertIsNone(result["open_stop_qty"])

    def test_conflicting_duplicate_order_is_uncertain(self):
        order={"id":"s1","symbol":"AEP","side":"sell","type":"stop",
               "status":"new","qty":"2","filled_qty":"0"}
        data=self.run_case([order,{**order,"status":"canceled"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_UNCERTAIN")

    def test_partially_filled_stop_counts_only_remaining_quantity(self):
        order={"id":"s1","symbol":"AEP","side":"sell","type":"stop",
               "status":"partially_filled","qty":"3","filled_qty":"1"}
        data=self.run_case([order])
        self.assertEqual(data["protection_status"],"STOP_ORDER_PRESENT")
        self.assertEqual(data["open_stop_qty"],2)

    def test_oversized_stop_is_uncertain(self):
        data=self.run_case([{"id":"s1","symbol":"AEP","side":"sell","type":"stop",
                             "status":"new","qty":"3","filled_qty":"0"}])
        self.assertEqual(data["protection_status"],"STOP_ORDER_UNCERTAIN")

    def test_other_symbol_stop_does_not_protect_aep(self):
        data=self.run_case([{"id":"s2","symbol":"AAPL","side":"sell",
                             "type":"stop","status":"new","qty":"2"}])
        self.assertEqual(data["protection_status"],"NO_STOP_ORDER")


if __name__=="__main__":
    unittest.main()
