import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import json

import crypto_trend_paper as ct

PAPER = 'https://paper-api.alpaca.markets'


def epoch(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=UTC).timestamp()


def daily(symbol_closes, last_day='2026-12-13', n=30):
    out = {}
    end = datetime.strptime(last_day, '%Y-%m-%d').toordinal()
    for s, closes in symbol_closes.items():
        days = [datetime.fromordinal(end - len(closes) + 1 + i).strftime('%Y-%m-%d') for i in range(len(closes))]
        out[s] = [{'t': d + 'T00:00:00Z', 'c': c} for d, c in zip(days, closes)]
    return out


class FakeApi:
    def __init__(self, equity=100000.0):
        self.equity = equity
        self.pos = {}
        self.open_symbols = set()
        self.orders = {}
        self.submitted = []
        self.fill_price = 100.0
        self.quotes = True
        self.fill_limits = True
        self.cancelled = []

    def account(self):
        return {'equity': str(self.equity)}

    def positions(self):
        return [dict(symbol=s, **p) for s, p in self.pos.items()]

    def get_orders(self, limit=30, status='all', nested=True):
        return [{'symbol': s} for s in self.open_symbols]

    def get_order_by_client_order_id(self, cid):
        return self.orders.get(cid)

    def crypto_quotes_latest(self, symbols):
        return {s: {'bp': self.fill_price * 0.999, 'ap': self.fill_price * 1.001} for s in symbols} if self.quotes else {}

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        for o in self.orders.values():
            if o.get('id') == order_id:
                o['status'] = 'canceled'

    def _fill_buy(self, symbol, notional, cid, price):
        qty = notional / price
        self.orders[cid] = {'id': cid, 'status': 'filled', 'filled_qty': str(qty), 'filled_avg_price': str(price)}
        key = symbol.replace('/', '')
        old = self.pos.get(key)
        mv = notional + (float(old['market_value']) if old else 0.0)
        q = qty + (float(old['qty']) if old else 0.0)
        self.pos[key] = {'qty': str(q), 'market_value': str(mv)}

    def submit_notional_order(self, symbol, side, notional, *, tif, order_type, client_order_id):
        self.submitted.append(('buy', symbol, notional, client_order_id))
        self._fill_buy(symbol, notional, client_order_id, self.fill_price)

    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id, limit_price=None):
        if order_type == 'limit' and side == 'buy':
            notional = float(qty) * float(limit_price)
            self.submitted.append(('buy', symbol, notional, client_order_id))
            if self.fill_limits:
                self._fill_buy(symbol, notional, client_order_id, float(limit_price))
            else:
                self.orders[client_order_id] = {'id': client_order_id, 'status': 'new',
                                                'filled_qty': '0', 'filled_avg_price': None}
            return
        self.submitted.append(('sell', symbol, qty, client_order_id))
        if order_type == 'limit' and not self.fill_limits:
            self.orders[client_order_id] = {'id': client_order_id, 'status': 'new', 'filled_qty': '0'}
            return
        p = self.pos.pop(symbol.replace('/', ''))
        self.orders[client_order_id] = {'id': client_order_id, 'status': 'filled', 'filled_qty': p['qty'],
                                        'filled_avg_price': str(float(p['market_value']) / float(p['qty']))}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.api = FakeApi()
        self.bars = daily({'BTC/USD': [100.0] * 399 + [101.0], 'ETH/USD': [100.0] * 400})
        ct._owned_cache.update(mtime=None, owned=frozenset())
        self.control(armed=True, paused=False, kill=False)

    def control(self, **kw):
        (self.root / 'control.json').write_text(json.dumps(kw), encoding='utf-8')

    def tearDown(self):
        self.dir.cleanup()

    def fetch(self, kind, symbols, start):
        assert kind == 'crypto'
        return self.bars

    def tick(self, at, **kw):
        return ct.tick(self.root, epoch(at), paper=True, trading_base=PAPER, api=self.api,
                       fetch=self.fetch, sleep=lambda s: None, **kw)


class GuardTests(Base):
    def test_live_or_non_paper_is_refused(self):
        self.assertEqual(ct.tick(self.root, paper=False, trading_base=PAPER, api=self.api)['state'],
                         'PAPER_REQUIRED')
        self.assertEqual(ct.tick(self.root, paper=True, trading_base='https://api.alpaca.markets',
                                 api=self.api)['state'], 'PAPER_REQUIRED')
        self.assertEqual(self.api.submitted, [])

    def test_not_due_before_bar_completes(self):
        self.assertEqual(self.tick('2026-12-14 00:05')['state'], 'MONITORED')
        self.assertEqual(self.api.submitted, [])


class DecisionTests(Base):
    def test_breakout_buys_within_limits_once_per_day(self):
        result = self.tick('2026-12-14 00:15')
        self.assertEqual(result['state'], 'DECIDED')
        self.assertEqual(result['target_held'], ['BTC/USD'])
        self.assertEqual(len(self.api.submitted), 1)
        side, symbol, notional, cid = self.api.submitted[0]
        self.assertEqual((side, symbol), ('buy', 'BTC/USD'))
        self.assertAlmostEqual(notional, 7000.0, places=4)  # 7 % per coin cap
        self.assertEqual(cid, 'tbp-ctrend-btcusd-20261213-b')
        self.assertEqual(ct.read_state(self.root)['orders'][cid]['kind'], 'limit')
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))
        self.assertEqual(self.tick('2026-12-14 05:00')['state'], 'MONITORED')
        self.assertEqual(len(self.api.submitted), 1)

    def test_total_limit_is_twenty_percent(self):
        coins = {s: [100.0] * 399 + [101.0] for s in ct.SYMBOLS}
        self.bars = daily(coins)
        self.tick('2026-12-14 00:15')
        total = sum(n for side, _, n, _ in self.api.submitted if side == 'buy')
        self.assertLessEqual(total, 20000.0 + 1e-6)
        self.assertTrue(all(n <= 7000.0 + 1e-6 for _, _, n, _ in self.api.submitted))

    def test_coin_held_by_old_engine_is_not_claimed(self):
        self.api.pos['BTCUSD'] = {'qty': '1', 'market_value': '100'}
        result = self.tick('2026-12-14 00:15')
        self.assertEqual(result['blocked'], ['BTC/USD'])
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(ct.owned_symbols(self.root), frozenset())

    def test_coin_with_open_order_elsewhere_is_not_claimed(self):
        self.api.open_symbols = {'BTC/USD'}
        self.assertEqual(self.tick('2026-12-14 00:15')['blocked'], ['BTC/USD'])
        self.assertEqual(self.api.submitted, [])

    def test_exit_on_ten_day_low_sells_full_quantity_and_releases(self):
        self.tick('2026-12-14 00:15')
        self.bars = daily({'BTC/USD': [100.0] * 399 + [101.0, 90.0], 'ETH/USD': [100.0] * 401},
                          last_day='2026-12-14')
        result = self.tick('2026-12-15 00:15')
        self.assertEqual(result['exits'], ['BTC/USD'])
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        self.tick('2026-12-15 00:20')
        self.assertEqual(ct.owned_symbols(self.root), frozenset())


class ControlTests(Base):
    def test_paused_or_killed_controls_block_new_buys(self):
        for control in ({'armed': True, 'paused': True}, {'armed': True, 'kill': True}, {'armed': False}):
            self.control(**control)
            result = ct.tick(self.root, epoch('2026-12-14 00:15'), paper=True, trading_base=PAPER,
                             api=self.api, fetch=self.fetch, sleep=lambda s: None)
            self.assertEqual(result['blocked'], ['BTC/USD'])
            self.assertEqual(self.api.submitted, [])
            (self.root / ct.STATE_FILE).unlink()

    def test_limits_come_from_shared_rules(self):
        import trend_risk
        self.assertEqual((ct.TOTAL_PCT, ct.PER_SYMBOL_PCT, ct.KILL_LOSS_PCT),
                         (trend_risk.LIMITS['crypto']['total'], trend_risk.LIMITS['crypto']['per_symbol'],
                          trend_risk.LIMITS['crypto']['kill_loss']))
        self.assertEqual((ct.TOTAL_PCT, ct.PER_SYMBOL_PCT, ct.KILL_LOSS_PCT), (0.20, 0.07, 0.15))


class KillSwitchTests(Base):
    def test_fifteen_percent_loss_closes_and_stops(self):
        self.tick('2026-12-14 00:15')
        budget = ct.read_state(self.root)['budget_usd']
        self.assertAlmostEqual(budget, 20000.0)
        # Position falls by more than 15 % of the 20 000 budget.
        self.api.pos['BTCUSD']['market_value'] = str(7000.0 - 3100.0)
        self.api.fill_limits = True
        result = self.tick('2026-12-14 03:00')
        self.assertEqual(result['state'], 'KILLED')
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        state = ct.read_state(self.root)
        self.assertTrue(state['killed'])
        # No new entries afterwards, even on a new breakout day.
        self.bars = daily({'BTC/USD': [100.0] * 400 + [130.0]}, last_day='2026-12-14')
        count = len(self.api.submitted)
        self.assertEqual(self.tick('2026-12-15 00:15')['state'], 'KILLED')
        self.assertEqual(len(self.api.submitted), count)

    def test_small_loss_keeps_running(self):
        self.tick('2026-12-14 00:15')
        self.api.pos['BTCUSD']['market_value'] = str(7000.0 - 2000.0)
        self.assertEqual(self.tick('2026-12-14 03:00')['state'], 'MONITORED')


class LimitOrderTests(Base):
    def test_unfilled_limit_is_cancelled_then_market_fallback(self):
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        cid = 'tbp-ctrend-btcusd-20261213-b'
        self.assertEqual(self.api.orders[cid]['status'], 'new')
        self.assertEqual(self.tick('2026-12-14 00:45')['state'], 'MONITORED')
        self.assertEqual(self.api.cancelled, [])
        self.tick('2026-12-14 01:20')  # older than the wait: cancel
        self.assertEqual(self.api.cancelled, [cid])
        self.tick('2026-12-14 01:25')  # cancel is final: market fallback for the rest
        self.assertEqual(self.api.submitted[-1][3], cid + 'm')
        self.assertAlmostEqual(self.api.submitted[-1][2], 7000.0, places=4)
        self.assertIn('BTCUSD', self.api.pos)

    def test_without_quote_goes_to_market(self):
        self.api.quotes = False
        self.tick('2026-12-14 00:15')
        cid = 'tbp-ctrend-btcusd-20261213-b'
        self.assertEqual(ct.read_state(self.root)['orders'][cid]['kind'], 'market')


class FallbackControlTests(Base):
    def _pending_fallback(self):
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        self.tick('2026-12-14 01:20')  # cancel the resting limit
        return 'tbp-ctrend-btcusd-20261213-b'

    def test_market_fallback_buy_blocked_by_every_control_state(self):
        for name, ctl in (('paused', dict(armed=True, paused=True, kill=False)),
                          ('disabled', dict(armed=False, paused=False, kill=False)),
                          ('global_kill', dict(armed=True, paused=False, kill=True))):
            with self.subTest(name):
                self.setUp()
                cid = self._pending_fallback()
                self.control(**ctl)
                self.tick('2026-12-14 01:25')
                self.assertNotIn(cid + 'm', [x[3] for x in self.api.submitted])
                self.tearDown()

    def test_market_fallback_buy_still_sent_when_armed(self):
        cid = self._pending_fallback()
        self.tick('2026-12-14 01:25')
        self.assertIn(cid + 'm', [x[3] for x in self.api.submitted])

    def test_market_fallback_sell_not_blocked_by_pause(self):
        self.tick('2026-12-14 00:15')
        state = ct.read_state(self.root)
        state['orders']['tbp-ctrend-btcusd-20261213-s'] = {
            'symbol': 'BTC/USD', 'side': 'sell', 'day': '2026-12-13', 'accounted': False,
            'kind': 'limit', 'fallback_due': True}
        ct.write_state(self.root, state)
        self.control(armed=True, paused=True, kill=True)
        self.tick('2026-12-14 01:25')
        self.assertIn('tbp-ctrend-btcusd-20261213-sm', [x[3] for x in self.api.submitted])


class LateOrderRiskTests(Base):
    """Loss limit and size caps must hold for fallback buys and unsettled orders."""

    def _open_pending(self, market_value, net_cash_out=7000.0):
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        self.cid = 'tbp-ctrend-btcusd-20261213-b'
        self.api.pos['BTCUSD'] = {'qty': '40', 'market_value': str(market_value)}
        state = ct.read_state(self.root)
        state['net_cash_out'] = net_cash_out
        ct.write_state(self.root, state)

    def _sells(self):
        return [x for x in self.api.submitted if x[0] == 'sell']

    def test_loss_limit_cancels_pending_buy_and_sells_exactly_once(self):
        self._open_pending(3800.0)  # 7000 paid, worth 3800: loss 3200 > 15 % of 20000
        self.tick('2026-12-14 00:45')
        self.assertEqual(self.api.cancelled, [self.cid])
        self.assertTrue(ct.read_state(self.root).get('kill_requested'))
        self.assertEqual(self._sells(), [])  # no sale while the order is unsettled
        self.assertEqual(self.tick('2026-12-14 00:50')['state'], 'KILLED')
        self.assertEqual(len(self._sells()), 1)
        self.assertNotIn(self.cid + 'm', [x[3] for x in self.api.submitted])
        for at in ('2026-12-14 00:55', '2026-12-14 01:30'):
            self.tick(at)
        self.assertEqual(len(self._sells()), 1)  # no double sale, no short
        self.assertNotIn('BTCUSD', self.api.pos)

    def test_loss_limit_with_pending_sell_sends_no_second_sell(self):
        self._open_pending(3800.0)
        state = ct.read_state(self.root)
        state['orders']['tbp-ctrend-btcusd-20261213-s'] = {
            'symbol': 'BTC/USD', 'side': 'sell', 'day': '2026-12-13', 'accounted': False, 'kind': 'limit'}
        ct.write_state(self.root, state)
        self.api.orders['tbp-ctrend-btcusd-20261213-s'] = {'id': 's1', 'status': 'new', 'filled_qty': '0'}
        self.tick('2026-12-14 00:45')
        self.assertEqual(self._sells(), [])

    def test_small_loss_does_not_request_kill(self):
        self._open_pending(6000.0)
        self.tick('2026-12-14 00:45')
        self.assertEqual(self.api.cancelled, [])
        self.assertFalse(ct.read_state(self.root).get('kill_requested'))

    def test_fallback_buy_blocked_when_coin_cap_already_reached(self):
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        self.api.pos['BTCUSD'] = {'qty': '70', 'market_value': '7000'}  # already at the 7 % cap
        state = ct.read_state(self.root)
        state['net_cash_out'] = 7000.0
        ct.write_state(self.root, state)
        self.tick('2026-12-14 01:20')
        self.tick('2026-12-14 01:25')
        self.assertNotIn(self.cid_m(), [x[3] for x in self.api.submitted])

    def test_two_fallback_buys_share_one_risk_budget(self):
        self.tick('2026-12-14 00:15')  # decide once (BTC); then build the situation by hand
        state = ct.read_state(self.root)
        state['orders'] = {}
        state['owned'] = ['BTC/USD', 'ETH/USD', 'SOL/USD']
        for sym in ('BTC/USD', 'ETH/USD'):
            cid = 'tbp-ctrend-' + sym.replace('/', '').lower() + '-20261213-b'
            state['orders'][cid] = {'symbol': sym, 'side': 'buy', 'day': '2026-12-13', 'accounted': False,
                                    'kind': 'limit', 'notional': 7000.0, 'submitted_at': epoch('2026-12-14 00:15')}
            self.api.orders[cid] = {'id': cid, 'status': 'canceled', 'filled_qty': '0', 'filled_avg_price': None}
        ct.write_state(self.root, state)
        self.api.pos = {'SOLUSD': {'qty': '1', 'market_value': '13000'}}  # room left: 20 000 - 13 000
        self.api.submitted.clear()
        self.tick('2026-12-14 01:25')
        market = [x for x in self.api.submitted if x[3].endswith('bm')]
        self.assertEqual(len(market), 1)
        self.assertLessEqual(sum(x[2] for x in market), 7000.0 + 1e-6)

    def cid_m(self):
        return 'tbp-ctrend-btcusd-20261213-bm'

    def test_fallback_buy_blocked_when_account_value_unknown(self):
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        self.tick('2026-12-14 01:20')
        def broken():
            raise RuntimeError('down')
        self.api.account = broken
        self.tick('2026-12-14 01:25')
        self.assertNotIn(self.cid_m(), [x[3] for x in self.api.submitted])


class BlockedLoggingTests(Base):
    def test_refused_entry_is_logged_with_reason_and_price(self):
        self.control(armed=True, paused=True, kill=False)
        self.tick('2026-12-14 00:15')
        event = ct.read_state(self.root)['history'][-1]
        self.assertEqual(event['blocked_detail'], [{'symbol': 'BTC/USD', 'why': 'KONTROLL_AV', 'close': 101.0}])

    def test_logging_never_changes_orders(self):
        self.tick('2026-12-14 00:15')
        with_log = list(self.api.submitted)
        self.setUp()
        import trend_risk
        orig = trend_risk.blocked_detail
        trend_risk.blocked_detail = lambda *a, **k: []
        try:
            self.tick('2026-12-14 00:15')
        finally:
            trend_risk.blocked_detail = orig
        self.assertEqual(with_log, self.api.submitted)
        self.assertTrue(with_log)

    def test_broken_closes_do_not_break_the_log(self):
        import trend_risk
        self.assertEqual(trend_risk.blocked_detail(['X'], {}, {'X': object()}), [])


class OwnedReadTests(Base):
    def test_unreadable_file_keeps_last_known_set(self):
        self.tick('2026-12-14 00:15')
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))
        (self.root / ct.STATE_FILE).write_text('{broken')
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))


if __name__ == '__main__':
    unittest.main()
