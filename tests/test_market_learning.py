import copy
import json
import math
import unittest
from market_learning import (MarketLearning, UNIVERSE, HISTORY_UNIVERSE, PERIOD,
    features, barrier_outcome, history_report, learn, quote_net, compare, select, CAPACITY)

BASE=1800000000//1800*1800

def bars(at, n=61, slope=.0006, volume=1.):
    return [{'t':at-(n-i)*60,'o':100*(1+slope*i),'h':100*(1+slope*i)+.01,
             'l':100*(1+slope*i)-.01,'c':100*(1+slope*i),'v':volume} for i in range(n)]

def states(at,price=100.):
    return {s:{'market':'CRYPTO','quote_time':at,'bid':price-.01,'ask':price+.01,
               'pos_qty':0,'signal':1,'action':'WAIT_EDGE:123','debug':{'ev_bps':-3.}} for s in UNIVERSE}

class MarketLearningTests(unittest.TestCase):
    def test_completed_contiguous_input_and_zero_volume(self):
        f=features(bars(BASE),BASE)
        self.assertIsNotNone(f)
        self.assertEqual(f['active15'],15)
        self.assertEqual(features(bars(BASE,volume=0),BASE)['regime'],'ILLIQUID')
        self.assertIsNone(features(bars(BASE+60),BASE))
        b=bars(BASE);b[5]['t']+=60
        self.assertIsNone(features(b,BASE))

    def test_conservative_barrier_and_gap_and_timeout(self):
        f={'stop_bps':60.,'target_bps':120.}
        future=bars(BASE+PERIOD,30,slope=0)
        future[0]['l']=98.;future[0]['h']=103.
        a=barrier_outcome(future,BASE,f)
        self.assertEqual(a['barrier'],'STOP')
        self.assertAlmostEqual(a['barrier_net'],-135.)
        self.assertEqual(barrier_outcome(bars(BASE+PERIOD,30,slope=0),BASE,f)['barrier'],'TIMEOUT')
        self.assertIsNone(barrier_outcome(future[:-1],BASE,f))

    def test_common_snapshot_is_independent_and_frozen(self):
        a=MarketLearning(BASE)
        s=states(BASE)
        b=bars(BASE,slope=.001)
        event=a.tick(BASE,s,lambda _:b,paper=True,enabled=True)
        self.assertEqual(event[0]['event'],'FROZEN')
        frozen=copy.deepcopy(event[0]['window'])
        self.assertIsNotNone(frozen['picks']['multihorizon'])
        s2=states(BASE);selected=frozen['picks']['bot_positive'];s2[selected]['signal']=-1
        s2[selected]['debug']['ev_bps']=-999
        c=MarketLearning(BASE)
        ev=c.tick(BASE,s2,lambda _:b,paper=True,enabled=True)
        self.assertEqual(frozen['picks']['multihorizon'],ev[0]['window']['picks']['multihorizon'])
        self.assertNotEqual(frozen['picks']['bot_positive'],ev[0]['window']['picks']['bot_positive'])
        self.assertEqual(a.tick(BASE+5,states(BASE+5),lambda _:b,paper=True,enabled=True),[])
        self.assertEqual(a.pending['picks'],frozen['picks'])
        out=a.tick(BASE+PERIOD,states(BASE+PERIOD,110),lambda _:bars(BASE+PERIOD),paper=True,enabled=True)
        self.assertEqual(out[0]['event'],'SETTLED')
        self.assertEqual(a.report()['completed_windows'],1)
        self.assertAlmostEqual(a.windows[0]['rows'][0]['net'],quote_net(100.01,109.99))
        self.assertFalse(a.report()['order_authority'])

    def test_missing_common_input_never_selects_and_late_window_never_backfills(self):
        a=MarketLearning(BASE);s=states(BASE);s.pop(UNIVERSE[-1])
        self.assertEqual(a.tick(BASE,s,lambda _:bars(BASE),paper=True,enabled=True),[])
        self.assertEqual(a.report()['state'],'WAIT_COMMON_INPUT')
        self.assertEqual(a.tick(BASE+91,states(BASE+91),lambda _:bars(BASE),paper=True,enabled=True),[])
        self.assertIsNone(a.pending)

    def test_missing_exit_not_reported_as_zero(self):
        a=MarketLearning(BASE)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True)
        a.tick(BASE+PERIOD+91,{},lambda _:[],paper=True,enabled=True)
        r=a.report()['results']['always_long']
        self.assertEqual(r['missing'],1)
        self.assertIsNone(r['net_bps_sum'])
        self.assertIsNone(r['closed_window_drawdown_bps'])

    def test_no_live_and_stale_or_future_quotes(self):
        a=MarketLearning(BASE)
        self.assertEqual(a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=False,enabled=True),[])
        self.assertIsNone(a.pending)
        for t in (BASE-21,BASE+1,BASE+3):
            b=MarketLearning(BASE)
            self.assertEqual(b.tick(BASE,states(t),lambda _:bars(BASE),paper=True,enabled=True),[])
            self.assertIsNone(b.pending)

    def test_quote_cost_and_empirical_groups_weight_time_not_symbols(self):
        self.assertAlmostEqual(quote_net(100.,100.),10000*((1-.0025)**2-1)-4.)
        f={'regime':'UP'}
        w=[{'slot':BASE,'rows':[{'f':f,'net':100.}]*7},
           {'slot':BASE+86400,'rows':[{'f':f,'net':-100.}]}]
        a=learn(w)['UP']
        self.assertEqual(a['slots'],2)
        self.assertAlmostEqual(a['mean_net_bps'],0.)
        self.assertFalse(a['supported'])

    def test_historical_report_no_test_leakage_and_no_mutation(self):
        n=10*1440
        h={s:bars(BASE+n*60,n,slope=.0002) for s in HISTORY_UNIVERSE}
        a=history_report(h,BASE+n*60)
        self.assertEqual(a['state'],'EVALUATED_RESEARCH_ONLY')
        self.assertEqual(set(a['partitions']),{'train','validation','test'})
        cut=a['split_utc_epoch'][1]
        # Only test-period data change; trained cohorts and validation fixed.
        changed=copy.deepcopy(h)
        for rows in changed.values():
            for b in rows:
                if b['t']>=cut:
                    for key in ('o','h','l','c'): b[key]*=1.1
        b=history_report(changed,BASE+n*60)
        self.assertEqual(a['learned_regimes'],b['learned_regimes'])
        self.assertEqual(len(a['walk_forward_development']),2)
        self.assertEqual(a['walk_forward_development'],b['walk_forward_development'])
        self.assertEqual(a['partitions']['validation'],b['partitions']['validation'])
        self.assertEqual(a['validation_passed'],b['validation_passed'])
        self.assertFalse(a['order_authority'])
        self.assertFalse(a['auto_promotion'])
        json.dumps(a,allow_nan=False)

    def test_bounded_and_read_only(self):
        a=MarketLearning(BASE)
        self.assertEqual(a.windows.maxlen,CAPACITY)
        self.assertEqual(history_report({},BASE,memory_ok=lambda:False)['state'],'MEMORY_DEFERRED')
        self.assertEqual(history_report({},BASE)['state'],'INSUFFICIENT_HISTORY')


    def test_quote_received_after_grace_is_not_an_exit(self):
        a=MarketLearning(BASE)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True)
        a.tick(BASE+PERIOD+91,states(BASE+PERIOD+89),lambda _:[],paper=True,enabled=True)
        self.assertEqual(a.report()['results']['always_long']['missing'],1)

    def test_no_arbitrary_action_payload_and_bounded_cohorts(self):
        from market_learning import action_class
        self.assertEqual(action_class({'action':'WAIT_EDGE_tp_before_sl+negative_ev:42'}),'WAIT_EDGE')
        self.assertEqual(action_class({'action':'untrusted-arbitrary-value'}),'OTHER')


    def test_no_measurement_not_zero_and_old_history_is_insufficient(self):
        from market_learning import stats
        self.assertIsNone(stats([],0)['net_bps_sum'])
        self.assertEqual(stats([],1)['net_bps_sum'],0)
        h={s:bars(BASE-20*86400,3000) for s in HISTORY_UNIVERSE}
        self.assertEqual(history_report(h,BASE)['state'],'INSUFFICIENT_HISTORY')
