"""Fixed, research-only regime routing on shared completed input windows."""
import math
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

from paper_research import aggregate, hour_context_ready
from v7_multistrategy import (SCHEMA, POLICIES, decisions, evaluate_series,
                             summarize, HOLD_MINUTES, GRID_SECONDS)

BASE=1704067200

def minutes(n, start=BASE):
    return [{'t':start+i*60,'o':100+i*.002,'h':100.1+i*.002,
             'l':99.9+i*.002,'c':100.01+i*.002,'v':10.}
            for i in range(n)]

def hours_stock():
    zone=ZoneInfo('America/New_York')
    end=datetime(2024,2,9,15,tzinfo=zone)
    hours=[]
    while len(hours)<51:
        if end.weekday()<5 and 10<=end.hour<=15:
            t=end.timestamp()
            hours.append({'t':t,'end':t+3600,'c':100.,'v':10.})
        end-=timedelta(hours=1)
    return hours[::-1]

class MultiStrategyTests(unittest.TestCase):
    def test_stock_hours_allow_only_expected_session_gaps(self):
        good=hours_stock()
        self.assertTrue(hour_context_ready(good,'STOCK'))
        self.assertFalse(hour_context_ready(good,'CRYPTO'))
        broken=good[:25]+good[26:]
        self.assertFalse(hour_context_ready(broken,'STOCK'))
        self.assertFalse(hour_context_ready([good[0]]+good[1:25]+[good[24]]+good[26:],'STOCK'))

    def test_routing_reuses_setups_and_missing_context_is_not_cash(self):
        five=aggregate(minutes(180),5)
        fake=lambda bars,hourly,strategy,**kwargs: {'strategy':strategy} if strategy in ('sma_reference','trend_pullback','range_reversion') else None
        with patch('v7_multistrategy.setup',side_effect=fake), \
             patch('v7_multistrategy.atr_adx',return_value=(1.,28.)):
            votes,route=decisions(five,[],'CRYPTO')
            self.assertIsNone(votes['adaptive_regime'])
            self.assertIsNone(votes['trend_pullback'])
            self.assertTrue(votes['sma_reference'])
            self.assertEqual(route,'UNKNOWN_HOURLY')
            hourly=aggregate(minutes(51*60,BASE-48*3600),60)
            votes,route=decisions(five,hourly,'CRYPTO')
            self.assertEqual(route,'trend_pullback')
            self.assertTrue(votes['adaptive_regime'])
        with patch('v7_multistrategy.setup',side_effect=fake), \
             patch('v7_multistrategy.atr_adx',return_value=(1.,12.)):
            votes,route=decisions(five,[],'CRYPTO')
            self.assertEqual(route,'range_reversion')
            self.assertTrue(votes['adaptive_regime'])

    def test_shared_window_no_future_information_and_missing_outcome(self):
        bars=minutes(600)
        now=BASE+600*60
        seen=[]
        def vote(past,hourly,market):
            at=past[-1]['end']
            self.assertTrue(all(b['end']<=at for b in hourly))
            seen.append(at)
            return {p:(p in ('sma_reference','adaptive_regime')) for p in POLICIES},'sma_reference'
        with patch('v7_multistrategy.decisions',side_effect=vote), \
             patch('v7_multistrategy.entry_inputs',return_value=([],{'minutes':HOLD_MINUTES},64.)), \
             patch('v7_multistrategy.path_label',return_value=None):
            rows,meta=evaluate_series(bars,'CRYPTO',now,cap=12)
        self.assertTrue(rows)
        self.assertEqual(seen,[r['at'] for r in rows])
        report=summarize(rows,{'symbols_read':1,'partial':False})
        for r in rows:
            self.assertIsNone(r['net_bps'])
            self.assertLessEqual(r['at']+HOLD_MINUTES*60,now)
        stats=report['periods']['holdout']['policies']['adaptive_regime']
        self.assertGreater(stats['selected'],0)
        self.assertEqual(stats['selected'],stats['missing_outcomes'])
        self.assertIsNone(stats['mean_selected_net_bps'])
        self.assertFalse(report['order_authority'])
        self.assertFalse(report['auto_promotion'])

    def test_equal_slot_pair_and_cost_stress_and_unknown(self):
        def row(at,a,b,net):
            return {'at':at,'period':'holdout','votes':{**dict.fromkeys(POLICIES,False),
                    'adaptive_regime':a,'sma_reference':b},'route':'test','net_bps':net}
        rows=[row(BASE,True,False,40.),row(BASE,True,False,20.),
              row(BASE+GRID_SECONDS,False,True,-10.),
              row(BASE+2*GRID_SECONDS,None,True,99.),
              row(BASE+3*GRID_SECONDS,True,False,None)]
        report=summarize(rows,{'symbols_read':2,'partial':True})
        p=report['periods']['holdout']
        self.assertEqual(p['policies']['adaptive_regime']['unknown_inputs'],1)
        self.assertEqual(p['policies']['adaptive_regime']['missing_outcomes'],1)
        self.assertEqual(p['policies']['adaptive_regime']['mean_selected_net_bps'],30.)
        self.assertEqual(p['policies']['adaptive_regime']['stress_selected_mean_bps'],5.)
        pair=p['adaptive_vs_sma']
        self.assertEqual(pair['common_slots'],2)
        self.assertEqual(pair['common_windows'],3)
        self.assertEqual(pair['equal_slot_delta_bps'],20.)
        self.assertTrue(report['partial'])
        self.assertEqual(report['schema'],SCHEMA)
        self.assertFalse(report['activation_ready'])

    def test_budget_deferral_and_no_samples(self):
        rows,meta=evaluate_series(minutes(600),'CRYPTO',BASE+600*60,guard=lambda:False)
        self.assertFalse(rows)
        self.assertTrue(meta['partial'])
        self.assertEqual(summarize(rows,meta)['state'],'INSUFFICIENT_EVIDENCE')

if __name__=='__main__':
    unittest.main()
