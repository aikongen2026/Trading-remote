import json
import tempfile
import unittest
from pathlib import Path

import saxo_fx_shadow as fx


class FxShadowTests(unittest.TestCase):
    def test_decide(self):
        up = [1.0 + i * 0.001 for i in range(70)]
        down = list(reversed(up))
        self.assertEqual(fx.decide(up), "LONG")
        self.assertEqual(fx.decide(down), "FLAT")
        self.assertEqual(fx.decide(up[:10]), "NO_DATA")

    def test_shadow_only_get_and_once_per_day(self):
        calls = []
        up = [1.0 + i * 0.001 for i in range(70)]

        def req(method, path, params=None, **kw):
            calls.append((method, path))
            if path == "/ref/v1/instruments":
                return {"Data": [{"Symbol": params["Keywords"], "Identifier": 7}]}
            if "details" in path:
                return {"MinimumTradeSize": 1}
            return {"Data": [{"CloseBid": c, "CloseAsk": c + 0.0001} for c in up]}

        with tempfile.TemporaryDirectory() as tmp:
            s = fx.FxShadow(Path(tmp), req)
            s.run_once_per_day()
            n = len(calls)
            s.run_once_per_day()
            self.assertEqual(len(calls), n)
            self.assertTrue(all(m == "GET" for m, _ in calls))
            self.assertFalse(any("order" in p for _, p in calls))
            st = json.loads((Path(tmp) / "saxo_fx_shadow.json").read_text())
            self.assertEqual(st["mode"], "SHADOW_NO_ORDERS")
            self.assertEqual(st["pairs"]["EURUSD"]["would_do"], "WOULD_BUY")

    def test_errors_contained(self):
        def boom(*a, **k):
            raise RuntimeError("x")
        with tempfile.TemporaryDirectory() as tmp:
            fx.FxShadow(Path(tmp), boom).run_once_per_day()
            st = json.loads((Path(tmp) / "saxo_fx_shadow.json").read_text())
            self.assertIn("error", st["pairs"]["EURUSD"])

    def test_no_order_code(self):
        src = Path(fx.__file__).read_text()
        for bad in ("POST", "_place_market", "/trade/v2/orders"):
            self.assertNotIn(bad, src.replace('"""', ""))


if __name__ == "__main__":
    unittest.main()
