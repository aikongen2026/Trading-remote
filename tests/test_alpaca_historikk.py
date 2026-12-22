import unittest

import alpaca_historikk as ah

HIST = {"timestamp": [1764547200, 1764633600, 1764720000, 1764806400], "equity": [100000, 105000, 94500, 0]}
ORDERS = [{"id": "SECRETID", "client_order_id": "tbp-aep-1", "symbol": "AEP", "side": "buy", "status": "filled",
           "qty": "2", "filled_at": "2026-10-01T14:00:00Z", "submitted_at": "2026-10-01T14:00:00Z", "account_number": "PA123"},
          {"id": "y", "client_order_id": "manual", "symbol": "AEP", "side": "buy", "status": "filled",
           "filled_at": "2026-09-01T14:00:00Z", "submitted_at": "2026-09-01T14:00:00Z"},
          {"symbol": "MSFT", "status": "rejected", "submitted_at": "2026-12-01T00:00:00Z"}]


class HistorikkTests(unittest.TestCase):
    def test_equity_summary(self):
        s = ah.equity_summary(ah.equity_series(HIST))
        self.assertEqual(s["start_equity"], 100000)
        self.assertEqual(s["last_equity"], 94500)
        self.assertEqual(s["peak_equity"], 105000)
        self.assertEqual(s["max_drawdown_pct"], -10.0)

    def test_build_whitelists_and_finds_aep(self):
        out = ah.build(lambda: HIST, lambda: ORDERS)
        self.assertEqual(len(out["orders"]["aep_filled"]), 2)
        self.assertEqual(out["orders"]["oldest_order"], "2026-09-01T14:00:00Z")
        text = str(out)
        for bad in ("SECRETID", "PA123", "account_number", "client_order_id"):
            self.assertNotIn(bad, text)

    def test_errors_do_not_leak(self):
        def boom():
            raise RuntimeError("https://x?key=SECRET")
        out = ah.build(boom, lambda: [])
        self.assertEqual(out["equity_error"], "RuntimeError")
        self.assertNotIn("SECRET", str(out))


if __name__ == "__main__":
    unittest.main()
