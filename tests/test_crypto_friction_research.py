"""Crypto friction challenger: no order authority or altered reference outcomes."""
import unittest
from unittest.mock import patch

from tests.test_v7_multistrategy import BASE, minutes
from v7_multistrategy import evaluate_series, summarize, POLICIES, HOLD_MINUTES


def chosen(*args):
    return {p: p == 'sma_reference' for p in POLICIES}, 'fixture'


class CryptoFrictionResearchTests(unittest.TestCase):
    def test_low_volatility_skips_only_challenger_and_keeps_reference(self):
        with patch('v7_multistrategy.decisions', side_effect=chosen):
            rows, meta = evaluate_series(minutes(600), 'CRYPTO', BASE + 600*60)
        self.assertTrue(rows)
        self.assertTrue(all(r['votes']['sma_reference'] for r in rows))
        self.assertTrue(all(r['crypto_friction']['vote'] is False for r in rows))
        self.assertTrue(any(r['net_bps'] is not None for r in rows))
        self.assertEqual(meta['coverage']['minute_bars'], 600)
        self.assertEqual(meta['coverage']['positive_5m_buckets'], 120)
        report = summarize(rows, meta)
        ch = report['crypto_friction_challenger']['periods']['holdout']
        self.assertEqual(ch['selected'], 0)
        self.assertIsNone(ch['mean_selected_net_bps'])
        self.assertEqual(ch['screened_out'], len(rows))
        self.assertFalse(report['order_authority'])

    def test_stressed_cost_hurdle_uses_only_preentry_features(self):
        geometry = {'minutes': HOLD_MINUTES, 'tp': .02, 'sl': .01,
                    'trail_activate': 0., 'trail_stop': 0.}
        for volatility, expected in ((88.99, False), (89., True), (140., True)):
            with self.subTest(volatility=volatility), \
                 patch('v7_multistrategy.decisions', side_effect=chosen), \
                 patch('v7_multistrategy.entry_inputs',
                       return_value=([0.,0.,0.,volatility], geometry,64.)), \
                 patch('v7_multistrategy.path_label',return_value={'net_bps':-30.}):
                rows,_ = evaluate_series(minutes(600),'CRYPTO',BASE+600*60)
            self.assertTrue(rows)
            self.assertTrue(all(r['crypto_friction']['vote'] is expected for r in rows))
            self.assertTrue(all(r['net_bps'] == -30. for r in rows))

    def test_conflicting_minute_not_silently_replaced(self):
        bars=minutes(600)
        at=BASE+3*3600
        original=next(r for r in bars if r['t']==at)
        revised=dict(original,h=original['h']+1)
        with patch('v7_multistrategy.decisions',side_effect=chosen):
            a,meta=evaluate_series(bars+[revised],'CRYPTO',BASE+600*60)
            b,other=evaluate_series([revised]+bars,'CRYPTO',BASE+600*60)
        self.assertEqual(a,b)
        self.assertEqual(meta['coverage']['conflicting_minutes'],1)
        self.assertEqual(other['coverage']['conflicting_minutes'],1)

    def test_missing_challenger_outcomes_never_count_as_cash(self):
        votes={p:p=='sma_reference' for p in POLICIES}
        rows=[{'at':BASE,'period':'holdout','route':'fixture','votes':votes,
               'net_bps':None,'crypto_friction':{'vote':True,'reason':'eligible'}},
              {'at':BASE+7200,'period':'holdout','route':'fixture','votes':votes,
               'net_bps':-10.,'crypto_friction':{'vote':False,'reason':'below_stressed_cost'}}]
        ch=summarize(rows,{})['crypto_friction_challenger']['periods']['holdout']
        self.assertEqual(ch['missing_outcomes'],1)
        self.assertEqual(ch['common_slots'],1)
        self.assertEqual(ch['equal_slot_delta_bps'],10.)
        self.assertEqual(ch['selected'],1)
        self.assertIsNone(ch['mean_selected_net_bps'])

    def test_stock_not_given_crypto_challenger(self):
        rows,meta=evaluate_series(minutes(600),'STOCK',BASE+600*60)
        self.assertNotIn('crypto_friction_challenger',summarize(rows,meta))


if __name__=='__main__':
    unittest.main()
