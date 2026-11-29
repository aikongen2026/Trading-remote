import unittest
from types import SimpleNamespace
from unittest.mock import patch
from trade_health import canonical_bars
from adaptive_edge import dynamic_universe
from paper_research import replay, select_research_candidate
from test_paper_research import candles, BASE

class StrategyReviewTests(unittest.TestCase):
    def test_timestamp_aliases_deduplicate(self):
        b={'t':'2026-01-01T00:00:00Z','o':1,'h':2,'l':1,'c':2,'v':1}
        self.assertEqual(len(canonical_bars([b,{**b,'t':'2026-01-01T00:00:00+00:00'}])),1)
    def test_priority_preserves_cap(self):
        names=['S'+str(i) for i in range(30)]
        active,_=dynamic_universe(names,{}, {},SimpleNamespace(global_risk=85),top_n=75,priority_symbols={'S29'})
        self.assertEqual(len(active),12)
        self.assertIn('S29',active)
    def test_censored_gap_does_not_end_whole_replay(self):
        rows=candles(700)
        del rows[170]
        for b in rows:
            if b['t']==BASE+500*60: b.update(o=100,h=104,l=99.5,c=103)
        def signal(r,h,s):
            if r[-1]['end'] in (BASE+160*60,BASE+500*60):
                return {'price':100,'stop':99,'target':103,'atr':.5}
        # First position must survive until the missing bar.
        for b in rows:
            if BASE+160*60<=b['t']<BASE+170*60: b.update(o=100,h=101,l=99.5,c=100)
        diag={}
        with patch('paper_research.setup',side_effect=signal):
            trades,_=replay(rows,'sma_reference',fee_bps=0,spread_bps=0,slippage_bps=0,diagnostics=diag)
        self.assertEqual(diag.get('gap_censored'),1)
        self.assertEqual(len(trades),1)
    def test_selection_rejects_small_samples(self):
        m={'data_ready':True,'gap_censored':0,'development':{'trades':5,'net_expectancy_bps':100,'profit_factor':2},'holdout':{'trades':5,'net_expectancy_bps':100,'profit_factor':2},'holdout_lower_mean_bps':50}
        self.assertIsNone(select_research_candidate([m])['candidate'])
