"""Separate reference research must never supply strict or operational labels."""
import tempfile
import unittest
from collections import Counter

from tests.test_v7_historical_paths import AT,NOW,row,candidate,init,store
from v7_history_recovery import Recovery
from v7_plan_learning import crypto_paths
from research_archive import archive_bars,append


class IndicativeRecoveryTests(unittest.TestCase):
    def test_same_feed_archive_recovers_endpoints_without_relaxing_strict(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT),row(AT+60),row(AT+120,101.)]
            rows[1]['v']=0.
            store(path,'BTC/USD','crypto',[rows[1]])
            archive_bars(root,{'BTC/USD':rows},'crypto_rest_backfill',now=NOW)
            recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
            groups={'ENTRY':[],'EXIT':[]};cov=Counter();references=[]
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},NOW,{},
                              groups,cov,recovery=recovery,reference_rows=references)
            self.assertFalse(meta['partial'])
            self.assertEqual(cov['ENTRY_selected'],1)
            self.assertEqual(cov['ENTRY_missing'],1)
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(recovery.counts['queued'],0)
            entry=meta['indicative_reference']['ENTRY']
            self.assertEqual(entry['measured'],1)
            self.assertEqual(entry['recovered_endpoints'],1)
            self.assertAlmostEqual(entry['mean_net_bps'],88.)
            self.assertEqual(len(references),1)
            self.assertAlmostEqual(references[0][2],88.)

    def test_conflicting_immutable_cache_disallows_indicative_recovery(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT),row(AT+60),row(AT+120,101.)]
            rows[1]['v']=0.
            store(path,'BTC/USD','crypto',[rows[1]])
            archive_bars(root,{'BTC/USD':rows},'crypto_rest_backfill',now=NOW)
            append(root,'v7_price_window',f'crypto:BTC/USD:{int(AT)}:3',
                   {'feed':'crypto','symbol':'BTC/USD','start':int(AT),'minutes':3,
                    'bars':[row(AT+60,102.)]},immutable=True,now=NOW)
            recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
            groups={'ENTRY':[],'EXIT':[]};cov=Counter();references=[]
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},NOW,{},
                              groups,cov,recovery=recovery,reference_rows=references)
            self.assertEqual(cov['ENTRY_missing'],1)
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(meta['indicative_reference']['ENTRY']['measured'],0)
            self.assertEqual(references,[])
            self.assertEqual(recovery.counts['reference_archive_conflict'],1)

    def test_reference_model_is_separate_from_operational_registry(self):
        from trading_intelligence_v6 import train
        with tempfile.TemporaryDirectory() as root:
            result=train(root,{}, {}, {},now=NOW)
            model=result['research_only_models']['crypto_recorded_horizon_reference']
            self.assertFalse(model['order_authority'])
            self.assertFalse(model['activation_ready'])
            self.assertFalse(model['auto_promotion'])
            self.assertEqual(model['samples'],0)
            self.assertNotIn('crypto_recorded_horizon_reference',result['models'])
            self.assertEqual(result['sources']['v7_plan_learning']['crypto_paths']
                                  ['indicative_reference']['entry_fit']['samples'],0)

    def test_reference_fit_retains_real_chronological_model_only_as_research(self):
        from trading_intelligence_v6 import fit_crypto_reference
        from v7_plan_learning import CRYPTO_FEATURES,PLAN_FEATURES
        n=len(CRYPTO_FEATURES+PLAN_FEATURES)
        # Ten distinct days; six hours between observations is not required
        # because each scenario here is a distinct, nonoverlapping 2h slot.
        rows=[(AT+i*7200,[float((i+j)%7) for j in range(n)],
               30. if i%2 else -45.,None) for i in range(120)]
        result=fit_crypto_reference(rows)
        self.assertEqual(result['state'],'TRAINED_SHADOW')
        self.assertEqual(result['samples'],120)
        self.assertGreaterEqual(result['holdout'],30)
        self.assertIsNotNone(result['model'])
        self.assertFalse(result['order_authority'])
        self.assertFalse(result['auto_promotion'])
        self.assertFalse(result['activation_ready'])
        self.assertIn('high_score_cost_stress_bps',result)
