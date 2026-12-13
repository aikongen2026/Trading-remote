import tempfile
import unittest
from pathlib import Path

import paper_position_fix as fix

PAPER = 'https://paper-api.alpaca.markets'
OPEN = fix.NOT_BEFORE + 60


class FakeApi:
    def __init__(self, qty='-1', is_open=True):
        self.qty = qty
        self.is_open = is_open
        self.orders = {}
        self.submitted = []

    def clock(self):
        return {'is_open': self.is_open}

    def positions(self):
        return [{'symbol': 'XLV', 'qty': self.qty}, {'symbol': 'AEP', 'qty': '2'}] if self.qty else []

    def get_order_by_client_order_id(self, cid):
        return self.orders.get(cid)

    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id):
        self.submitted.append((symbol, side, qty, tif, order_type, client_order_id))
        self.orders[client_order_id] = {'status': 'accepted'}


class FixTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def run_tick(self, api, now=OPEN, **kw):
        return fix.tick(self.root, api, paper=kw.get('paper', True), trading_base=kw.get('base', PAPER), now=now)

    def test_buys_one_share_once_when_open(self):
        api = FakeApi()
        self.assertEqual(self.run_tick(api)['state'], 'SUBMITTED')
        self.assertEqual(api.submitted, [('XLV', 'buy', 1, 'day', 'market', fix.CID)])
        self.run_tick(api)
        self.assertEqual(len(api.submitted), 1)
        api.orders[fix.CID]['status'] = 'filled'
        self.assertEqual(self.run_tick(api)['state'], 'DONE')

    def test_waits_before_monday_and_when_closed(self):
        api = FakeApi()
        self.assertEqual(self.run_tick(api, now=fix.NOT_BEFORE - 60)['state'], 'WAITING')
        self.assertEqual(self.run_tick(FakeApi(is_open=False))['state'], 'MARKET_CLOSED')
        self.assertEqual(api.submitted, [])

    def test_skips_if_position_changed_and_refuses_live(self):
        api = FakeApi(qty='-2')
        self.assertEqual(self.run_tick(api)['reason'], 'position_changed')
        self.assertEqual(api.submitted, [])
        self.assertEqual(fix.tick(self.root, FakeApi(), paper=True, trading_base='https://api.alpaca.markets',
                                  now=OPEN)['state'], 'PAPER_REQUIRED')


if __name__ == '__main__':
    unittest.main()
