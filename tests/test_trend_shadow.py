import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import trend_shadow as ts


def epoch(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=UTC).timestamp()


def series(n, start=100.0, step=1.0):
    return [start + i * step for i in range(n)]


class RegimeSwitchTests(unittest.TestCase):
    def test_filter_off_matches_paper_engine_when_spy_below_200d(self):
        spy = series(200, start=200.0, step=1.0) + series(60, start=380.0, step=-1.0)
        closes = {'SPY': spy, 'UP': series(260, step=1.0)}
        self.assertEqual(ts.stock_targets(closes), ({}, 'RISK_OFF'))
        w, _ = ts.stock_targets(closes, regime_filter=False)
        self.assertEqual(w, {'UP': 1.0})
        self.assertEqual(ts.paper_like_targets(closes, {})[0].get('UP'), None)
        self.assertIn('UP', ts.paper_like_targets(closes, {}, regime_filter=False)[0])


class PaperLikeTests(unittest.TestCase):
    def test_sizes_like_paper_engine_and_ranks_strongest_first(self):
        closes = {'SPY': series(260), 'WEAK': series(260, step=0.05), 'STRONG': series(260, step=3.0)}
        w, regime = ts.paper_like_targets(closes, {})
        self.assertEqual(regime, 'RISK_ON')
        self.assertEqual(sorted(w), ['SPY', 'STRONG', 'WEAK'])
        self.assertTrue(all(abs(v - 0.02) < 1e-9 for v in w.values()))
        self.assertLessEqual(sum(w.values()), 0.20 + 1e-9)

    def test_total_capped_and_limited_room_goes_to_strongest(self):
        closes = {'SPY': series(260)}
        for i in range(30):
            closes[f'N{i:02d}'] = series(260, step=0.1 + i * 0.01)
        w, _ = ts.paper_like_targets(closes, {})
        self.assertLessEqual(sum(w.values()), 0.20 + 1e-9)
        # held names keep their weight; new ones only fill the room, best first
        held = {'N00': 0.19}
        w2, _ = ts.paper_like_targets(closes, held)
        self.assertEqual(w2['N00'], 0.19)
        self.assertEqual([s for s in w2 if s != 'N00'][:1], ['SPY'])
        self.assertLessEqual(sum(w2.values()), 0.20 + 1e-9)

    def test_risk_off_keeps_only_trending_etfs_and_drops_stocks(self):
        closes = {'SPY': series(260, start=500, step=-1.0), 'AAA': series(260), 'GLD': series(260)}
        w, regime = ts.paper_like_targets(closes, {'AAA': 0.02})
        self.assertEqual(regime, 'RISK_OFF')
        self.assertNotIn('AAA', w)
        self.assertIn('GLD', w)

    def test_step_tracks_paper_like_sleeve_with_cash(self):
        closes = {'SPY': series(260), 'AAA': series(260)}
        state, row = ts.step({}, '2026-12-14', closes, None, None, {'SPY', 'AAA'})
        self.assertEqual(row['paper_like_positions'], 2)
        self.assertLessEqual(sum(state['paper_like']['weights'].values()), 0.20 + 1e-9)
        self.assertLess(row['paper_like_nav'], 1.0)  # costs only; most of it is cash


class TargetTests(unittest.TestCase):
    def test_risk_on_picks_names_above_average(self):
        closes = {'SPY': series(210), 'UP': series(120), 'DOWN': series(120, 300, -1)}
        weights, regime = ts.stock_targets(closes)
        self.assertEqual(regime, 'RISK_ON')
        self.assertEqual(weights, {'UP': 1.0})

    def test_risk_off_when_spy_below_long_average(self):
        closes = {'SPY': series(210, 400, -1), 'UP': series(120)}
        self.assertEqual(ts.stock_targets(closes), ({}, 'RISK_OFF'))

    def test_short_regime_history_holds_nothing(self):
        self.assertEqual(ts.stock_targets({'SPY': series(50), 'UP': series(120)}),
                         ({}, 'REGIME_HISTORY_SHORT'))

    def test_breakout_enters_on_new_high_and_exits_on_low(self):
        flat = [100.0] * 225
        weights, held = ts.crypto_targets({'BTC/USD': flat + [101.0]}, set())
        self.assertEqual(held, ['BTC/USD'])
        self.assertEqual(weights, {'BTC/USD': 1.0})
        # Held and still above the 10-day low: stays in.
        self.assertEqual(ts.crypto_targets({'BTC/USD': flat + [100.0]}, {'BTC/USD'})[1], ['BTC/USD'])
        # Not held and no breakout: stays out.
        self.assertEqual(ts.crypto_targets({'BTC/USD': flat + [100.0]}, set())[1], [])
        # Close below the 10-day low exits.
        self.assertEqual(ts.crypto_targets({'BTC/USD': flat + [99.0]}, {'BTC/USD'})[1], [])


    def test_entry_needs_coin_above_its_200_day_average(self):
        # Breakout above the 20-day high but still below the 200-day average.
        falling = [200.0] * 200 + [100.0] * 25 + [101.0]
        self.assertEqual(ts.crypto_targets({'BTC/USD': falling}, set())[1], [])

    def test_altcoin_entry_needs_btc_above_its_200_day_average(self):
        coin = [100.0] * 225 + [101.0]
        btc_down = [200.0] * 200 + [100.0] * 26
        self.assertEqual(ts.crypto_targets({'ETH/USD': coin, 'BTC/USD': btc_down}, set())[1], [])
        btc_up = [100.0] * 225 + [101.0]
        self.assertIn('ETH/USD', ts.crypto_targets({'ETH/USD': coin, 'BTC/USD': btc_up}, set())[1])
        # No BTC data at all blocks the buy.
        self.assertEqual(ts.crypto_targets({'ETH/USD': coin}, set())[1], [])

    def test_short_history_blocks_entry(self):
        self.assertEqual(ts.crypto_targets({'BTC/USD': [100.0] * 25 + [101.0]}, set())[1], [])

    def test_filter_never_forces_an_exit(self):
        # Held coin below its 200-day average but above its 10-day low stays held.
        held = [200.0] * 200 + [100.0] * 26
        self.assertEqual(ts.crypto_targets({'BTC/USD': held}, {'BTC/USD'})[1], ['BTC/USD'])

class EtfTests(unittest.TestCase):
    def test_trending_etfs_held_rest_in_cash_etf(self):
        closes = {'GLD': series(210), 'TLT': series(210, 400, -1), 'SHY': [80.0] * 210}
        w = ts.etf_targets(closes)
        self.assertAlmostEqual(w['GLD'], 1 / len(ts.ETFS))
        self.assertNotIn('TLT', w)
        self.assertAlmostEqual(sum(w.values()), 1.0)

    def test_etf_sleeve_does_not_leak_into_stock_sleeve(self):
        closes = {'SPY': series(210), 'UP': series(120), 'GLD': series(210), 'SHY': [80.0] * 210}
        state, row = ts.step({}, '2026-12-07', closes, None, {}, stock_universe={'SPY', 'UP'})
        self.assertEqual(sorted(state['stock']['weights']), ['UP'])
        self.assertIn('GLD', state['etf']['weights'])
        self.assertEqual(row['etf_positions'], 2)  # SPY and GLD trend; SHY is cash


class NavTests(unittest.TestCase):
    def test_costs_and_marking(self):
        sleeve, gross, turnover = ts._apply({}, {'A': 10.0}, {'A': 1.0}, 5.0)
        self.assertAlmostEqual(turnover, 1.0)
        self.assertAlmostEqual(sleeve['nav'], 1 - 5e-4)
        sleeve, gross, turnover = ts._apply(sleeve, {'A': 11.0}, None, 5.0)
        self.assertAlmostEqual(gross, 0.1)
        self.assertAlmostEqual(turnover, 0.0)
        self.assertAlmostEqual(sleeve['nav'], (1 - 5e-4) * 1.1)
        sleeve, _, turnover = ts._apply(sleeve, {'A': 11.0}, {}, 5.0)
        self.assertAlmostEqual(turnover, 1.0)
        self.assertAlmostEqual(sleeve['nav'], (1 - 5e-4) * 1.1 * (1 - 5e-4))

    def test_drift_counts_in_rebalance_turnover(self):
        sleeve, _, _ = ts._apply({}, {'A': 10.0, 'B': 10.0}, {'A': 0.5, 'B': 0.5}, 0.0)
        sleeve, _, turnover = ts._apply(sleeve, {'A': 20.0, 'B': 10.0}, {'A': 0.5, 'B': 0.5}, 0.0)
        # Drifted to 2/3 and 1/3, so 1/6 + 1/6 is traded back.
        self.assertAlmostEqual(turnover, 1 / 3)


class StepTests(unittest.TestCase):
    def setUp(self):
        self.stocks = {'SPY': series(210), 'UP': series(120)}
        self.crypto = {'BTC/USD': [100.0] * 225 + [101.0]}

    def test_step_is_idempotent_per_day_and_has_no_authority(self):
        state, row = ts.step({}, '2026-12-11', self.stocks, '2026-12-12', self.crypto)
        self.assertIsNotNone(row)
        self.assertIs(state['order_authority'], False)
        self.assertIs(state['auto_promotion'], False)
        self.assertEqual(row['stock_positions'], 1)
        self.assertEqual(row['crypto_positions'], 1)
        again, none = ts.step(state, '2026-12-11', self.stocks, '2026-12-12', self.crypto)
        self.assertIsNone(none)
        self.assertEqual(again['history'], state['history'])

    def test_crypto_advances_on_weekend_without_stock_session(self):
        state, _ = ts.step({}, '2026-12-11', self.stocks, '2026-12-11', self.crypto)
        moved = dict(self.crypto, **{'BTC/USD': self.crypto['BTC/USD'] + [110.0]})
        state, row = ts.step(state, '2026-12-11', self.stocks, '2026-12-12', moved)
        self.assertIsNotNone(row)
        self.assertFalse(row['stock_rebalanced'])
        self.assertGreater(row['crypto_nav'], 1.05)

    def test_stocks_rebalance_once_per_week(self):
        state, row = ts.step({}, '2026-12-07', self.stocks, None, {})
        self.assertTrue(row['stock_rebalanced'])
        state, row = ts.step(state, '2026-12-08', self.stocks, None, {})
        self.assertFalse(row['stock_rebalanced'])
        state, row = ts.step(state, '2026-12-14', self.stocks, None, {})
        self.assertTrue(row['stock_rebalanced'])

    def test_history_is_bounded(self):
        state = {'history': [{'stock_day': 'x'}] * ts.HISTORY_LIMIT}
        state, _ = ts.step(state, '2026-12-11', self.stocks, None, {})
        self.assertEqual(len(state['history']), ts.HISTORY_LIMIT)


def bars(symbol_days):
    out = {}
    for s, (days, closes) in symbol_days.items():
        out[s] = [{'t': d + ('T00:00:00Z' if '/' in s else 'T05:00:00Z'), 'c': c}
                  for d, c in zip(days, closes)]
    return out


class TickTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        (self.root / 'control.json').write_text(json.dumps({'symbols': ['UP', 'BTC/USD', 'bad sym']}))
        self.calls = []

    def tearDown(self):
        self.dir.cleanup()

    def fetch(self, kind, symbols, start):
        self.calls.append((kind, tuple(symbols)))
        if kind == 'stocks':
            days = ['2026-12-10', '2026-12-11', '2026-12-12']
            return bars({'SPY': (days, [500, 501, 502]), 'UP': (days, [10, 11, 12])})
        days = ['2026-12-11', '2026-12-12', '2026-12-13']
        return bars({'BTC/USD': (days, [1, 2, 3])})

    def test_paper_is_required(self):
        result = ts.tick(self.root, epoch('2026-12-12 23:00'), paper=False, fetch=self.fetch)
        self.assertEqual(result['state'], 'PAPER_REQUIRED')
        self.assertEqual(self.calls, [])

    def test_not_due_before_hour(self):
        result = ts.tick(self.root, epoch('2026-12-13 21:59'), paper=True, fetch=self.fetch)
        self.assertEqual(result['state'], 'NOT_DUE')
        self.assertEqual(self.calls, [])

    def test_evaluates_once_per_day_using_completed_bars_only(self):
        result = ts.tick(self.root, epoch('2026-12-12 22:30'), paper=True, fetch=self.fetch)
        self.assertEqual(result['state'], 'EVALUATED')
        self.assertIs(result['order_authority'], False)
        state = ts.read_state(self.root)
        # Today's US session is complete after 22 UTC; today's crypto day is not.
        self.assertEqual(state['stock_day'], '2026-12-12')
        self.assertEqual(state['crypto_day'], '2026-12-11')
        self.assertEqual(self.calls[0][0], 'stocks')
        self.assertTrue({'SPY', 'UP', 'EFA', 'GLD', 'SHY'} <= set(self.calls[0][1]))
        self.assertNotIn('bad sym', self.calls[0][1])
        again = ts.tick(self.root, epoch('2026-12-12 23:30'), paper=True, fetch=self.fetch)
        self.assertEqual(again['state'], 'NOT_DUE')
        self.assertEqual(len(self.calls), 2)

    def test_missing_data_is_reported_and_not_marked_done(self):
        result = ts.tick(self.root, epoch('2026-12-12 22:30'), paper=True,
                         fetch=lambda kind, symbols, start: {})
        self.assertEqual(result['state'], 'DATA_UNAVAILABLE')
        self.assertEqual(ts.read_state(self.root), {})

    def test_corrupt_state_starts_fresh(self):
        (self.root / ts.STATE_FILE).write_text('{not json')
        self.assertEqual(ts.read_state(self.root), {})


if __name__ == '__main__':
    unittest.main()


class CryptoTrailingStopTest(unittest.TestCase):
    def test_stop_only_moves_up(self):
        stops = {}
        up = [100.0] * 200 + [float(100 + i) for i in range(1, 30)]
        _, held = ts.crypto_targets({'BTC/USD': up}, {'BTC/USD'}, stops)
        self.assertEqual(held, ['BTC/USD'])
        high = stops['BTC/USD']
        # A dip that stays above the stop keeps the coin and never lowers it.
        _, held = ts.crypto_targets({'BTC/USD': up + [up[-1] - 1]}, {'BTC/USD'}, stops)
        self.assertEqual(held, ['BTC/USD'])
        self.assertGreaterEqual(stops['BTC/USD'], high)

    def test_close_below_midline_exits_and_clears_stop(self):
        stops = {'BTC/USD': 120.0}
        up = [100.0] * 200 + [float(100 + i) for i in range(1, 30)]
        _, held = ts.crypto_targets({'BTC/USD': up + [110.0]}, {'BTC/USD'}, stops)
        self.assertEqual(held, [])
        self.assertNotIn('BTC/USD', stops)

    def test_size_mult_only_shrinks(self):
        calm = [100.0 + 0.01 * (i % 2) for i in range(40)]
        wild = [100.0 * (1.1 if i % 2 else 0.9) for i in range(40)]
        self.assertEqual(ts.crypto_size_mult({'X': calm}, 'X'), 1.0)
        self.assertLess(ts.crypto_size_mult({'X': wild}, 'X'), 0.5)
        self.assertEqual(ts.crypto_size_mult({'X': [1.0] * 5}, 'X'), 1.0)
