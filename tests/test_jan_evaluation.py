"""Pure offline paired-reference regression tests; no application imports."""
import unittest

from ai_strategy_comparison import compare, historic


class PairedNetEvaluationTests(unittest.TestCase):
    def row(self, day, net, p=.7, baseline=False):
        return {'t':1704067200+day*86400, 'net':net, 'p':p,
                'recorded_buy':baseline, 'positive_ev':baseline}

    def test_daily_balance_blocks_one_busy_day_advantage(self):
        # Pooled samples look positive, but four of five days lose.
        rows=[self.row(0,100) for _ in range(60)]
        rows += [self.row(day,-200) for day in range(1,5)]
        rows += [self.row(day,0,baseline=True) for day in range(5) for _ in range(6)]
        c=compare(rows)['comparisons']['recorded_buy']
        self.assertGreater(c['delta_per_opportunity_bps'],0)
        self.assertEqual(c['state'],'NO_ROBUST_ADVANTAGE')
        self.assertLess(c['paired_net']['equal_day_mean_delta_bps'],0)

    def test_direct_pairing_cancels_shared_selection_and_stresses_disagreements(self):
        rows=[self.row(0,50,baseline=True),self.row(0,40),
              self.row(0,-10,p=.2,baseline=True),self.row(1,999,p=.2)]
        c=compare(rows)['comparisons']['recorded_buy']
        paired=c['paired_net']
        self.assertEqual(paired['mean_delta_bps'],12.5)
        self.assertEqual(paired['mean_delta_stress_25bp'],12.5)
        self.assertEqual(paired['equal_day_mean_delta_bps'],round(25/3,3))
        self.assertEqual(paired['positive_days'],1)
        self.assertEqual(paired['worst_day_mean_delta_bps'],0)
        self.assertEqual(paired['disagreements'],2)

    def test_finite_numeric_strings_are_normalized_and_invalids_excluded(self):
        good=self.row(0,40)
        strings={**good,'t':str(good['t']),'net':'40','p':'0.7'}
        bad=[{**good,'p':float('nan')},{**good,'net':True},
             {**good,'t':float('inf')},{**good,'p':1.1},
             {**good,'recorded_buy':'yes'}]
        c=compare([strings]+bad)['comparisons']['recorded_buy']
        self.assertEqual(c['common_labeled'],1)
        self.assertEqual(c['paired_net']['mean_delta_bps'],40)

    def test_submillibasis_delta_is_not_difference_of_rounded_means(self):
        rows=[self.row(0,.0012),self.row(0,.0008,p=.1,baseline=True)]
        c=compare(rows)['comparisons']['recorded_buy']
        self.assertEqual(c['delta_per_opportunity_bps'],0.0)

    def test_empty_and_identical_policy_have_no_invented_advantage(self):
        empty=compare([])['comparisons']['recorded_buy']['paired_net']
        self.assertIsNone(empty['mean_delta_bps'])
        self.assertIsNone(empty['equal_day_mean_delta_bps'])
        rows=[self.row(i,100,baseline=True) for i in range(60)]
        c=compare(rows)['comparisons']['recorded_buy']
        self.assertEqual(c['paired_net']['disagreements'],0)
        self.assertEqual(c['state'],'NO_ROBUST_ADVANTAGE')

    def test_historic_rejects_unpaired_prediction_lengths(self):
        with self.assertRaisesRegex(ValueError,'same length'):
            historic([(1704067200,[],20,{'action':'BUY','ev':1})],[])

    def test_consistent_daily_advantage_remains_exploratory(self):
        rows=[]
        for day in range(5):
            rows.extend([self.row(day,80),self.row(day,-20,p=.2,baseline=True)]*6)
        c=compare(rows)['comparisons']['recorded_buy']
        self.assertEqual(c['state'],'EXPLORATORY_ADVANTAGE')
        self.assertEqual(c['paired_net']['positive_days'],5)
        self.assertFalse(compare(rows)['auto_promotion'])


    def test_existing_matched_coverage_and_missing_baseline_contract(self):
        rows=[{'t':1704067200+i*86400/12,'p':.7 if i%2 else .3,
               'net':30 if i%2 else -20,'recorded_buy':i%2==0,
               'positive_ev':None if i==1 else i%2==0} for i in range(120)]
        out=compare(iter(rows))
        c=out['comparisons']['recorded_buy']
        self.assertEqual(c['common_labeled'],120)
        self.assertEqual(c['ai']['selected'],60)
        self.assertEqual(c['baseline']['selected'],60)
        self.assertEqual(c['state'],'EXPLORATORY_ADVANTAGE')
        self.assertEqual(out['comparisons']['positive_ev']['common_labeled'],119)

    def test_extra_cost_applies_only_to_selected_arm(self):
        c=compare([self.row(0,40)])['comparisons']['recorded_buy']['paired_net']
        self.assertEqual(c['mean_delta_bps'],40)
        self.assertEqual(c['mean_delta_stress_25bp'],15)
        c=compare([self.row(0,40,p=.2,baseline=True)])['comparisons']['recorded_buy']['paired_net']
        self.assertEqual(c['mean_delta_bps'],-40)
        self.assertEqual(c['mean_delta_stress_25bp'],-15)

    def test_historic_retains_matching_metadata_and_unknown_baselines(self):
        hold=[(1704067200,[],40,{'action':'BUY','ev':-1}),
              (1704153600,[],-10,{'action':'unrecognized','ev':1})]
        c=historic(hold,[.7,.2])['comparisons']
        self.assertEqual(c['recorded_buy']['common_labeled'],1)
        self.assertEqual(c['positive_ev']['common_labeled'],2)
        self.assertEqual(c['positive_ev']['paired_net']['mean_delta_bps'],25)


if __name__=='__main__':
    unittest.main()
