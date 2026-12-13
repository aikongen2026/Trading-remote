import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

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

    def account(self):
        return {'equity': str(self.equity)}

    def positions(self):
        return [dict(symbol=s, **p) for s, p in self.pos.items()]

    def get_orders(self, limit=30, status='all', nested=True):
        return [{'symbol': s} for s in self.open_symbols]

    def get_order_by_client_order_id(self, cid):
        return self.orders.get(cid)

    def submit_notional_order(self, symbol, side, notional, *, tif, order_type, client_order_id):
        self.submitted.append(('buy', symbol, notional, client_order_id))
        qty = notional / self.fill_price
        self.orders[client_order_id] = {'status': 'filled', 'filled_qty': str(qty),
                                        'filled_avg_price': str(self.fill_price)}
        self.pos[symbol.replace('/', '')] = {'qty': str(qty), 'market_value': str(notional)}

    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id):
        self.submitted.append(('sell', symbol, qty, client_order_id))
        p = self.pos.pop(symbol.replace('/', ''))
        self.orders[client_order_id] = {'status': 'filled', 'filled_qty': p['qty'],
                                        'filled_avg_price': str(float(p['market_value']) / float(p['qty']))}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.api = FakeApi()
        self.bars = daily({'BTC/USD': [100.0] * 25 + [101.0], 'ETH/USD': [100.0] * 26})
        ct._owned_cache.update(mtime=None, owned=frozenset())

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
        self.assertAlmostEqual(notional, 7000.0)  # 7 % per coin cap
        self.assertTrue(cid.startswith('tbp-ctrend-btcusd-20261213-b'))
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))
        self.assertEqual(self.tick('2026-12-14 05:00')['state'], 'MONITORED')
        self.assertEqual(len(self.api.submitted), 1)

    def test_total_limit_is_twenty_percent(self):
        coins = {s: [100.0] * 25 + [101.0] for s in ct.SYMBOLS}
        self.bars = daily(coins)
        self.tick('2026-12-14 00:15')
        total = sum(n for side, _, n, _ in self.api.submitted if side == 'buy')
        self.assertLessEqual(total, 20000.0 + 1e-6)
        self.assertTrue(all(n <= 7000.0 for _, _, n, _ in self.api.submitted))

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
        self.bars = daily({'BTC/USD': [100.0] * 25 + [101.0, 90.0], 'ETH/USD': [100.0] * 27},
                          last_day='2026-12-14')
        result = self.tick('2026-12-15 00:15')
        self.assertEqual(result['exits'], ['BTC/USD'])
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        self.tick('2026-12-15 00:20')
        self.assertEqual(ct.owned_symbols(self.root), frozenset())


class KillSwitchTests(Base):
    def test_fifteen_percent_loss_closes_and_stops(self):
        self.tick('2026-12-14 00:15')
        budget = ct.read_state(self.root)['budget_usd']
        self.assertAlmostEqual(budget, 20000.0)
        # Position falls by more than 15 % of the 20 000 budget.
        self.api.pos['BTCUSD']['market_value'] = str(7000.0 - 3100.0)
        result = self.tick('2026-12-14 03:00')
        self.assertEqual(result['state'], 'KILLED')
        self.assertEqual(self.api.submitted[-1][0], 'sell')
        state = ct.read_state(self.root)
        self.assertTrue(state['killed'])
        # No new entries afterwards, even on a new breakout day.
        self.bars = daily({'BTC/USD': [100.0] * 26 + [130.0]}, last_day='2026-12-14')
        count = len(self.api.submitted)
        self.assertEqual(self.tick('2026-12-15 00:15')['state'], 'KILLED')
        self.assertEqual(len(self.api.submitted), count)

    def test_small_loss_keeps_running(self):
        self.tick('2026-12-14 00:15')
        self.api.pos['BTCUSD']['market_value'] = str(7000.0 - 2000.0)
        self.assertEqual(self.tick('2026-12-14 03:00')['state'], 'MONITORED')


class OwnedReadTests(Base):
    def test_unreadable_file_keeps_last_known_set(self):
        self.tick('2026-12-14 00:15')
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))
        (self.root / ct.STATE_FILE).write_text('{broken')
        self.assertEqual(ct.owned_symbols(self.root), frozenset({'BTCUSD'}))


if __name__ == '__main__':
    unittest.main()
