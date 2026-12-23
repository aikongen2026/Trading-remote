import tempfile
import unittest
from unittest.mock import Mock
import drawdown_guard as dg
import trading_bot as tb
from tests import test_stock_trend_paper as stock, test_crypto_trend_paper as crypto


class Guard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = tmp.name
        dg.observe(self.d, 100000, lambda _: 0, 100)

    def test_deposit_masks_breach(self):
        dg.observe(self.d, 96000, lambda _: 2000, 160)
        self.assertEqual(dg.buy_blocked(self.d, 161), (True, 'HALTED'))

    def test_invalid_after_valid(self):
        dg.observe(self.d, None, now=160)
        self.assertTrue(dg.buy_blocked(self.d, 161)[0])

    def test_partial_activity_page(self):
        api = Mock()
        api._req.return_value = [{'net_amount': '1'}] * 100
        with self.assertRaises(ValueError):
            tb.AlpacaRest.cash_flows_since(api, '2026-12-22T21:00:00Z')

    def test_missing_amount(self):
        api = Mock()
        api._req.return_value = [{}]
        with self.assertRaises(ValueError):
            tb.AlpacaRest.cash_flows_since(api, '2026-12-22T21:00:00Z')

    def test_partial_fill_and_unreadable_position(self):
        import trend_risk
        before = {'x': {'market_value': '20000'}}
        for new in ({}, {'x': {'market_value': '3000'}}):
            self.assertEqual(trend_risk.reserved_value(before, new), 20000)
        self.assertEqual(trend_risk.reserved_value(before, {'x': {}}), float('inf'))

    def test_calendar(self):
        from datetime import datetime
        from unittest.mock import patch
        api = tb.AlpacaRest.__new__(tb.AlpacaRest)
        api.cfg = Mock(trading_base='offline')
        api._req = Mock(return_value=[{'date':'2026-11-27', 'close':'13:00'}])
        with patch.object(tb, 'eastern_now', return_value=datetime(2026,11,30)):
            self.assertEqual(api._previous_close(), '2026-11-27T18:00:00Z')

    def test_daily_net(self):
        for flow in (2000, -2000):
            self.assertEqual(tb.calc_day_pnl_usd(dict(equity=99000+flow, last_equity=100000,
                                                      day_net_flow_usd=flow)), -1000)


class Stocks(stock.Base):
    def test_unconfirmed_exit(self):
        stock.stp.write_state(self.root, dict(schema=stock.stp.SCHEMA, owned=['MSFT'], orders={}, history=[], net_cash_out=20000))
        self.api.pos['MSFT'] = dict(qty='100', market_value='20000')
        self.api.submit_order = Mock(side_effect=TimeoutError)
        self.tick()
        self.api.submit_order.assert_called_once()
        self.assertFalse([r for r in self.api.submitted if r[0]=='buy'])


class Coins(crypto.Base):
    def test_unfilled_limit(self):
        crypto.ct.write_state(self.root, dict(schema=crypto.ct.SCHEMA, owned=['ETH/USD'], orders={}, history=[], net_cash_out=20000))
        self.api.pos['ETHUSD'] = dict(qty='200', market_value='20000')
        self.bars['ETH/USD'][-1]['c'] = 90
        self.api.fill_limits = False
        self.tick('2026-12-14 00:15')
        self.assertEqual([r[0] for r in self.api.submitted], ['sell'])


class FlowCache(unittest.TestCase):
    def test_flows_read_once_a_minute_and_failure_is_kept(self):
        api = tb.AlpacaRest.__new__(tb.AlpacaRest)
        api.cash_flows_since = Mock(return_value=5.0)
        for _ in range(3):
            self.assertEqual(api._flows_cached('t'), 5.0)
        api.cash_flows_since.assert_called_once()
        api.cash_flows_since = Mock(side_effect=ValueError('x'))
        for _ in range(2):
            with self.assertRaises(ValueError):
                api._flows_cached('u')
        api.cash_flows_since.assert_called_once()
