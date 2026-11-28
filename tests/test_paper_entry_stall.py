"""Regression checks for paper-entry stall. Run: python -m unittest discover -s tests -p 'test_paper_entry_stall.py'."""
import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from adaptive_edge import dynamic_universe

ROOT = Path(__file__).resolve().parents[1]

class EntryStallTests(unittest.TestCase):
    def test_stale_candidates_cannot_displace_eligible_candidates(self):
        symbols = ["STALE" + str(i) for i in range(20)] + ["FRESH", "HELD"]
        intel = SimpleNamespace(global_risk=75, daily_factor_score={}, group_momentum={})
        active, scores = dynamic_universe(iter(symbols), {}, {}, intel, top_n=75,
                                          positions={"HELD": {"qty": 1}}, eligible_symbols={"FRESH"})
        self.assertEqual(active, ["FRESH", "HELD"])
        self.assertEqual(set(scores), set(symbols))

    def test_no_eligible_candidates_preserves_positions(self):
        intel = SimpleNamespace(global_risk=90)
        active, _ = dynamic_universe(["A", "B"], {}, {}, intel, positions={"B": {}}, eligible_symbols=set())
        self.assertEqual(active, ["B"])

    def test_existing_risk_cap_remains(self):
        symbols = ["S" + str(i) for i in range(30)]
        active, _ = dynamic_universe(symbols, {}, {}, SimpleNamespace(global_risk=85),
                                      top_n=75, eligible_symbols=set(symbols))
        self.assertEqual(len(active), 12)

    def test_crypto_confirmation_uses_same_required_count_as_gate(self):
        tree = ast.parse((ROOT / "trading_bot.py").read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Name) and node.func.id == "crypto_long_confirmations"]
        self.assertTrue(calls)
        for call in calls:
            self.assertIsInstance(call.args[-1], ast.Name)
            self.assertEqual(call.args[-1].id, "tier_confirm_required")

if __name__ == "__main__":
    unittest.main()
