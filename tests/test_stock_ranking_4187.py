"""Regression coverage for 4.18.7's quote scheduling and qualified ranking."""
import inspect
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from threading import RLock
from adaptive_edge import dynamic_universe
from trade_health import stock_rank_tier
from trading_bot import main, merge_fresh_stream_quotes

class QualifiedRankingTests(unittest.TestCase):
    def test_fresh_cost_qualified_candidate_displaces_unqualified_not_cap(self):
        names = [f"S{i:02}" for i in range(25)]
        intel = SimpleNamespace(global_risk=85)
        kwargs = dict(top_n=75, eligible_symbols=set(names), priority_symbols=set(names))
        original, _ = dynamic_universe(names, {}, {}, intel, **kwargs)
        self.assertNotIn("S24", original)
        revised, _ = dynamic_universe(names, {}, {}, intel, qualified_symbols={"S24"}, **kwargs)
        self.assertEqual(len(original), 12)
        self.assertEqual(len(revised), 12)
        self.assertEqual(revised[0], "S24")
    def test_ineligible_cannot_be_promoted_and_position_preserved(self):
        names = [f"S{i:02}" for i in range(25)]
        active, _ = dynamic_universe(names, {}, {}, SimpleNamespace(global_risk=85), top_n=75,
                                      eligible_symbols=set(names[:20]), qualified_symbols={"S24", "S19"},
                                      positions={"S23": {"qty": "1"}})
        self.assertEqual(len(active), 13)
        self.assertNotIn("S24", active)
        self.assertIn("S23", active)
        self.assertEqual(active[0], "S19")
    def test_rank_requires_all_existing_qualification_gates(self):
        self.assertEqual(stock_rank_tier(True, True, 1, True, True), 2)
        for args in [(False, True, 1, True, True), (True, False, 1, True, True), (True, True, 0, True, True)]:
            self.assertEqual(stock_rank_tier(*args), 0)
        self.assertEqual(stock_rank_tier(True, True, 1, False, True), 1)
        self.assertEqual(stock_rank_tier(True, True, 1, True, False), 1)
    def test_newer_stream_replaces_aged_rest(self):
        now = datetime.now(timezone.utc)
        old = {"bp": 10, "ap": 11, "t": (now-timedelta(seconds=90)).isoformat()}
        fresh = {"bid": 10.1, "ask": 10.2, "ts": now.isoformat()}
        intelligence = SimpleNamespace(lock=RLock(), live_quotes={"AAPL": fresh})
        result = merge_fresh_stream_quotes({"AAPL": old}, ["AAPL"], intelligence, 20)
        self.assertEqual(result["AAPL"]["bp"], 10.1)
        self.assertEqual(result["AAPL"]["t"], now.isoformat())
        intelligence.live_quotes["AAPL"] = {**fresh, "ts": (now-timedelta(seconds=100)).isoformat()}
        self.assertEqual(merge_fresh_stream_quotes({"AAPL": old}, ["AAPL"], intelligence, 20)["AAPL"], old)
    def test_pipeline_orders_history_before_quotes_and_selection_after_plan(self):
        # Structural guard for the large legacy main loop. The other tests
        # exercise the actual ranking and quote merge behavior.
        source = inspect.getsource(main)
        stock = source.index("# Bars: backfill")
        crypto = source.index("# CRYPTO 24/7")
        self.assertLess(stock, source.index("pool.submit(stream_quotes_first", stock))
        self.assertLess(source.index("v7_policy.plan(", stock), source.index("qualified_symbols=qualified_stock_symbols", stock))
        from v7_policy_coordinator import V7PolicyCoordinator
        self.assertIn("self.profit_engine.plan(market=market, **kwargs)", inspect.getsource(V7PolicyCoordinator.plan))
        self.assertLess(source.index("crypto_bars_cache.replace", crypto), source.index("crypto_quotes.update(stream_quotes_first", crypto))
        self.assertLess(source.index("entry_response = api.submit_bracket_order", stock), source.index("# Evidence capture follows", stock))
