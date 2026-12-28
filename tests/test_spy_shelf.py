"""S&P 500 shelf (owner decision 28 Dec 2026): PAPER only, own cap, own stop, guards respected."""
import json
import tempfile
import unittest
from pathlib import Path

import drawdown_guard
import spy_shelf as sh
import stock_trend_paper as stp
from tests.test_stock_trend_paper import FakeApi, PAPER, daily, down, epoch, up

AT = '2026-12-29 15:30'


class Api(FakeApi):
    def account(self):
        return {'equity': str(self.equity), 'cash': str(self.cash)}

    cash = 100000.0

    def clock(self):
        return {'is_open': self.is_open, 'next_close': '2026-12-30T21:00:00Z'}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)
        self.api = Api()
        self.control(armed=True, paused=False, kill=False)
        self.bars = daily({'SPY': up()}, last_day='2026-12-28')
        sh._owned_cache.update(mtime=None, owned=frozenset())
        stp._owned_cache.update(mtime=None, owned=frozenset())
        drawdown_guard.observe(self.root, 100000, lambda s: 0.0, now=epoch(AT) - 60)

    def control(self, **kw):
        (self.root / 'control.json').write_text(json.dumps(kw), encoding='utf-8')

    def fetch(self, kind, symbols, start):
        assert kind == 'stocks' and list(symbols) == ['SPY']  # only SPY is read
        return self.bars

    def tick(self, at=AT, **kw):
        return sh.tick(self.root, epoch(at), paper=True, trading_base=PAPER, api=self.api, fetch=self.fetch, **kw)

    def state(self):
        return sh.read_state(self.root)


class SizingTests(unittest.TestCase):
    def test_twenty_percent_of_idle_cash(self):
        pos = {'AAPL': {'market_value': '20000'}}
        self.assertAlmostEqual(sh.target_notional(100000, pos), 16000.0)

    def test_never_above_twenty_percent_of_account(self):
        self.assertAlmostEqual(sh.target_notional(100000, {}), 20000.0)

    def test_own_spy_does_not_count_as_other_position(self):
        pos = {'SPY': {'market_value': '16000'}, 'AAPL': {'market_value': '20000'}}
        self.assertAlmostEqual(sh.target_notional(100000, pos), 16000.0)


class ShelfTests(Base):
    def test_buys_when_above_200d_and_claims_spy(self):
        self.api.pos['AAPL'] = {'qty': '1', 'market_value': '20000'}
        out = self.tick()
        self.assertEqual(out['state'], 'CHECKED')
        self.assertEqual(out['action'], 'BUY')
        (side, sym, notional, cid), = self.api.submitted
        self.assertEqual((side, sym, notional), ('buy', 'SPY', 16000.0))
        self.assertTrue(cid.startswith('tbp-spyshelf-spy-'))
        self.assertIn('SPY', sh.owned_symbols(self.root))
        self.assertIn('SPY', stp.owned_symbols(self.root))  # old engine skips it
        self.assertEqual(self.state()['budget_usd'], 16000.0)

    def test_only_one_check_per_day_and_no_double_buy(self):
        self.tick()
        self.tick('2026-12-29 16:30')
        self.assertEqual(len(self.api.submitted), 1)

    def test_no_buy_below_200d(self):
        self.bars = daily({'SPY': down()}, last_day='2026-12-28')
        out = self.tick()
        self.assertEqual(out['action'], 'NONE')
        self.assertEqual(self.api.submitted, [])

    def test_sells_when_signal_turns_off_and_books_round_trip(self):
        self.tick()
        self.api.orders  # buy filled at 100, qty 160
        self.bars = daily({'SPY': down()}, last_day='2026-12-29')
        self.api.pos['SPY']['market_value'] = '15000'
        self.tick('2026-12-30 15:30')
        self.assertEqual(self.api.submitted[-1][:2], ('sell', 'SPY'))
        self.tick('2026-12-31 15:30')
        st = self.state()
        self.assertEqual(st['owned'], [])
        self.assertEqual(st['net_cash_out'], 0.0)  # next round trip starts clean
        self.assertNotEqual(st['realized_usd'], 0.0)

    def test_blocked_by_controls(self):
        for kw in ({'armed': False, 'paused': False, 'kill': False}, {'armed': True, 'paused': True, 'kill': False},
                   {'armed': True, 'paused': False, 'kill': True}):
            self.control(**kw)
            self.api.submitted.clear()
            self.assertEqual(self.tick()['blocked'], 'KONTROLL_AV')
            self.assertEqual(self.api.submitted, [])
            (self.root / 'spy_shelf.json').unlink()

    def test_flag_off_blocks_new_buys(self):
        self.control(armed=True, paused=False, kill=False, spy_shelf_enabled=False)
        self.assertEqual(self.tick()['blocked'], 'AV_BRYTER')
        self.assertEqual(self.api.submitted, [])

    def test_five_percent_stop_blocks_buys_but_not_sells(self):
        drawdown_guard.observe(self.root, 94000, lambda s: 0.0, now=epoch(AT) - 30)
        out = self.tick()
        self.assertEqual(out['blocked'], 'FEMPROSENTSTOPP_HALTED')
        self.assertEqual(self.api.submitted, [])
        # sell still works while halted
        self.api.pos['SPY'] = {'qty': '10', 'market_value': '1000'}
        sh.write_state(self.root, {'schema': sh.SCHEMA, 'owned': ['SPY'], 'orders': {}, 'net_cash_out': 1000.0,
                                   'killed': False, 'history': [], 'budget_usd': 16000.0})
        self.bars = daily({'SPY': down()}, last_day='2026-12-28')
        self.tick('2026-12-30 15:30')
        self.assertEqual(self.api.submitted[-1][:2], ('sell', 'SPY'))

    def test_unknown_drawdown_state_blocks_buys(self):
        (self.root / 'drawdown_guard.json').unlink()
        self.assertEqual(self.tick()['blocked'], 'FEMPROSENTSTOPP_NO_DATA')

    def test_does_not_claim_existing_spy_or_open_order(self):
        self.api.pos['SPY'] = {'qty': '1', 'market_value': '700'}
        self.tick()
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(self.state().get('owned'), [])
        del self.api.pos['SPY']
        self.api.open_symbols = {'SPY'}
        (self.root / 'spy_shelf.json').unlink()
        self.assertEqual(self.tick()['blocked'], 'ALLEREDE_EID_ELLER_ORDRE')

    def test_does_not_claim_when_stock_engine_owns_spy(self):
        stp.write_state(self.root, {'schema': stp.SCHEMA, 'owned': ['SPY'], 'orders': {}, 'history': []})
        self.assertEqual(self.tick()['blocked'], 'ALLEREDE_EID_ELLER_ORDRE')
        self.assertEqual(self.api.submitted, [])

    def test_kill_stop_sells_and_stays_off(self):
        sh.write_state(self.root, {'schema': sh.SCHEMA, 'owned': ['SPY'], 'orders': {}, 'net_cash_out': 16000.0,
                                   'killed': False, 'history': [], 'budget_usd': 16000.0})
        self.api.pos['SPY'] = {'qty': '100', 'market_value': '13000'}  # -3000 = -18.75 % of cost
        out = self.tick()
        self.assertEqual(out['state'], 'KILLED')
        self.assertEqual(self.api.submitted[-1][:2], ('sell', 'SPY'))
        self.api.submitted.clear()
        self.tick('2026-12-30 15:30')
        self.assertEqual(self.api.submitted, [])
        self.assertTrue(self.state()['killed'])

    def test_closed_market_or_short_history_makes_no_order(self):
        self.api.is_open = False
        self.assertEqual(self.tick()['state'], 'MONITORED')
        self.api.is_open = True
        self.bars = daily({'SPY': up(150)}, last_day='2026-12-28')
        self.assertEqual(self.tick()['state'], 'DATA_UNAVAILABLE')
        self.assertEqual(self.api.submitted, [])

    def test_requires_paper(self):
        out = sh.tick(self.root, epoch(AT), paper=True, trading_base='https://api.alpaca.markets', api=self.api,
                      fetch=self.fetch)
        self.assertEqual(out['state'], 'PAPER_REQUIRED')

    def test_lost_state_is_recovered_from_own_order_ids(self):
        self.api.pos['SPY'] = {'qty': '160', 'market_value': '16000'}
        self.api.get_orders = lambda limit=30, status='all', nested=True: [
            {'client_order_id': 'tbp-spyshelf-spy-20261229-b', 'symbol': 'SPY', 'side': 'buy', 'status': 'filled',
             'filled_qty': '160', 'filled_avg_price': '100'}]
        self.tick()
        st = self.state()
        self.assertEqual(st['owned'], ['SPY'])
        self.assertEqual(st['net_cash_out'], 16000.0)
        self.assertEqual(self.api.submitted, [])  # recovery never orders


if __name__ == '__main__':
    unittest.main()
