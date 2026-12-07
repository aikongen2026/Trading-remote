"""Regression parity for the shared operational policy coordinator."""
import itertools
import unittest
from unittest.mock import Mock, patch
from v7_policy_coordinator import V7PolicyCoordinator


class PolicyCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.intel=Mock()
        self.profit=Mock()
        self.router=Mock()
        self.pilot=Mock()
        self.policy=V7PolicyCoordinator(self.intel,self.profit,self.router,self.pilot)

    def test_score_gates_for_both_markets(self):
        for market,signal,raw_score,sector_ok,blackout,risk,strategy in itertools.product(
                ('STOCK','CRYPTO'),(-1,0,1),(30.,65.),(False,True),(False,True),(False,True),('trend','meanrev')):
            raw={'score':raw_score,'event_blackout':blackout,'risk_veto':risk,
                 'technical':47,'mtf':52,'relative':3,'news':2,'regime':1,'global_risk':0,'micro':4}
            self.intel.score_symbol.return_value=dict(raw)
            debug={}
            sector={'ok':sector_ok,'score':-5. if not sector_ok else 2.}
            with patch('v7_policy_coordinator.sector_confirmation',return_value=sector) as sc:
                result=self.policy.score(market,'SPY',[],signal,debug,'active',enabled=True,
                    entry_threshold=60.,exit_threshold=38.,sector_enabled=True,strategy=strategy)
            expected=round(max(0.,min(100.,raw_score+sector['score']*.45)),1) if market=='STOCK' else raw_score
            self.assertEqual(result['score'],expected)
            self.assertEqual(result['entry_allowed'],bool(signal>0 and expected>=60 and
                (market=='CRYPTO' or sector_ok or strategy=='meanrev') and not blackout and not risk))
            self.assertEqual(result['exit_bias'],expected<=38)
            self.assertEqual(debug['technical_score'],47)
            self.assertEqual(debug['relative_strength'],3)
            self.assertEqual(result['entry_threshold'],60.)
            self.assertEqual(sc.call_count,int(market=='STOCK'))

    def test_disabled_and_failed_scoring_preserve_existing_behavior(self):
        for market in ('STOCK','CRYPTO'):
            debug={}
            result=self.policy.score(market,'SPY',[],1,debug,'active',enabled=False,
                entry_threshold=60.,exit_threshold=38.)
            self.assertEqual(result,{'score':50.,'entry_allowed':True,'exit_bias':False,
                'reason':'intelligence disabled','entry_threshold':60.})
            self.assertEqual(debug,{})
        self.intel.score_symbol.assert_not_called()
        self.intel.score_symbol.side_effect=ValueError('bad source')
        debug={}
        result=self.policy.score('STOCK','SPY',[],1,debug,'active',enabled=True,
            entry_threshold=60.,exit_threshold=38.)
        self.assertFalse(result['entry_allowed'])
        self.assertEqual(debug['intel_error'],'bad source')

    def test_routing_plan_and_selected_admission_are_delegated_unchanged(self):
        self.assertIs(self.policy.route_stock('SPY','trend'),self.router.route.return_value)
        self.router.route.assert_called_once_with('SPY','trend')
        for market in ('STOCK','CRYPTO'):
            args={'symbol':'SPY','price':100.,'paper_research':False,'account_equity':500.}
            self.assertIs(self.policy.plan(market=market,**args),self.profit.plan.return_value)
            self.profit.plan.assert_called_with(market=market,**args)
        row={}
        self.assertIs(self.policy.stock_pilot_decide('ENTRY',row,123),self.pilot.decide.return_value)
        self.pilot.decide.assert_called_once_with('ENTRY',row,123)
        with patch('v7_policy_coordinator.entry_admission',return_value=False) as gate:
            self.assertFalse(self.policy.stock_admission({},True,None,entry_mode='legacy_paper_research'))
            gate.assert_called_once_with({},True,None,entry_mode='legacy_paper_research')

    def test_selection_and_ordering_do_not_change_priority(self):
        rows={'flat':({},None),'held':({},object()),'active':({},None),'qualified':({},None)}
        with patch('v7_policy_coordinator.paper_stock_research_selection',return_value=({'active'},1)) as select:
            self.assertEqual(self.policy.select_stock_research(rows),({'active'},1))
            select.assert_called_once_with(rows)
        with patch('v7_policy_coordinator.dynamic_universe',return_value=(['active'],{})) as rank:
            self.assertEqual(self.policy.rank_universe([],{}, {},top_n=5),(['active'],{}))
            rank.assert_called_once_with([],{}, {},self.intel,top_n=5)
        self.assertEqual(self.policy.stock_decision_order(rows,{'active','qualified'},
             {'qualified':{'allowed':True,'p':.6}}, {'active':2}),['held','qualified','active','flat'])

    def test_soft_exit_precedence_and_no_new_crypto_pilot(self):
        for market,enabled,bias,signal in itertools.product(('STOCK','CRYPTO'),(True,False),(True,False),(-1,0,1)):
            expected='INTELLIGENCE_EXIT' if enabled and bias else 'SIGNAL_FLIP' if signal<0 else ''
            self.assertEqual(self.policy.soft_exit_reason(market,{'exit_bias':bias},signal,enabled),expected)
        debug={}
        rejected=Mock(return_value={'allowed':False})
        self.assertEqual(self.policy.soft_exit_reason('STOCK',{'exit_bias':True},-1,True,pilot=rejected,debug=debug),'INTELLIGENCE_EXIT')
        rejected.assert_called_once_with()
        self.assertEqual(debug,{})
        decision={'allowed':True}
        self.assertEqual(self.policy.soft_exit_reason('STOCK',{'exit_bias':True},-1,True,pilot=lambda:decision,debug=debug),'AI_EXIT')
        self.assertIs(debug['ai_stock_exit'],decision)
        with self.assertRaises(ValueError):
            self.policy.soft_exit_reason('CRYPTO',{},1,True,pilot=lambda:decision)
        self.assertFalse(self.policy.status()['matched_plan_order_authority'])
        self.assertFalse(self.policy.status()['auto_promotion'])

    def test_existing_execution_boundary(self):
        import inspect
        source=inspect.getsource(V7PolicyCoordinator)
        for name in ('submit_order(', 'submit_notional_order(', 'advance_exit(', 'cancel_order('):
            self.assertNotIn(name,source)
        self.assertEqual(self.policy.status()['hard_protection'],'ENGINE_UNCHANGED')
