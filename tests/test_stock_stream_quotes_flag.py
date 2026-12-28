import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import feature_flags as ff
from intelligence_engine import IntelligenceEngine

ROOT = Path(__file__).resolve().parent.parent
SYMS = ["SPY", "AAPL"]


class FakeSocket:
    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []

    def recv(self):
        return self.replies.pop(0)

    def send(self, raw):
        self.sent.append(json.loads(raw))


def engine_for(control):
    d = tempfile.mkdtemp()
    if control is not None:
        (Path(d) / "control.json").write_text(json.dumps(control), encoding="utf-8")
    e = object.__new__(IntelligenceEngine)
    e.state_dir = d
    return e


class StockStreamQuotesTests(unittest.TestCase):
    def test_off_by_default_and_only_true_turns_on(self):
        self.assertFalse(engine_for(None)._stock_stream_quotes_on())
        self.assertFalse(engine_for({})._stock_stream_quotes_on())
        self.assertFalse(engine_for({"stock_stream_quotes_enabled": "yes"})._stock_stream_quotes_on())
        self.assertFalse(engine_for({"stock_stream_quotes_enabled": False})._stock_stream_quotes_on())
        self.assertTrue(engine_for({"stock_stream_quotes_enabled": True})._stock_stream_quotes_on())

    def _handshake(self, quotes_on, sub):
        e = engine_for(None)
        ws = FakeSocket(['[{"T":"success","msg":"connected"}]', '[{"T":"success","msg":"authenticated"}]', json.dumps([sub])])
        # _stock_stream_handshake reads auth first (connected+authenticated messages)
        ws.replies = ['[{"T":"success","msg":"authenticated"}]', json.dumps([sub])]
        return e._stock_stream_handshake(ws, SYMS, "iex", quotes_on), ws

    def test_bars_only_subscription_is_connected_and_sends_no_quotes(self):
        res, ws = self._handshake(False, {"T": "subscription", "quotes": [], "bars": SYMS})
        self.assertTrue(res.startswith("CONNECTED:2:IEX"))
        self.assertTrue(res.endswith("BARS_ONLY"))
        self.assertNotIn("quotes", ws.sent[0])
        self.assertEqual(ws.sent[0]["bars"], SYMS)

    def test_quotes_on_keeps_old_behaviour(self):
        res, ws = self._handshake(True, {"T": "subscription", "quotes": SYMS, "bars": SYMS})
        self.assertEqual(res, "CONNECTED:2:IEX")
        self.assertEqual(ws.sent[0]["quotes"], SYMS)
        res2, _ = self._handshake(True, {"T": "subscription", "quotes": ["SPY"], "bars": SYMS})
        self.assertTrue(res2.startswith("DEGRADED"))

    def test_trading_code_does_not_use_stream_quotes_flag(self):
        for f in ("stock_trend_paper.py", "crypto_trend_paper.py", "crypto_experiment_paper.py", "spy_shelf.py",
                  "drawdown_guard.py", "trend_risk.py", "paper_aep_protection.py", "execution_guard.py",
                  "trend_shadow.py", "trend_rank.py"):
            src = (ROOT / f).read_text(encoding="utf-8")
            self.assertNotIn("stock_stream_quotes_enabled", src, f)
            self.assertNotIn("live_quotes", src, f)
            self.assertNotIn("intelligence_engine", src, f)

    def test_defaults_and_api_accept_flag(self):
        tb = (ROOT / "trading_bot.py").read_text(encoding="utf-8")
        cs = (ROOT / "control_server.py").read_text(encoding="utf-8")
        self.assertIn('"stock_stream_quotes_enabled": False', tb)
        self.assertEqual(cs.count('"stock_stream_quotes_enabled"') + cs.count("'stock_stream_quotes_enabled'"), 2)


if __name__ == "__main__":
    unittest.main()
