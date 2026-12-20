"""Crypto stress filter (C2): same decisions as the backtest on known dates."""
import json
import tempfile
import unittest
from pathlib import Path

import crypto_trend_paper as ct
import trend_shadow as ts
from test_crypto_trend_paper import PAPER, Base, daily, epoch

DATA = json.loads((Path(__file__).parent / 'data' / 'btc_stress_backtest.json').read_text(encoding='utf-8'))
SERIES = [(d, c) for d, c in DATA['closes']]
STRESS = set(DATA['stress_days'])
NEED = ts.STRESS_HIST_DAYS + ts.STRESS_VOL_DAYS + 1


class FilterMatchesBacktest(unittest.TestCase):
    def test_every_day_matches_backtest_flag(self):
        checked = flagged = 0
        for i in range(NEED - 1, len(SERIES) - 1):  # last bar may be an unfinished day
            window = SERIES[i - NEED + 1:i + 1]
            if (SERIES[i][0] < '2019-01-01'):
                continue
            flag, _ = ts.market_distress(window)
            self.assertIs(flag, SERIES[i][0] in STRESS, SERIES[i][0])
            checked += 1
            flagged += flag
        self.assertGreater(checked, 2000)
        self.assertGreater(flagged, 100)

    def test_known_dates(self):
        by_day = {d: i for i, (d, _) in enumerate(SERIES)}
        for day, expected in (('2019-07-21', True), ('2020-03-16', True), ('2022-06-15', True),
                              ('2021-01-10', False), ('2023-06-01', False)):
            i = by_day[day]
            flag, info = ts.market_distress(SERIES[i - NEED + 1:i + 1])
            self.assertEqual(flag, expected, (day, info))

    def test_missing_or_bad_data_gives_unknown_never_true(self):
        window = SERIES[-NEED - 5:-1]
        self.assertIsNone(ts.market_distress(window[-(NEED - 1):])[0])      # too short
        self.assertIsNone(ts.market_distress(None)[0])
        gap = list(SERIES[-NEED - 6:-5])
        del gap[100]
        self.assertIsNone(ts.market_distress(gap + SERIES[-5:-1])[0])
        bad = list(window[-NEED:])
        bad[50] = (bad[50][0], float('nan'))
        self.assertIsNone(ts.market_distress(bad)[0])


def stress_btc_series():
    """A real stress day from the backtest, as bar dicts ending 2026-12-13."""
    i = {d: k for k, (d, _) in enumerate(SERIES)}['2022-06-15']
    closes = [c for _, c in SERIES[i - 399:i + 1]]
    return closes


class EngineStress(Base):
    def setUp(self):
        super().setUp()
        calm = [100.0] * 399 + [101.0]
        self.calm = {'BTC/USD': calm, 'ETH/USD': [100.0] * 400}
        self.bars = daily(self.calm)

    def make_stress(self, last_day='2026-12-13'):
        btc = stress_btc_series()
        # ETH breaks out on the last day so the ordinary rules would buy it
        eth = [100.0] * 399 + [101.0]
        self.bars = daily({'BTC/USD': btc, 'ETH/USD': eth}, last_day=last_day)

    def test_ordinary_day_logs_flag_false_and_buys(self):
        r = self.tick('2026-12-14 00:15')
        self.assertIs(r['market_distress'], False)
        self.assertEqual(r['target_held'], ['BTC/USD'])
        decision = [h for h in ct.read_state(self.root)['history'] if h['event'] == 'DECISION'][-1]
        self.assertIs(decision['market_distress'], False)
        self.assertIn('vol_p80', decision['distress_info'])

    def test_stress_blocks_new_buys_and_logs_flag(self):
        self.make_stress()
        r = self.tick('2026-12-14 00:15')
        self.assertIs(r['market_distress'], True)
        self.assertEqual(r['target_held'], [])
        self.assertEqual(self.api.submitted, [])
        decision = [h for h in ct.read_state(self.root)['history'] if h['event'] == 'DECISION'][-1]
        self.assertIs(decision['market_distress'], True)

    def test_stress_sells_everything_then_ordinary_rules_resume(self):
        self.tick('2026-12-14 00:15')  # buys BTC on the calm day
        self.assertEqual(len(self.api.submitted), 1)
        self.tick('2026-12-14 00:20')  # settle the order
        self.make_stress('2026-12-14')
        r = self.tick('2026-12-15 00:15')
        self.assertTrue(r['market_distress'])
        self.assertEqual(r['exits'], ['BTC/USD'])
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        self.tick('2026-12-15 00:20')
        self.assertEqual(ct.owned_symbols(self.root), frozenset())
        self.assertEqual(ct.read_state(self.root)['crypto_stops'], {})
        # flag gone: the ordinary breakout rule gives a valid entry again
        self.bars = daily({'BTC/USD': [100.0] * 399 + [101.0, 102.0], 'ETH/USD': [100.0] * 401},
                          last_day='2026-12-15')
        r = self.tick('2026-12-16 00:15')
        self.assertIs(r['market_distress'], False)
        self.assertEqual(r['target_held'], ['BTC/USD'])

    def test_short_btc_history_blocks_buys_but_keeps_holdings(self):
        self.bars = daily({'BTC/USD': [100.0] * 225 + [101.0], 'ETH/USD': [100.0] * 226})
        r = self.tick('2026-12-14 00:15')
        self.assertIsNone(r['market_distress'])
        self.assertEqual(r['target_held'], [])
        self.assertEqual(self.api.submitted, [])

    def test_unknown_stress_does_not_sell_existing_position(self):
        self.tick('2026-12-14 00:15')
        self.bars = daily({'BTC/USD': [100.0] * 225 + [101.0, 102.0], 'ETH/USD': [100.0] * 227},
                          last_day='2026-12-14')
        r = self.tick('2026-12-15 00:15')
        self.assertIsNone(r['market_distress'])
        self.assertEqual(r['exits'], [])
        self.assertEqual(r['target_held'], ['BTC/USD'])


if __name__ == '__main__':
    unittest.main()
