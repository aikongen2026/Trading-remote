"""Research replay checks: chronological inputs, hypothetical positions and no order authority."""
import unittest
from collections import Counter
from v7_historical_replay import replay_window, replay_series, REPLAY_SCHEMA, FEATURES, EXIT_FEATURES
from v7_plan_learning import path_label

AT=1764604800  # replaced with a grid-aligned UTC reference below
AT=AT//7200*7200

def minute_bars(at,direction=1):
    bars=[]
    for i in range(-65,60):
        p=100.0 if i<15 else 100.0+direction*(i-14)*.04
        bars.append({'t':at+i*60,'o':p,'h':p+.001,'l':p-.001,'c':p,'v':10.})
    return bars

class HistoricalReplayTests(unittest.TestCase):
    def test_entry_and_exit_use_only_asof_inputs(self):
        a=Counter();b=Counter()
        x=replay_window(minute_bars(AT,1),AT,'CRYPTO',a)
        y=replay_window(minute_bars(AT,-1),AT,'CRYPTO',b)
        self.assertEqual(set(x),{'ENTRY','EXIT'})
        self.assertEqual(set(y),{'ENTRY','EXIT'})
        self.assertEqual(x['ENTRY'][1],y['ENTRY'][1])
        self.assertEqual(x['EXIT'][1],y['EXIT'][1])
        self.assertEqual(len(x['ENTRY'][1]),len(FEATURES))
        self.assertEqual(len(x['EXIT'][1]),len(EXIT_FEATURES))
        self.assertGreater(x['ENTRY'][2],0)
        self.assertLess(y['ENTRY'][2],0)
        self.assertLess(x['EXIT'][2],0)
        self.assertGreater(y['EXIT'][2],0)

    def test_no_missing_minute_fill_or_all_zero_volume_bucket(self):
        rows=minute_bars(AT)
        for broken in ([r for r in rows if r['t']!=AT+30*60],
                       [dict(r,v=0.) if AT+30*60<=r['t']<AT+35*60 else r for r in rows]):
            c=Counter()
            got=replay_window(broken,AT,'CRYPTO',c)
            self.assertFalse(got)
            self.assertEqual(c['ENTRY_missing'],1)
            self.assertEqual(c['EXIT_missing'],1)
        # Zero-volume source minutes inside a traded, complete five-minute
        # reference bucket are not fictional fills or fabricated minutes.
        c=Counter()
        got=replay_window([dict(r,v=0.) if r['t']==AT+30*60 else r for r in rows],AT,'CRYPTO',c)
        self.assertIn('ENTRY',got)

    def test_no_simulated_exit_after_earlier_stop(self):
        rows=minute_bars(AT)
        rows[65]['l']=98.
        c=Counter()
        got=replay_window(rows,AT,'CRYPTO',c)
        self.assertEqual(got['ENTRY'][3],'STOP')
        self.assertNotIn('EXIT',got)
        self.assertEqual(c['EXIT_already_closed'],1)

    def test_conflicting_minute_rejected_and_source_read_only(self):
        rows=minute_bars(AT)
        before=[dict(r) for r in rows]
        c=Counter()
        got=replay_window(rows+[dict(rows[-1],h=rows[-1]['h']+1)],AT,'CRYPTO',c)
        self.assertFalse(got)
        self.assertEqual(rows,before)
        self.assertEqual(c['ENTRY_missing'],1)

    def test_exact_minute_reader_remains_strict(self):
        g={'minutes':15,'tp':.02,'sl':.01,'trail_activate':0.,'trail_stop':0.}
        bars=[{'t':AT+i*300,'o':100.,'h':100.1,'l':99.9,'c':100.,'v':10.} for i in range(3)]
        self.assertIsNone(path_label(bars,AT,g,12.))
        got=path_label(bars,AT,g,12.,bar_seconds=300)
        self.assertEqual(got['hold_minutes'],15)
        self.assertEqual(got['outcome'],'TIMEOUT')

    def test_fixed_slot_selection_is_bounded_and_mature(self):
        bars=[]
        for i in range(8):
            bars.extend(minute_bars(AT+i*14400,1 if i%2 else -1))
        rows,meta=replay_series(bars,'CRYPTO',AT+8*14400,cap=3)
        self.assertLessEqual(len(rows['ENTRY']),3)
        self.assertLessEqual(len(rows['EXIT']),3)
        self.assertLessEqual(meta['slots_planned'],3)
        self.assertTrue(all(t+3600<=AT+8*14400 for t,*_ in rows['ENTRY']))
        self.assertEqual(REPLAY_SCHEMA,'v7_counterfactual_5m_v1')
