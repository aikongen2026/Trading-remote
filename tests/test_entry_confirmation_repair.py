import unittest
import tempfile
from runtime_audit import EntryConfirmation
from trading_bot import stock_signal_for_strategy
from intelligence_engine import IntelligenceEngine
from profit_engine import ProfitEngine

class ConfirmationRepair(unittest.TestCase):
    def observe(self, state, t, px, **kw):
        return state.ready("AAPL","trend",True,t,20,price=px,quote_time=t,**kw)
    def test_wait_for_progress_without_restarting_duration(self):
        s=EntryConfirmation()
        self.assertFalse(self.observe(s,100,100))
        self.assertFalse(self.observe(s,110,100))
        self.assertFalse(self.observe(s,120,100))
        self.assertEqual(s.details["AAPL"]["reason"],"WAIT_PRICE_PROGRESS")
        self.assertTrue(self.observe(s,121,100.02))
        self.assertEqual(s.details["AAPL"]["age_sec"],21)
    def test_stale_quote_resets(self):
        s=EntryConfirmation()
        self.observe(s,100,100)
        self.assertFalse(s.ready("AAPL","trend",True,121,20,price=101,quote_time=100))
        self.assertEqual(s.details["AAPL"]["reason"],"QUOTE_NOT_FRESH")
        self.assertFalse(self.observe(s,122,101))
    def test_interrupted_qualification_resets(self):
        s=EntryConfirmation()
        self.observe(s,100,100)
        s.ready("AAPL","trend",False,110)
        self.assertFalse(self.observe(s,120,101))
    def test_adverse_context_resets(self):
        s=EntryConfirmation()
        self.observe(s,100,100)
        self.assertFalse(self.observe(s,110,101,micro=-5))
        self.assertFalse(self.observe(s,120,102))
    def test_same_quote_cannot_confirm(self):
        s=EntryConfirmation()
        self.observe(s,100,100)
        for t in (110,120):
            self.assertFalse(s.ready("AAPL","trend",True,t,20,price=101,quote_time=100))
        self.assertEqual(s.details["AAPL"]["reason"],"WAIT_NEW_QUOTE")
    def test_strategy_switch_resets(self):
        s=EntryConfirmation()
        self.observe(s,100,100)
        self.assertFalse(s.ready("AAPL","cross",True,120,20,price=101,quote_time=120))
    def test_missing_price_fails_closed(self):
        self.assertFalse(EntryConfirmation().ready("AAPL","trend",True,100,0,price=None,quote_time=100))
    def test_normalized_trend_inputs(self):
        closes=[100*(1.001**i) for i in range(40)]
        args=(5,20,6,0.0001,0.0001,0.0001,0.0001)
        sig,d=stock_signal_for_strategy("trend",closes,closes[-1],*args)
        self.assertEqual(sig,1)
        self.assertGreater(d["mom"],0)
        self.assertGreater(d["slope_pct"],0)
        _,scaled=stock_signal_for_strategy("trend",[x*10 for x in closes],closes[-1]*10,*args)
        for k in ("mom","slope_pct","last_move_pct"):
            self.assertAlmostEqual(d[k],scaled[k])
        sig,down=stock_signal_for_strategy("trend",list(reversed(closes)),closes[0],*args)
        self.assertEqual(sig,-1)
        self.assertLess(down["slope_pct"],0)
    def test_edge_thresholds_are_reported_and_costs_retained(self):
        with tempfile.TemporaryDirectory() as root:
            p=ProfitEngine(root).plan(market="STOCK",symbol="AAPL",price=100,closes=[100]*60,spread_bps=8,intelligence={"score":60},strategy="trend",profile="active",account_equity=100000)
            d=p.to_dict()
            self.assertEqual(d["estimated_cost_bps"],10.5)
            self.assertGreater(d["minimum_target_probability"],d["breakeven_target_probability"])
            self.assertFalse(d["target_probability_validated"])
            self.assertIn("prior",d["calibration"])
            self.assertFalse(d["allowed"])
