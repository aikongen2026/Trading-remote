import json
import tempfile
import unittest
from pathlib import Path

from saxo_sim import SaxoSimEngine


class SaxoMarketProbeTests(unittest.TestCase):
    def test_probe_is_read_only_and_runs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = SaxoSimEngine(tmp)
            calls = []

            def fake(method, path, **kw):
                calls.append((method, path))
                if path == "/ref/v1/instruments":
                    return {"Data": [{"Identifier": 1, "Symbol": "X:xnas", "ExchangeId": "NASDAQ", "CurrencyCode": "USD"}]}
                return {"Quote": {"MarketState": "Closed", "PriceTypeBid": "Indicative", "DelayedByMinutes": 15, "Bid": 1, "Ask": 2}}

            eng._request = fake
            eng._probe_markets_once()
            eng._probe_markets_once()
            self.assertTrue(calls)
            self.assertTrue(all(m == "GET" for m, _ in calls))
            self.assertFalse(any("orders" in p for _, p in calls))
            data = json.loads((Path(tmp) / "saxo_market_probe.json").read_text())
            self.assertEqual(data["found"]["AAPL"]["delayed_minutes"], 15)
            n = len(calls)
            eng._probe_markets_once()
            self.assertEqual(len(calls), n)

    def test_probe_errors_are_contained(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = SaxoSimEngine(tmp)

            def boom(*a, **k):
                raise RuntimeError("x")

            eng._request = boom
            eng._probe_markets_once()
            data = json.loads((Path(tmp) / "saxo_market_probe.json").read_text())
            self.assertTrue(data["found"]["AAPL"]["status"].startswith("ERROR"))


if __name__ == "__main__":
    unittest.main()


class SaxoAliasTests(unittest.TestCase):
    def test_aker_bp_and_subsea7_resolve_via_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = SaxoSimEngine(tmp)
            eng.symbols = ["AKRBP", "SUBC"]
            seen = []

            def fake(method, path, **kw):
                kw_word = kw["params"]["Keywords"]
                seen.append(kw_word)
                rows = {
                    "AKER BP": {"Identifier": 11, "Symbol": "AKERBP:xosl", "Description": "Aker BP ASA"},
                    "SUBSEA 7": {"Identifier": 22, "Symbol": "SUBC:xosl", "Description": "Subsea 7 SA"},
                }
                row = rows.get(kw_word)
                if not row:
                    return {"Data": []}
                row.update(AssetType="Stock", CurrencyCode="NOK", ExchangeId="OSLO", ExchangeCountry="NO")
                return {"Data": [row]}

            eng._request = fake
            eng._discover_instruments()
            self.assertEqual(eng.instrument_cache["AKRBP"]["uic"], 11)
            self.assertEqual(eng.instrument_cache["SUBC"]["uic"], 22)
            self.assertTrue(all(isinstance(k, str) for k in seen))
