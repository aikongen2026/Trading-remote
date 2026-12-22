"""Adoption of the manual AEP holding by the stock trend engine (PAPER only)."""
import json
import unittest

import stock_trend_paper as stp
from tests.test_stock_trend_paper import Base, FakeApi, daily, down, epoch, up

STOP = 'tbp-aep-72e5240fec3c5172ac1883b4'


class AdoptApi(FakeApi):
    def __init__(self):
        super().__init__()
        self.stops = {}
        self.cancelled = []
        self.cancel_final = True
        self.sold_with_stop = False

    def get_orders(self, limit=30, status='all', nested=True):
        rows = [{'symbol': s} for s in self.open_symbols]
        return rows + [dict(o) for o in self.stops.values()]

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        if self.cancel_final:
            self.stops.pop(order_id, None)

    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id, limit_price=None):
        if any(o['symbol'] == symbol for o in self.stops.values()):
            self.sold_with_stop = True  # the broker would refuse this, or the stop could sell twice
        super().submit_order(symbol, side, qty, tif=tif, order_type=order_type, client_order_id=client_order_id)

    def hold_aep(self):
        self.pos['AEP'] = {'qty': '2', 'market_value': '249.4', 'cost_basis': '262.86'}
        self.stops['sid1'] = {'id': 'sid1', 'symbol': 'AEP', 'side': 'sell', 'type': 'stop',
                              'client_order_id': STOP, 'status': 'new'}


class AdoptTests(Base):
    def setUp(self):
        super().setUp()
        self.api = AdoptApi()
        self.api.hold_aep()
        self.bars = daily({'SPY': up(), 'AAPL': up(), 'AEP': down(), 'GLD': up()})

    def state(self):
        return stp.read_state(self.root)

    def test_adopts_once_with_cost_basis_and_keeps_the_stop(self):
        self.api.is_open = False  # monitor only: adoption does not need a session
        self.tick()
        st = self.state()
        self.assertIn('AEP', st['owned'])
        self.assertEqual(st['net_cash_out'], 262.86)  # pnl = 249.4 - 262.86, not +249.4
        self.assertEqual(self.api.cancelled, [])       # protected until the engine sells
        self.assertIn('AEP', stp.owned_symbols(self.root))
        self.tick('2026-12-14 15:45')
        self.assertEqual(self.state()['net_cash_out'], 262.86)  # not adopted twice
        self.assertEqual(sum(1 for h in self.state()['history'] if h.get('event') == 'ADOPTED'), 1)

    def test_only_named_symbols_are_adopted(self):
        self.api.pos['XYZ'] = {'qty': '5', 'market_value': '500', 'cost_basis': '490'}
        self.api.is_open = False
        self.tick()
        self.assertNotIn('XYZ', self.state()['owned'])

    def test_foreign_open_order_blocks_adoption(self):
        self.api.stops['other'] = {'id': 'other', 'symbol': 'AEP', 'side': 'sell', 'type': 'limit',
                                   'client_order_id': 'manual-1', 'status': 'new'}
        self.api.is_open = False
        self.tick()
        self.assertNotIn('AEP', self.state().get('owned', []))

    def test_does_not_adopt_again_after_it_was_sold(self):
        self.tick()  # AEP downtrend: sold at the weekly decision
        self.tick('2026-12-14 15:45')  # fill accounted, name released
        self.assertNotIn('AEP', self.state()['owned'])
        self.api.pos['AEP'] = {'qty': '1', 'market_value': '120', 'cost_basis': '125'}
        self.api.next_close = '2026-12-15T21:00:00Z'
        self.tick('2026-12-15 15:30')
        self.assertNotIn('AEP', self.state()['owned'])

    def test_weak_aep_is_sold_at_rebalance_after_the_stop_is_cancelled(self):
        result = self.tick()
        self.assertIn('AEP', result['exits'])
        self.assertEqual(self.api.cancelled, ['sid1'])
        self.assertFalse(self.api.sold_with_stop)
        sells = [x for x in self.api.submitted if x[0] == 'sell']
        self.assertEqual([s[1] for s in sells], ['AEP'])
        self.assertEqual(self.api.stops, {})

    def test_strong_aep_is_kept_with_its_stop_and_counts_in_the_ramme(self):
        self.bars = daily({'SPY': up(), 'AAPL': up(), 'AEP': up(), 'GLD': up()})
        result = self.tick()
        self.assertNotIn('AEP', result['exits'])
        self.assertEqual(self.api.cancelled, [])
        self.assertIn('AEP', self.state()['owned'])
        buys = sum(n for side, _, n, _ in self.api.submitted if side == 'buy')
        self.assertLessEqual(buys + 249.4, 20000.0 + 1e-6)  # AEP value inside the 20 % room

    def test_stop_that_will_not_cancel_blocks_the_sale_and_is_retried(self):
        self.api.cancel_final = False
        self.tick()
        self.assertFalse(self.api.sold_with_stop)
        self.assertEqual([x for x in self.api.submitted if x[0] == 'sell'], [])
        self.assertEqual(self.state()['deferred_exits'], {'AEP': 'STOP_NOT_CANCELLED'})
        self.api.stops.pop('sid1')  # the broker finally cancels
        self.tick('2026-12-14 15:45')
        self.assertEqual([x[1] for x in self.api.submitted if x[0] == 'sell'], ['AEP'])
        self.assertEqual(self.state()['deferred_exits'], {})

    def test_stop_that_filled_first_causes_no_second_sale(self):
        self.api.cancel_final = False
        orig = self.api.cancel_order

        def fills(order_id):
            orig(order_id)
            self.api.stops.pop(order_id, None)
            self.api.pos.pop('AEP', None)  # the stop sold the shares meanwhile
        self.api.cancel_order = fills
        self.tick()
        self.assertEqual([x for x in self.api.submitted if x[0] == 'sell'], [])

    def test_restart_midway_does_not_double_adopt_or_double_sell(self):
        self.api.cancel_final = False
        self.tick()  # cancel sent, stop still open: sale deferred, state written
        stp._owned_cache.update(mtime=None, owned=frozenset())  # simulated restart: only the state file survives
        self.api.cancel_final = True
        self.api.stops.pop('sid1')
        self.tick('2026-12-14 15:45')
        self.tick('2026-12-14 16:00')
        sells = [x for x in self.api.submitted if x[0] == 'sell']
        self.assertEqual([s[1] for s in sells], ['AEP'])
        self.assertEqual(sum(1 for h in self.state()['history'] if h.get('event') == 'ADOPTED'), 1)

    def test_kill_switch_cancels_the_stop_before_selling(self):
        self.bars = daily({'SPY': up(), 'AAPL': up(), 'AEP': up(), 'GLD': up()})
        self.tick()
        st = self.state()
        st['killed'] = True
        stp.write_state(self.root, st)
        self.api.next_close = '2026-12-15T21:00:00Z'
        self.tick('2026-12-15 15:30')
        self.assertEqual(self.api.cancelled, ['sid1'])
        self.assertFalse(self.api.sold_with_stop)
        self.assertIn('AEP', [x[1] for x in self.api.submitted if x[0] == 'sell'])

    def test_universe_includes_adopted_name(self):
        self.assertIn('AEP', stp.universe(self.root))


if __name__ == '__main__':
    unittest.main()
