import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from ai_strategy_comparison import compare,recorded_buy,historic
from prospective_ai import update,FILE,FIELDS

class ComparisonTests(unittest.TestCase):
    def test_identical_common_coverage_and_missing_baseline(self):
        rows=[{'t':1704067200+i*86400/12,'p':.7 if i%2 else .3,'net':30 if i%2 else -20,
               'recorded_buy':i%2==0,'positive_ev':None if i==1 else i%2==0} for i in range(120)]
        out=compare(rows)
        c=out['comparisons']['recorded_buy']
        self.assertEqual(c['common_labeled'],120)
        self.assertEqual(c['ai']['selected'],60)
        self.assertEqual(c['baseline']['selected'],60)
        self.assertEqual(c['state'],'EXPLORATORY_ADVANTAGE')
        self.assertEqual(out['comparisons']['positive_ev']['common_labeled'],119)
        self.assertFalse(out['auto_promotion'])
        self.assertIsNone(recorded_buy('unknown'))
        self.assertTrue(recorded_buy('BUY 1 BRACKET'))
    def test_prospective_freezes_prediction_then_marks_later(self):
        t=1704067200
        model={'means':[0.]*9,'scales':[1.]*9,'weights':[0.]*9,'bias':1.}
        ai={'model_id':'0123456789abcdef','models':{'decision_stock':{'model':model}}}
        dbg={**{k:1 for k in FIELDS},'quote_age_sec':0,'ev_bps':-4}
        status={'symbols':{'AAPL':{'market':'STOCK','price':100,'quote_time':'2024-01-01T00:00:00+00:00',
                                  'pos_qty':0,'signal':1,'action':'WAIT_EDGE','debug':dbg}}}
        with tempfile.TemporaryDirectory() as d,patch('prospective_ai.disk_budget',return_value={'small_research_allowed':True}):
            root=Path(d);r=update(root,status,ai,t)
            self.assertEqual(r['rows'],1)
            old=json.loads((root/FILE).read_text())['rows'][0]
            status['symbols']['AAPL'].update(price=101,quote_time='2024-01-01T01:00:00+00:00')
            ai['models']['decision_stock']['model']['bias']=-10
            r=update(root,status,ai,t+3600)
            new=json.loads((root/FILE).read_text())['rows'][0]
            self.assertEqual(old['p'],new['p'])
            self.assertEqual(new['outcome'],'MEASURED')
            self.assertAlmostEqual(new['net'],99)
            self.assertEqual(r['outcomes']['MEASURED'],1)
            # The rolling model changes, but subsequent trial predictions use
            # the original fixed model and ID throughout the trial.
            ai['model_id']='aaaaaaaaaaaaaaaa'
            status['symbols']['AAPL'].update(price=102,quote_time='2024-01-01T01:30:00+00:00')
            r=update(root,status,ai,t+5400)
            latest=json.loads((root/FILE).read_text())['rows'][-1]
            self.assertEqual(latest['model_id'],'0123456789abcdef')
            self.assertEqual(latest['p'],old['p'])
    def test_unknown_or_no_samples_not_a_win(self):
        self.assertEqual(compare([])['comparisons']['recorded_buy']['state'],'INSUFFICIENT_MATCHED_EVIDENCE')
