"""Regression: select replay slots from observed past, not missing or profitable future."""
import tempfile
import unittest
from tests.test_v7_historical_replay import AT,minute_bars
from tests.test_v7_historical_paths import init,store,row
from v7_historical_replay import replay_series,archive_replay
from trading_intelligence_v6 import iso

class ReplayCoverageTests(unittest.TestCase):
    def test_off_grid_available_history_is_reused(self):
        at=AT+1800
        rows,meta=replay_series(minute_bars(at), 'CRYPTO',at+3660)
        self.assertEqual([r[0] for r in rows['ENTRY']],[at])
        self.assertEqual(meta['slots_planned'],1)
        self.assertEqual(meta.get('missing_asof',0),0)

    def test_missing_future_does_not_choose_away_the_candidate(self):
        at=AT+1800
        source=minute_bars(at)
        rows,meta=replay_series([b for b in source if b['t']<at], 'CRYPTO',at+3660)
        self.assertEqual(meta['slots_planned'],1)
        self.assertEqual(meta['ENTRY_selected'],1)
        self.assertEqual(meta['ENTRY_missing'],1)
        self.assertEqual(rows['ENTRY'],[])

    def test_archive_reuses_off_grid_and_same_clock_context(self):
        at=AT+1800
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            for d in (1,2,3):
                for_start=at-300-d*86400
                store(path,'BTC/USD','crypto',[row(for_start+i*60) for i in range(20)])
            bars=[dict(b,t=iso(b['t'])) for b in minute_bars(at)]
            store(path,'BTC/USD','crypto',bars)
            original=path.read_bytes()
            pairs={'ENTRY':[],'EXIT':[]}
            got,meta=archive_replay(root,'CRYPTO',('BTC/USD',),at+3660,signal_rows=pairs)
            self.assertFalse(meta['partial'])
            self.assertEqual([r[0] for r in got['ENTRY']],[at])
            self.assertEqual(pairs['ENTRY'][0][1][-3],1.)
            self.assertEqual(pairs['EXIT'][0][1][-3],1.)
            self.assertEqual(path.read_bytes(),original)

    def test_archive_ignores_other_feed_and_reports_partial_read(self):
        at=AT+1800
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            bars=[dict(b,t=iso(b['t'])) for b in minute_bars(at)]
            store(path,'BTC/USD','crypto',[b for b in bars if b['t']!=iso(at-60)])
            store(path,'BTC/USD','iex',[row(at-60)])
            got,meta=archive_replay(root,'CRYPTO',('BTC/USD',),at+3660)
            self.assertEqual(got['ENTRY'],[])
            self.assertFalse(meta['partial'])
            _,meta=archive_replay(root,'CRYPTO',('BTC/USD',),at+3660,memory_ok=lambda:False)
            self.assertTrue(meta['partial'])
