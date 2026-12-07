"""Offline V7 plan matching: the current execution policy is not a label."""
import unittest

try:
    from v7_plan_learning import limits, entry_eligible, geometry, path_label
except ImportError:
    limits = entry_eligible = geometry = path_label = None

T = 1796659200


def bar(t, o=100., h=100.1, l=99.9, c=100., v=10.):
    return dict(t=t, o=o, h=h, l=l, c=c, v=v)


def context(hold=1800, market='STOCK', **extra):
    return dict(configured_hold_limit_sec=hold, bar_timeframe='1Min',
                quote_feed='iex' if market=='STOCK' else 'alpaca_crypto_us',
                bar_feed='iex' if market=='STOCK' else 'crypto',
                **extra)


class V7PlanLearningTests(unittest.TestCase):
    def test_entry_population_matches_configured_spread_without_label_selection(self):
        self.assertIsNotNone(entry_eligible, 'V7 entry matching is not implemented')
        policy=limits({'max_spread_bps':8.,'max_spread_usd':.08,
                       'crypto_max_spread_bps':25.})
        self.assertTrue(entry_eligible('STOCK',100.,8.,policy))
        self.assertFalse(entry_eligible('STOCK',100.,320.,policy))
        self.assertFalse(entry_eligible('STOCK',1000.,1.,policy))
        self.assertTrue(entry_eligible('CRYPTO',1000.,25.,policy))
        self.assertFalse(entry_eligible('CRYPTO',1000.,25.1,policy))
        self.assertFalse(entry_eligible('STOCK',100.,float('nan'),policy))
        self.assertFalse(entry_eligible('STOCK',100.,-1.,policy))

    def test_recorded_hold_not_forecast_and_matching_feed(self):
        self.assertIsNotNone(geometry, 'V7 plan geometry is not implemented')
        c=context(1800, forecast_horizon_min=60, trail_activate_pct=.005,
                  trail_stop_pct=.002)
        g=geometry('STOCK', c,.01,.004)
        self.assertEqual(g['minutes'],30)
        self.assertIsNone(geometry('STOCK',{**c,'bar_feed':'sip'},.01,.004))
        self.assertIsNone(geometry('STOCK',{**c,'configured_hold_limit_sec':0},.01,.004))
        self.assertIsNone(geometry('STOCK',{**c,'bar_timeframe':'5Min'},.01,.004))
        self.assertIsNone(geometry('STOCK',context(),.01,.004))
        g=geometry('CRYPTO',context(2700,'CRYPTO',trail_activate_pct=.005,
                   trail_stop_pct=.002),.01,.004)
        self.assertEqual(g['minutes'],45)

    def test_exact_historical_geometry_recovered_only_for_verified_revisions(self):
        from v7_plan_learning import historical_entry_geometry
        c=context()
        c.update(probability_model='directional_calibration_with_unvalidated_barrier_prior',
                 debug={'dynamic_tp_pct':.01,'dynamic_sl_pct':.005})
        for revision in ('8951e89','9839249','155d029','aba730d'):
            g=historical_entry_geometry('STOCK',c,.01,.005,'4.20.1+'+revision)
            self.assertEqual(g['minutes'],30)
            self.assertEqual(g['trail_activate'],.0055)
            self.assertEqual(g['trail_stop'],.0035)
        self.assertNotIn('trail_activate_pct',c)
        self.assertIsNone(historical_entry_geometry('STOCK',c,.01,.005,'4.20.1+0000000'))
        self.assertIsNone(historical_entry_geometry('STOCK',{**c,'bar_feed':'sip'},.01,.005,'4.20.1+aba730d'))
        self.assertIsNone(historical_entry_geometry('STOCK',{**c,'configured_hold_limit_sec':None},.01,.005,'4.20.1+aba730d'))
        self.assertIsNone(historical_entry_geometry('STOCK',{**c,'trail_stop_pct':.002},.01,.005,'4.20.1+aba730d'))

    def test_historical_rounding_ambiguity_and_saved_position_are_not_guessed(self):
        from v7_plan_learning import historical_entry_geometry
        c=context()
        c.update(probability_model='directional_calibration_with_unvalidated_barrier_prior',
                 debug={'dynamic_tp_pct':.010001,'dynamic_sl_pct':.005})
        self.assertIsNone(historical_entry_geometry('STOCK',c,.010001,.005,'4.20.1+aba730d'))
        c['debug']['dynamic_tp_pct']=.01
        c['debug']['active_tp_pct']=.01
        self.assertIsNone(historical_entry_geometry('STOCK',c,.01,.005,'4.20.1+aba730d'))

    def test_target_before_stop_not_final_mark(self):
        self.assertIsNotNone(path_label)
        g=geometry('STOCK',context(1800,trail_activate_pct=.005,trail_stop_pct=.002),.01,.004)
        rows=[bar(T+i*60) for i in range(30)]
        rows[1]=bar(T+60,h=101.1,l=99.5)
        a=path_label(rows,T,g,12.)
        self.assertEqual(a['outcome'],'STOP')
        self.assertAlmostEqual(a['net_bps'],-52.)
        self.assertEqual(a['hold_minutes'],2)

    def test_gap_and_trailing_protection(self):
        self.assertIsNotNone(path_label)
        g=geometry('STOCK',context(1800,trail_activate_pct=.005,trail_stop_pct=.002),.02,.004)
        rows=[bar(T+i*60) for i in range(30)]
        rows[1]=bar(T+60,o=100.6,h=100.8,l=100.6,c=100.7)
        rows[2]=bar(T+120,o=100.1,h=100.2,l=100.,c=100.1)
        result=path_label(rows,T,g,12.)
        self.assertEqual(result['outcome'],'TRAIL')
        self.assertAlmostEqual(result['net_bps'],-2.)
        self.assertIsNone(path_label(rows[:29],T,g,12.))
        rows[10]=None
        self.assertIsNone(path_label(rows,T,g,12.))

    def test_held_exit_is_advantage_not_new_long_entry(self):
        self.assertIsNotNone(path_label)
        g=geometry('CRYPTO',context(2700,'CRYPTO',trail_activate_pct=.01,trail_stop_pct=.004),.02,.01)
        rows=[bar(T+i*60,o=100.,h=100.1,l=99.9,c=100.) for i in range(45)]
        rows[-1]=bar(T+44*60,o=100.,h=100.1,l=99.8,c=99.8)
        a=path_label(rows,T,g,64.,held={'avg_entry':100.,'peak':100.,'minutes':45})
        self.assertEqual(a['outcome'],'TIMEOUT')
        self.assertAlmostEqual(a['net_bps'],20.)
        self.assertEqual(a['basis'],'sell_now_minus_continue_reference')

    def test_codex_existing_higher_trail_crosses_before_lower_hard_stop(self):
        g=geometry('STOCK',context(1800,trail_activate_pct=.005,trail_stop_pct=.002),.03,.01)
        rows=[bar(T+i*60) for i in range(30)]
        rows[0]=bar(T,o=102.,h=102.1,l=98.,c=100.)
        result=path_label(rows,T,g,12.,held={'avg_entry':100.,'peak':102.,'minutes':30})
        self.assertEqual(result['outcome'],'TRAIL')
        self.assertAlmostEqual(result['net_bps'],20.,places=6)
        self.assertEqual(result['hold_minutes'],1)

    def test_codex_known_open_raises_trailing_floor_before_intrabar_low(self):
        g=geometry('STOCK',context(1800,trail_activate_pct=.005,trail_stop_pct=.002),.03,.01)
        rows=[bar(T+i*60) for i in range(30)]
        rows[0]=bar(T,o=100.8,h=100.9,l=100.4,c=100.7)
        result=path_label(rows,T,g,12.,held={'avg_entry':100.,'peak':100.,'minutes':30})
        self.assertEqual(result['outcome'],'TRAIL')
        self.assertAlmostEqual(result['net_bps'],20.,places=6)
        rows=[bar(T+i*60) for i in range(30)]
        rows[1]=bar(T+60,o=100.8,h=100.9,l=100.4,c=100.7)
        result=path_label(rows,T,g,12.)
        self.assertEqual(result['outcome'],'TRAIL')
        self.assertAlmostEqual(result['net_bps'],47.84,places=6)

    def test_integrated_trainer_exposes_separate_plan_models_without_authority(self):
        import tempfile
        from trading_intelligence_v6 import train
        with tempfile.TemporaryDirectory() as folder:
            result=train(folder,{}, {}, {},now=T)
            self.assertEqual(result['sources']['v7_plan_learning']['schema'],
                             'v7_recorded_plan_payoff_v1')
            from v7_plan_learning import SAMPLING_PLAN
            self.assertEqual(result['sources']['v7_plan_learning']['sampling_plan'],SAMPLING_PLAN)
            for market in ('stock','crypto'):
                for kind,target in (('entry','plan_net'),('exit','exit_advantage')):
                    model=result['models']['v7_'+kind+'_'+market]
                    self.assertEqual(model['target'],target)
                    self.assertFalse(model['order_authority'])
                    self.assertFalse(model['auto_promotion'])
            self.assertFalse(result['order_authority'])

class V7BalancedSamplingTests(unittest.TestCase):
    def test_rare_cohorts_retained_at_existing_cap(self):
        from v7_plan_learning import balanced_candidate_sample, MAX_RECORDS
        rows=[(i,i,'STOCK','ENTRY') for i in range(10000)]
        rows[1]=(1,1,'STOCK','EXIT')
        rows[2]=(2,2,'CRYPTO','EXIT')
        rows[3]=(3,3,'CRYPTO','ENTRY')
        old=[rows[round(i*(len(rows)-1)/(MAX_RECORDS-1))] for i in range(MAX_RECORDS)]
        self.assertLess(len({r[2:4] for r in old}),4)
        got=balanced_candidate_sample(rows,MAX_RECORDS)
        self.assertEqual({r[2:4] for r in got}, {r[2:4] for r in rows})
        self.assertEqual(len(got),MAX_RECORDS)
        self.assertEqual(len(set(got)),MAX_RECORDS)
        self.assertEqual(got,sorted(got,key=lambda r:(r[0],r[1])))
        self.assertEqual(got,balanced_candidate_sample(rows,MAX_RECORDS))

    def test_single_cohort_preserves_original_spacing(self):
        from v7_plan_learning import balanced_candidate_sample
        rows=[(i,i,'STOCK','ENTRY') for i in range(20)]
        self.assertEqual(balanced_candidate_sample(rows,0),[])
        self.assertEqual(balanced_candidate_sample(rows,1),rows[:1])
        self.assertEqual(balanced_candidate_sample(rows,2),[rows[0],rows[-1]])
        self.assertEqual(balanced_candidate_sample(rows,7),
                         [rows[round(i*(len(rows)-1)/6)] for i in range(7)])
        self.assertEqual(balanced_candidate_sample(rows,30),rows)

    def test_unused_quota_redistributed_and_chronology_retained(self):
        from v7_plan_learning import balanced_candidate_sample
        rows=[(i,i,'STOCK','ENTRY') for i in range(50)]
        rows.append((50,50,'CRYPTO','EXIT'))
        got=balanced_candidate_sample(rows,16)
        self.assertEqual(len(got),16)
        self.assertIn(rows[-1],got)
        self.assertIn(rows[0],got)
        self.assertIn(rows[-2],got)

    def test_all_small_budgets_and_outcome_independence(self):
        from v7_plan_learning import balanced_candidate_sample
        rows=[(i,i,('STOCK','CRYPTO')[i%2],('ENTRY','EXIT')[(i//2)%2])
              for i in range(19)]
        for n in range(25):
            got=balanced_candidate_sample(rows,n)
            self.assertEqual(len(got),min(n,len(rows)))
            self.assertEqual(len(set(got)),len(got))
            self.assertEqual(got,sorted(got))
            altered=[r+(float(i),) for i,r in enumerate(rows)]
            self.assertEqual([r[:4] for r in balanced_candidate_sample(altered,n)],got)


if __name__=='__main__':
    unittest.main()
