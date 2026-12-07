"""Causal signal research and forward-only shadow evidence."""
import unittest
from collections import Counter
from tests.test_v7_historical_replay import AT,minute_bars
from v7_historical_replay import _index,_slice,replay_window
from v7_signal_intelligence import signal_features,SIGNAL_FEATURES,paired_comparison

class SignalResearchTests(unittest.TestCase):
    def test_asof_features_and_explicit_missing_context(self):
        first=_index(minute_bars(AT,1),AT+3600)
        other=_index(minute_bars(AT,-1),AT+3600)
        a=signal_features(_slice(first,AT-3900,13),AT,'CRYPTO')
        b=signal_features(_slice(other,AT-3900,13),AT,'CRYPTO')
        self.assertEqual(a,b)
        self.assertEqual(len(a),len(SIGNAL_FEATURES))
        self.assertEqual(a[-3:], [0.,0.,0.])  # clock support, RS, RS support
        self.assertIsNone(signal_features(_slice(first,AT-3600,12),AT,'CRYPTO'))

    def test_same_clock_uses_only_previous_days_and_matched_benchmark(self):
        idx=_index(minute_bars(AT),AT+3600)
        past=_slice(idx,AT-3900,13)
        last=past[-1]
        refs={last['t']-d*86400:{**last,'t':last['t']-d*86400,'v':last['v']/2}
              for d in (1,2,3)}
        refs[last['t']+86400]={**last,'v':999999}
        a=signal_features(past,AT,'CRYPTO',history=refs,benchmark=past)
        self.assertEqual(a[-4:], [2.,1.,0.,1.])
        wrong=[dict(b,t=b['t']-300) for b in past]
        self.assertEqual(signal_features(past,AT,'CRYPTO',history=refs,benchmark=wrong)[-1],0.)

    def test_paired_challenger_keeps_identical_labels_and_baseline(self):
        pairs={'ENTRY':[],'EXIT':[]}
        base=replay_window(minute_bars(AT),AT,'CRYPTO',Counter(),signal_rows=pairs)
        for kind,r in base.items():
            self.assertEqual(len(pairs[kind]),1)
            row=pairs[kind][0]
            self.assertEqual((row[0],row[2],row[3]),(r[0],r[2],r[3]))
            self.assertEqual(row[1][:len(r[1])],r[1])
            self.assertEqual(len(row[1]),len(r[1])+len(SIGNAL_FEATURES))
        report=paired_comparison([base['ENTRY']],pairs['ENTRY'],('x',)*len(base['ENTRY'][1]),'plan_net')
        self.assertEqual(report['common_samples'],1)
        self.assertFalse(report['order_authority'])
