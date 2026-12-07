import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from profit_engine import ProfitEngine
from trade_health import paper_stock_research_selection, edge_admission_summary, entry_control_allows

ROOT = Path(__file__).resolve().parents[1]

class PaperEdgeAdmissionTests(unittest.TestCase):
    def plan(self, *, market="STOCK", p=0.55, research=True, score=65, risk=75, equity=100000, veto=False, profile="active", tier=1, spread=5, price=100, entry_allowed=True, **kwargs):
        with tempfile.TemporaryDirectory() as root:
            e=ProfitEngine(root)
            with patch.object(e.calibrator,"estimate",return_value=(p,0,{"prior":p})):
                return e.plan(market=market,symbol="AAPL" if market=="STOCK" else "BTC/USD",price=price,
                    closes=[100]*60 if market=="STOCK" else [95,105]*30,
                    spread_bps=spread, intelligence={"score":score,"entry_threshold":60,"entry_allowed":entry_allowed,"global_risk":risk,"risk_veto":veto},
                    strategy="trend",profile=profile,account_equity=equity,paper_research=research,crypto_tier=tier,**kwargs)

    def test_one_share_experiment_is_not_strict_profit_claim(self):
        x=self.plan()
        self.assertTrue(x.allowed)
        self.assertFalse(x.strict_allowed)
        self.assertEqual(x.entry_policy,"paper_stock_exploration")
        self.assertEqual(x.qty,1)
        self.assertLess(x.expected_value_bps,0)
        self.assertGreaterEqual(x.expected_value_bps,-10)
        self.assertFalse(x.to_dict()["target_probability_validated"])
        self.assertEqual(x.estimated_cost_bps,7.5)

    def test_disabled_or_balanced_preserves_strict_gate(self):
        for kw in ({"research":False},{"profile":"balanced"}):
            x=self.plan(**kw)
            self.assertFalse(x.allowed)
            self.assertEqual(x.entry_policy,"strict")

    def test_hard_risk_score_size_and_data_stay_blocked(self):
        for kw in ({"veto":True},{"score":45},{"equity":10},{"risk":95},{"spread":50},{"entry_allowed":False},{"price":0}):
            with self.subTest(kw=kw):
                self.assertFalse(self.plan(**kw).allowed)

    def test_crypto_positive_after_full_cost_only(self):
        x=self.plan(market="CRYPTO",p=.69,risk=0,tier=2)
        self.assertTrue(x.allowed)
        self.assertFalse(x.strict_allowed)
        self.assertEqual(x.entry_policy,"paper_crypto_positive_edge")
        self.assertEqual(x.estimated_cost_bps,59)
        self.assertGreaterEqual(x.expected_value_bps,3)
        self.assertLessEqual(x.notional_usd,100)
        self.assertEqual(x.minimum_net_edge_bps,30)
        self.assertFalse(self.plan(market="CRYPTO",p=.60,risk=0,tier=2).allowed)

    def test_crypto_tier_uses_configured_extra_margin(self):
        x=self.plan(market="CRYPTO",p=.69,risk=0,tier=2,research=False,crypto_tier2_ev_bonus_bps=17)
        self.assertEqual(x.minimum_net_edge_bps,37)
        self.assertFalse(x.allowed)

    def test_selection_target_45_of_63_without_forcing_orders(self):
        def row(i,strict=False,allowed=True):
            return ({"pos_qty":0,"debug":{"rank_gate_trace":{"fresh":True,"spread_ok":True,"intel_ok":True}}},None,[],"trend",1,{},SimpleNamespace(strict_allowed=strict,allowed=allowed,entry_policy="strict" if strict else "paper_stock_exploration",expected_value_bps=i,score=70),False)
        rows={str(i):row(i) for i in range(63)}
        selected,diag=paper_stock_research_selection(rows)
        self.assertEqual((len(selected),diag["target"],diag["admission_shortfall"]),(45,45,0))
        self.assertNotIn("0",selected)
        rows={str(i):row(i,strict=i<2,allowed=i<4) for i in range(63)}
        selected,diag=paper_stock_research_selection(rows)
        self.assertEqual((len(selected),diag["strict"],diag["admission_shortfall"]),(2,2,41))

    def test_toggle_is_rechecked_at_order_boundary(self):
        control={"armed":True,"paused":False,"market_mode":"auto","activity_profile":"active","paper_edge_research":True}
        self.assertTrue(entry_control_allows(control,"STOCK","auto",research_entry=True))
        self.assertFalse(entry_control_allows({**control,"paper_edge_research":False},"STOCK","auto",research_entry=True))
        self.assertFalse(entry_control_allows({**control,"activity_profile":"balanced"},"STOCK","auto",research_entry=True))
        self.assertFalse(entry_control_allows({**control,"kill":True},"STOCK","auto",research_entry=True))
        self.assertTrue(entry_control_allows({**control,"paper_edge_research":False},"STOCK","auto"))

    def test_paper_boundary_and_both_markets_wired(self):
        source=(ROOT/"trading_bot.py").read_text(encoding="utf-8")
        self.assertIn('cfg.paper is True and cfg.trading_base.rstrip("/") == "https://paper-api.alpaca.markets"',source)
        tree=ast.parse(source)
        calls=[x for x in ast.walk(tree) if isinstance(x,ast.Call) and isinstance(x.func,ast.Attribute) and x.func.attr=="plan" and any(k.arg=="paper_research" for k in x.keywords)]
        self.assertEqual(len(calls),2)
        self.assertEqual({k.value.value for call in calls for k in call.keywords
                          if k.arg=="market" and isinstance(k.value,ast.Constant)}, {"STOCK","CRYPTO"})
        self.assertTrue(all(isinstance(call.func.value,ast.Name) and call.func.value.id=="v7_policy" for call in calls))
        self.assertIn("v7_policy.select_stock_research(analysis_rows)",source)
        from v7_policy_coordinator import V7PolicyCoordinator
        import inspect
        self.assertIn("paper_stock_research_selection(rows)",inspect.getsource(V7PolicyCoordinator.select_stock_research))
        self.assertIn("self.profit_engine.plan(market=market, **kwargs)",inspect.getsource(V7PolicyCoordinator.plan))

    def test_dashboard_intrinsic_layout_and_controls(self):
        source=(ROOT/"control_server.py").read_text(encoding="utf-8")
        layout=source.split("/* Intrinsic dashboard layout:",1)[1].split("</style>",1)[0]
        for key in ("overflow-y:auto !important","height:auto !important","flex-direction:column","position:static !important","overflow:auto !important","display:flex !important;pointer-events:auto","max-height:calc(100dvh"):
            self.assertIn(key,layout)
        self.assertIn("PAPER-læring av/på",source)
        self.assertIn("Ordrekontroll – PAPER, ingen ordre sendes",source)

if __name__=="__main__":
    unittest.main()
