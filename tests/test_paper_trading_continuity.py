"""Offline continuity contract for the explicitly selected PAPER policy.

These tests exercise the real planner, pilot, selector and final control
predicate together. No broker, external data, production state or new rules.
Synthetic inputs are characterization cases, not trading recommendations.
"""
import tempfile
import unittest
from unittest.mock import patch

from paper_ai_stock_pilot import PaperStockPilot, stock_entry_mode
from profit_engine import ProfitEngine
from trade_health import entry_control_allows, stock_rank_tier, quote_health
from v7_policy_coordinator import V7PolicyCoordinator

NOW = 1796997600
MODE = 'legacy_paper_research'
PAPER = 'https://paper-api.alpaca.markets'


class PaperTradingContinuityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mode = stock_entry_mode(MODE, True, True, PAPER)
        self.pilot = PaperStockPilot(self.tmp.name, True, entry_mode=mode)
        self.engine = ProfitEngine(self.tmp.name)
        self.policy = V7PolicyCoordinator(None, self.engine, None, self.pilot)
        self.control = {'armed': True, 'paused': False, 'kill': False,
                        'test_mode': False, 'market_mode': 'auto',
                        'paper_edge_research': True, 'activity_profile': 'active'}

    def plan(self, symbol='TEST', score=60., **overrides):
        args = dict(market='STOCK', symbol=symbol, price=100.,
                    closes=[100.] * 60, spread_bps=2., strategy='trend',
                    profile='active', account_equity=10000., paper_research=True,
                    intelligence={'score': score, 'entry_threshold': 60.,
                                  'entry_allowed': True, 'global_risk': 0.})
        args.update(overrides)
        return self.policy.plan(**args)

    def row(self, *, quote_age=0, qty=0, signal=1):
        return {'pos_qty': qty, 'signal': signal,
                'quote_time': NOW - quote_age,
                'debug': {'quote_age_sec': quote_age,
                          'rank_gate_trace': {'fresh': quote_age <= 20,
                                              'spread_ok': True, 'intel_ok': True}}}

    def admit(self, plan, *, row=None, session=True):
        candidate = self.policy.stock_pilot_decide(
            'ENTRY', self.row() if row is None else row, NOW)
        return self.policy.stock_admission(candidate, session, plan, entry_mode=MODE)

    def test_existing_one_share_research_admission_survives_optional_model_unavailable(self):
        # Do not introduce a dependency on reading an unvalidated research
        # model into the explicitly selected legacy PAPER entry policy.
        with patch('paper_ai_stock_pilot.read_current_model',
                   side_effect=OSError('optional model unavailable')):
            plan = self.plan()
            self.assertEqual(plan.entry_policy, 'paper_stock_exploration')
            self.assertTrue(plan.allowed)
            self.assertFalse(plan.strict_allowed)
            self.assertEqual(plan.qty, 1.)
            self.assertTrue(self.admit(plan))
            self.assertTrue(entry_control_allows(self.control, 'STOCK', 'auto',
                                                 research_entry=True))

    def test_strict_candidate_still_passes_and_research_ranking_stays_bounded(self):
        strict = self.plan(symbol='STRICT', score=90.)
        high = self.plan(symbol='HIGH', score=65.)
        low = self.plan(symbol='LOW', score=60.)
        self.assertTrue(strict.strict_allowed)
        self.assertTrue(self.admit(strict))
        self.assertEqual(high.entry_policy, 'paper_stock_exploration')
        self.assertEqual(low.entry_policy, 'paper_stock_exploration')
        # The selector ranks positive permitted research candidates only,
        # while counting the already permitted strict candidate separately.
        rows = {
            'STRICT': (self.row(), None, None, None, 1, None, strict),
            'HIGH': (self.row(), None, None, None, 1, None, high),
            'LOW': (self.row(), None, None, None, 1, None, low),
            'NO_SIGNAL': (self.row(signal=0), None, None, None, 0, None, low),
            'HELD': (self.row(qty=1), object(), None, None, 1, None, low),
        }
        selected, evidence = self.policy.select_stock_research(rows)
        self.assertEqual(selected, {'HIGH', 'LOW'})
        self.assertEqual(evidence['positive'], 3)
        self.assertEqual(evidence['strict'], 1)
        self.assertEqual(evidence['research_selected'], 2)
        self.assertEqual(stock_rank_tier(True, True, 1, True, strict.allowed), 2)
        self.assertEqual(stock_rank_tier(False, True, 1, True, strict.allowed), 0)

    def test_research_cannot_override_risk_size_or_cost(self):
        cases = (
            {'intelligence': {'score': 60., 'entry_threshold': 60.,
                              'entry_allowed': True, 'risk_veto': True}},
            {'intelligence': {'score': 60., 'entry_threshold': 60.,
                              'entry_allowed': True, 'event_blackout': True}},
            {'account_equity': 10.},
            {'spread_bps': 40.},
            {'paper_research': False},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                plan = self.plan(**changes)
                self.assertFalse(plan.allowed)
                self.assertFalse(self.admit(plan))

    def test_fresh_flat_regular_session_still_required(self):
        plan = self.plan()
        self.assertTrue(plan.allowed)
        self.assertFalse(self.admit(plan, row=self.row(quote_age=21)))
        self.assertFalse(self.admit(plan, row=self.row(qty=1)))
        self.assertFalse(self.admit(plan, row=self.row(signal=0)))
        self.assertFalse(self.admit(plan, session=False))
        self.assertFalse(quote_health(100., 100.02, NOW-21, NOW, 20)['fresh'])

    def test_owner_stop_and_mode_controls_always_take_precedence(self):
        for changes in ({'armed': False}, {'paused': True}, {'kill': True},
                        {'test_mode': True}, {'market_mode': 'crypto'},
                        {'paper_edge_research': False}, {'activity_profile': 'balanced'}):
            with self.subTest(changes=changes):
                self.assertFalse(entry_control_allows(
                    {**self.control, **changes}, 'STOCK', 'auto', research_entry=True))

    def test_crypto_not_granted_stock_exploration_permission(self):
        plan = self.plan(symbol='BTC/USD', market='CRYPTO')
        self.assertFalse(plan.allowed)
        self.assertNotEqual(plan.entry_policy, 'paper_stock_exploration')
        self.assertFalse(self.admit(plan))
