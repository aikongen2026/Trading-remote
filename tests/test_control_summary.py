import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import control_server as cs
import control_summary as cu

STATUS = {"crypto_trend_paper": {"killed": False, "owned": [], "last_event": {"event": "DECISION", "at": "2026-12-18T00:14:47Z", "api_key": "SECRET"}},
          "trend_shadow": {"days": 5, "last": {"stock_day": "2026-12-17"}}, "orders": [{"id": "secret-order"}]}
ORDERS = [{"id": "SECRETID", "client_order_id": "tbp-ctrend-BTC-1", "symbol": "BTC/USD", "side": "buy", "status": "filled", "qty": "0.1"},
          {"id": "x", "client_order_id": "abc", "symbol": "AAPL", "status": "rejected"},
          {"id": "y", "symbol": "MSFT", "status": "new"}]


class ControlSummaryTests(unittest.TestCase):
    def test_build_whitelists_and_groups(self):
        out = cu.build_control_summary(STATUS, lambda since: ORDERS, lambda: [{"symbol": "IEF", "qty": "22", "asset_id": "SECRETID"}],
                                       datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(len(out["orders_24h"]["rejected"]), 1)
        self.assertEqual(len(out["orders_24h"]["pending"]), 1)
        self.assertEqual(out["orders_24h"]["filled"][0]["source"], "tbp-ctrend")
        self.assertEqual(out["crypto_trend_paper"]["last_event"]["event"], "DECISION")
        text = str(out)
        for bad in ("SECRET", "secret-order", "api_key"):
            self.assertNotIn(bad, text)

    def test_trade_counts_split_and_totals(self):
        now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        allo = [{"symbol": "BTC/USD", "side": "buy", "status": "filled", "filled_at": "2026-12-18T01:00:00Z"},
                {"symbol": "ETHUSD", "asset_class": "crypto", "side": "sell", "status": "filled", "filled_at": "2026-12-15T01:00:00Z"},
                {"symbol": "IEF", "side": "buy", "status": "filled", "filled_at": "2026-12-14T15:01:00Z"},
                {"symbol": "AEP", "side": "buy", "status": "filled", "filled_at": "2026-11-01T15:01:00Z"},
                {"symbol": "AEP", "status": "rejected", "submitted_at": "2026-12-18T01:00:00Z"}]
        out = cu.build_control_summary(STATUS, lambda since: [], lambda: [{"symbol": "IEF"}, {"symbol": "BTC/USD"}], now,
                                       fetch_all_orders=lambda: allo)
        self.assertEqual(out["trades"]["crypto"], {"today": 1, "week": 2, "total": 2, "buys": 1, "sells": 1})
        self.assertEqual(out["trades"]["stocks"]["total"], 2)
        self.assertEqual(out["trades"]["stocks"]["week"], 1)
        self.assertEqual(out["open_positions"], {"stocks": 1, "crypto": 1, "total": 2})

    def test_fetch_all_orders_pages(self):
        calls = []
        def req(params):
            calls.append(dict(params))
            if "until" not in params:
                return [{"submitted_at": "2026-12-%02dT00:00:00Z" % (1 + i % 28)} for i in range(500)]
            return [{"submitted_at": "2026-01-01T00:00:00Z"}]
        self.assertEqual(len(cu.fetch_all_orders(req)), 501)
        self.assertEqual(len(calls), 2)

    def test_alpaca_failure_hides_detail(self):
        def boom(since):
            raise RuntimeError("https://x?key=SECRET")
        out = cu.build_control_summary(STATUS, boom, lambda: [])
        self.assertFalse(out["alpaca_ok"])
        self.assertNotIn("SECRET", str(out))

    def test_endpoint_public_get_only(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        for name, value in [("STATUS_PATH", Path(tmp.name) / "status.json"), ("AUTH_REQUIRED", True)]:
            p = patch.object(cs, name, value); p.start(); self.addCleanup(p.stop)
        cs.safe_write_json(cs.STATUS_PATH, STATUS)
        cu._CACHE.update(at=0.0, data=None)
        with patch.object(cu, "build_control_summary", return_value={"ok": True, "read_only": True}):
            c = cs.app.test_client()
            self.assertEqual(c.get("/api/status").status_code, 401)
            self.assertEqual(c.get("/api/kontroll").status_code, 200)
            self.assertEqual(c.post("/api/kontroll").status_code, 405)


if __name__ == "__main__":
    unittest.main()
