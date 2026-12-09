"""Crypto order evidence must retain the exact decision and broker identity."""
import ast
import inspect
import unittest
from pathlib import Path

import trading_bot


class CryptoEntryJournalTests(unittest.TestCase):
    def state(self):
        return {
            "pos_qty": 0, "price": 100, "bid": 99.99, "ask": 100.01,
            "quote_time": "2026-12-09T08:00:00Z",
            "debug": {
                "effective_strategy": "trend", "research_quote_feed": "alpaca_crypto_us",
                "research_bar_feed": "crypto", "research_bar_timeframe": "1Min",
                "forecast_horizon_min": 60, "configured_hold_limit_sec": 2700,
                "research_trail_activate_pct": .006, "research_trail_stop_pct": .0035,
                "research_plan_source": "planned_entry", "spread_bps": 2,
                "quote_age_sec": 2, "prob_up_pct": 63,
            },
        }

    def plan(self):
        return {"notional_usd": 100, "probability_up": .63, "horizon_min": 60,
                "take_profit_pct": .012, "stop_loss_pct": .006,
                "trailing_activate_pct": .006, "trailing_stop_pct": .0035,
                "estimated_cost_bps": 56, "expected_value_bps": 3,
                "entry_policy": "paper_crypto_positive_edge"}

    def test_submission_records_geometry_and_exact_broker_identity(self):
        state = self.state()
        plan = self.plan()
        row = trading_bot.crypto_entry_journal_record(
            {"score": 76, "context_json": {"world_asof": "2026-12-09T07:59:00Z"}},
            state, plan, {"id": "broker-order", "status": "accepted", "filled_qty": "0"},
            "client-order", {"fresh": True, "age_sec": 4})
        self.assertEqual(row["event_type"], "ENTRY")
        self.assertEqual(row["client_order_id"], "client-order")
        self.assertEqual(row["order_id"], "broker-order")
        self.assertEqual(row["quote_age_sec"], 4)
        self.assertEqual(row["spread_bps"], 2)
        self.assertEqual(row["position_qty"], 0)
        ctx = row["context_json"]
        self.assertEqual(ctx["quote_time"], state["quote_time"])
        self.assertEqual(ctx["quote_feed"], "alpaca_crypto_us")
        self.assertEqual(ctx["bar_feed"], "crypto")
        self.assertEqual(ctx["bar_timeframe"], "1Min")
        self.assertEqual(ctx["configured_hold_limit_sec"], 2700)
        self.assertEqual(ctx["forecast_horizon_min"], 60)
        self.assertEqual(ctx["trail_activate_pct"], .006)
        self.assertEqual(ctx["trail_stop_pct"], .0035)
        self.assertEqual(ctx["broker_submission"]["status"], "accepted")
        self.assertIsNone(ctx["broker_submission"]["filled_at"])
        self.assertEqual(ctx["plan"]["expected_value_bps"], 3)
        self.assertEqual(ctx["world_asof"], "2026-12-09T07:59:00Z")
        self.assertEqual(row["score"], 76)

    def test_no_order_response_never_invents_a_fill_or_a_feed(self):
        state = {"pos_qty": 0, "debug": {}}
        row = trading_bot.crypto_entry_journal_record(
            {}, state, self.plan(), None, "client-order", {})
        self.assertIsNone(row["order_id"])
        self.assertIsNone(row["quote_age_sec"])
        self.assertIsNone(row["context_json"]["quote_feed"])
        self.assertIsNone(row["context_json"]["broker_submission"]["filled_qty"])
        self.assertIsNone(row["context_json"]["broker_submission"]["filled_at"])

    def test_input_dicts_are_not_modified(self):
        state = self.state()
        plan = self.plan()
        intel = {"context_json": {"keep": "yes"}}
        row = trading_bot.crypto_entry_journal_record(intel, state, plan, {}, "id",
                                                       {"fresh": True, "age_sec": 3})
        self.assertEqual(intel, {"context_json": {"keep": "yes"}})
        self.assertEqual(state["debug"]["quote_age_sec"], 2)
        self.assertNotIn("context_json", plan)
        self.assertEqual(row["context_json"]["keep"], "yes")

    def test_wired_at_actual_crypto_submission_boundary(self):
        src = (Path(trading_bot.__file__).parent / "trading_bot.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "crypto_entry_journal_record"]
        self.assertEqual(len(calls), 1)
        self.assertEqual([x.id for x in calls[0].args if isinstance(x, ast.Name)],
                         ["intel", "st", "plan_to_save", "entry_response", "entry_cid", "entry_quote_health"])
        self.assertIn('intelligence.record_decision(sym, "CRYPTO", st.get("price"), sig, st["action"], intel_log, observed_at=entry_observed_at)', src)


if __name__ == "__main__":
    unittest.main()
