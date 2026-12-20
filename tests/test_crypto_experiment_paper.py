import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import crypto_experiment_paper as ce
import crypto_trend_paper as ct
from test_crypto_trend_paper import PAPER, FakeApi, daily, epoch


def rising(n=400, step=0.5, start=100.0):
    return [start + step * i for i in range(n)]


class Api(FakeApi):
    """FakeApi where positions carry entry/current price for the stop test."""
    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id, limit_price=None):
        self.submitted.append((side, symbol, qty, client_order_id))
        p = self.pos.pop(symbol.replace('/', ''))
        self.orders[client_order_id] = {'id': client_order_id, 'status': 'filled', 'filled_qty': p['qty'],
                                        'filled_avg_price': str(float(p['market_value']) / float(p['qty']))}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.api = Api()
        # BTC below its 200d trend (fall) but a fresh 20d breakout above the 50d average: experiment buys.
        down = [200.0 - 0.3 * i for i in range(300)]
        base = down[-1]
        up = [base + 0.2 * i for i in range(1, 101)]
        self.bars = daily({'BTC/USD': down + up, 'ETH/USD': [100.0] * 400}, last_day='2026-12-13')
        ce._owned_cache.update(mtime=None, owned=frozenset())
        ct._owned_cache.update(mtime=None, owned=frozenset())
        (self.root / 'control.json').write_text(json.dumps({'armed': True, 'paused': False, 'kill': False}))
        self.env = mock.patch.dict(os.environ, {'CRYPTO_EXPERIMENT_ENABLED': '1'})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def fetch(self, kind, symbols, start):
        return self.bars

    def tick(self, at):
        return ce.tick(self.root, epoch(at), paper=True, trading_base=PAPER, api=self.api,
                       fetch=self.fetch, sleep=lambda s: None)


class SignalTests(unittest.TestCase):
    def test_signals(self):
        self.assertEqual(ce.signals(rising(60)), (True, False))
        self.assertEqual(ce.signals([100.0] * 60), (False, True))  # flat: not above its 50d average
        self.assertEqual(ce.signals([1.0] * 10), (False, False))
        falling = [100.0 - i for i in range(60)]
        self.assertEqual(ce.signals(falling), (False, True))


class Tests(Base):
    def test_flat_signal_requires_close_above_sma50(self):
        self.assertFalse(ce.signals([100.0] * 60)[0])

    def test_guards(self):
        self.assertEqual(ce.tick(self.root, paper=False, trading_base=PAPER, api=self.api)['state'], 'PAPER_REQUIRED')
        self.assertEqual(ce.tick(self.root, paper=True, trading_base='https://api.alpaca.markets',
                                 api=self.api)['state'], 'PAPER_REQUIRED')
        self.assertEqual(self.api.submitted, [])

    def test_buys_two_percent_in_falling_market_and_counts_in_limits(self):
        r = self.tick('2026-12-14 00:15')
        self.assertEqual(r['state'], 'DECIDED')
        self.assertEqual(r['entries'], ['BTC/USD'])
        side, symbol, notional, cid = self.api.submitted[0]
        self.assertEqual((side, symbol, cid), ('buy', 'BTC/USD', 'tbp-cexp-btcusd-20261213-b'))
        self.assertAlmostEqual(notional, 2000.0)  # 2 % of 100000
        self.assertEqual(ce.owned_symbols(self.root), frozenset({'BTCUSD'}))
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))  # old engine skips it
        self.assertEqual(self.tick('2026-12-14 05:00')['state'], 'MONITORED')  # once per day

    def test_total_crypto_room_limits_entry(self):
        self.api.pos['ETHUSD'] = {'qty': '1', 'market_value': '19995'}  # others already hold 19.995 %
        r = self.tick('2026-12-14 00:15')
        self.assertEqual(r['entries'], [])
        self.assertEqual(r['blocked'], ['BTC/USD'])  # 5 USD room < minimum order

    def test_partial_room(self):
        self.api.pos['ETHUSD'] = {'qty': '1', 'market_value': '18500'}
        self.tick('2026-12-14 00:15')
        self.assertAlmostEqual(self.api.submitted[0][2], 1500.0)

    def test_coin_held_by_others_is_never_bought(self):
        self.api.pos['BTCUSD'] = {'qty': '1', 'market_value': '5000'}
        r = self.tick('2026-12-14 00:15')
        self.assertEqual(self.api.submitted, [])
        self.assertIn('BTC/USD', r['blocked'])

    def test_flag_off_blocks_new_buys(self):
        with mock.patch.dict(os.environ, {'CRYPTO_EXPERIMENT_ENABLED': '0'}):
            r = self.tick('2026-12-14 00:15')
        self.assertEqual(self.api.submitted, [])
        self.assertFalse(r['enabled'])
        self.assertIn('BTC/USD', r['blocked'])

    def test_position_stop_ten_percent(self):
        self.tick('2026-12-14 00:15')
        self.api.pos['BTCUSD'] = {'qty': '10', 'market_value': '890', 'avg_entry_price': '100',
                                  'current_price': '89'}
        self.tick('2026-12-14 05:00')
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        self.assertTrue(self.api.submitted[-1][3].endswith('-sp'))

    def test_no_stop_above_ten_percent(self):
        self.tick('2026-12-14 00:15')
        self.api.pos['BTCUSD'] = {'qty': '10', 'market_value': '920', 'avg_entry_price': '100',
                                  'current_price': '92'}
        n = len(self.api.submitted)
        self.tick('2026-12-14 05:00')
        self.assertEqual(len(self.api.submitted), n)

    def test_kill_switch_closes_sleeve_and_stops_for_good(self):
        self.tick('2026-12-14 00:15')
        # position now worth 2000 - 2100 loss impossible; set market value so pnl < -2 % of equity
        st = ce.read_state(self.root)
        st['net_cash_out'] = 4500.0
        ce.write_state(self.root, st)
        self.api.pos['BTCUSD'] = {'qty': '10', 'market_value': '2000', 'avg_entry_price': '100', 'current_price': '99'}
        self.tick('2026-12-14 06:00')
        self.assertTrue(ce.read_state(self.root)['killed'])
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        self.assertEqual(self.tick('2026-12-15 01:00')['state'], 'KILLED')

    def test_close_below_ten_day_low_exits(self):
        self.tick('2026-12-14 00:15')
        down = list(self.bars['BTC/USD'])
        last = down[-1]['c']
        for i in range(12):
            down.append({'t': '2026-12-%02dT00:00:00Z' % (14 + i), 'c': last - 5 * (i + 1)})
        self.bars['BTC/USD'] = [b for b in down if b['t'][:10] <= '2026-12-14']
        self.bars['BTC/USD'][-1] = {'t': '2026-12-14T00:00:00Z', 'c': 1.0}
        self.api.pos['BTCUSD'] = {'qty': '10', 'market_value': '1000', 'avg_entry_price': '100', 'current_price': '100'}
        r = self.tick('2026-12-15 00:15')
        self.assertEqual(r['exits'], ['BTC/USD'])

    def test_trend_engine_leaves_room_for_experiment(self):
        st = {'schema': ce.SCHEMA, 'owned': ['BTC/USD'], 'held_value': 5000.0}
        ce.write_state(self.root, st)
        self.assertEqual(ce.held_value(self.root), 5000.0)
        self.assertEqual(ct._experiment_value(self.root), 5000.0)


if __name__ == '__main__':
    unittest.main()
