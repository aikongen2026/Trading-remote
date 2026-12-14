import unittest
from unittest.mock import patch
from ai_payoff_research import evaluate

BASE=1704067200

class DirectPayoffTests(unittest.TestCase):
    def setUp(self):
        # Identical winning frequency, radically different gain/loss sizes.
        self.dev=[(BASE+i*60,[float(g)], (120. if g else 20.) if i%5<3 else (-20. if g else -50.),None)
                  for i in range(100) for g in range(2)]
        self.hold=[(BASE+86400+i*60,[float(g)],(120. if g else 20.) if i%5<3 else (-20. if g else -50.),None)
                   for i in range(20) for g in range(2)]
        self.model={'means':[.5],'scales':[.5]}
        self.p=[.65]*len(self.hold)

    def test_same_probability_different_payoff_is_learned(self):
        a=evaluate(self.dev,self.hold,self.p,self.model)
        r=a.get('direct_payoff',{})
        self.assertEqual(r.get('state'),'EXPLORATORY_HOLDOUT')
        self.assertEqual(r['common_labeled'],40)
        self.assertEqual(a['policies']['payoff_supported']['selected'],40)
        self.assertEqual(r['policy']['selected'],20)
        self.assertGreater(r['policy']['mean_net_mark_bps'],a['policies']['payoff_supported']['mean_net_mark_bps'])
        self.assertLess(r['rmse_bps'],r['conditional_rmse_bps'])
        self.assertFalse(r['order_authority']);self.assertFalse(r['auto_promotion'])

    def test_holdout_outcomes_cannot_change_model_or_selected_count(self):
        a=evaluate(self.dev,self.hold,self.p,self.model).get('direct_payoff',{})
        changed=[(t,x,-y,meta) for t,x,y,meta in self.hold]
        b=evaluate(self.dev,changed,self.p,self.model).get('direct_payoff',{})
        self.assertIn('model',a)
        self.assertEqual(a['model'],b['model'])
        self.assertEqual(a['policy']['selected'],b['policy']['selected'])
        self.assertNotEqual(a['policy']['mean_net_mark_bps'],b['policy']['mean_net_mark_bps'])

    def test_out_of_support_and_low_probability_remain_blocked(self):
        rows=[(BASE+86400,[1.],120.,None),(BASE+86460,[1.],120.,None),
              (BASE+86520,[100.],120.,None)]
        r=evaluate(self.dev,rows,[.65,.59,.99],self.model).get('direct_payoff',{})
        self.assertEqual(r.get('state'),'EXPLORATORY_HOLDOUT')
        self.assertEqual(r['policy']['selected'],1)
        self.assertEqual(r['common_labeled'],3)

    def test_budget_deferral_is_explicit(self):
        with patch('ai_payoff_research.MAX_DIRECT_ROWS',10,create=True):
            r=evaluate(self.dev,self.hold,self.p,self.model).get('direct_payoff',{})
        self.assertEqual(r.get('state'),'BUDGET_LIMIT')
        self.assertFalse(r['order_authority'])

    def test_bad_probabilities_do_not_yield_unpaired_result(self):
        r=evaluate(self.dev,self.hold,self.p[:-1],self.model).get('direct_payoff',{})
        self.assertEqual(r.get('state'),'INVALID_INPUT')
        self.assertFalse(r['order_authority'])

if __name__=='__main__':unittest.main()
