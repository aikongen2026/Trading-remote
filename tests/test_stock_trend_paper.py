import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import runtime_audit
import saxo_sim
import stock_trend_paper as stp
import trend_risk

PAPER = 'https://paper-api.alpaca.markets'


def epoch(text):
    return datetime.strptime(text, '%Y-%m-%d %H:%M').replace(tzinfo=UTC).timestamp()


def daily(symbol_closes, last_day='2026-12-11'):
    out = {}
    end = datetime.strptime(last_day, '%Y-%m-%d').toordinal()
    for s, closes in symbol_closes.items():
        days = [datetime.fromordinal(end - len(closes) + 1 + i).strftime('%Y-%m-%d') for i in range(len(closes))]
        out[s] = [{'t': d + 'T05:00:00Z', 'c': c} for d, c in zip(days, closes)]
    return out


def up(n=210):
    return [100.0 + i for i in range(n)]


def down(n=210):
    return [400.0 - i for i in range(n)]


class FakeApi:
    def __init__(self, equity=100000.0):
        self.equity = equity
        self.pos = {}
        self.open_symbols = set()
        self.orders = {}
        self.submitted = []
        self.is_open = True
        self.next_close = '2026-12-14T21:00:00Z'

    def clock(self):
        return {'is_open': self.is_open, 'next_close': self.next_close}

    def account(self):
        return {'equity': str(self.equity)}

    def positions(self):
        return [dict(symbol=s, **p) for s, p in self.pos.items()]

    def get_orders(self, limit=30, status='all', nested=True):
        return [{'symbol': s} for s in self.open_symbols]

    def get_order_by_client_order_id(self, cid):
        return self.orders.get(cid)

    def submit_notional_order(self, symbol, side, notional, *, tif, order_type, client_order_id):
        assert tif == 'day' and order_type == 'market' and side == 'buy'
        self.submitted.append(('buy', symbol, notional, client_order_id))
        qty = notional / 100.0
        self.orders[client_order_id] = {'id': client_order_id, 'status': 'filled',
                                        'filled_qty': str(qty), 'filled_avg_price': '100'}
        self.pos[symbol] = {'qty': str(qty), 'market_value': str(notional)}

    def submit_order(self, symbol, side, qty, *, tif, order_type, client_order_id, limit_price=None):
        assert side == 'sell' and order_type == 'market'
        self.submitted.append(('sell', symbol, qty, client_order_id))
        p = self.pos.pop(symbol)
        self.orders[client_order_id] = {'id': client_order_id, 'status': 'filled', 'filled_qty': p['qty'],
                                        'filled_avg_price': str(float(p['market_value']) / float(p['qty']))}


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.api = FakeApi()
        self.control(armed=True, paused=False, kill=False, symbols=['AAPL', 'MSFT', 'SPY'])
        self.bars = daily({'SPY': up(), 'AAPL': up(), 'MSFT': down(), 'GLD': up(), 'TLT': down()})
        stp._owned_cache.update(mtime=None, owned=frozenset())

    def tearDown(self):
        self.dir.cleanup()

    def control(self, **kw):
        (self.root / 'control.json').write_text(json.dumps(kw), encoding='utf-8')

    def fetch(self, kind, symbols, start):
        assert kind == 'stocks'
        self.asked = list(symbols)
        return self.bars

    def tick(self, at='2026-12-14 15:30', **kw):
        return stp.tick(self.root, epoch(at), paper=True, trading_base=PAPER, api=self.api,
                        fetch=self.fetch, sleep=lambda s: None, **kw)


class RelativeStrengthSelectionTests(unittest.TestCase):
    """Owner decision 20 Dec 2026: at most ten names, best relative strength first."""

    @staticmethod
    def field(n=14):
        closes = {'SPY': up()}
        for i in range(n):  # S0 strongest ... S13 weakest, all above their averages
            closes[f'S{i:02d}'] = [100.0 + (n - i) * 0.5 * k for k in range(210)]
        return closes

    def test_only_the_ten_strongest_are_held(self):
        held, regime = stp.targets(self.field())
        self.assertEqual(regime, 'RISK_ON')
        self.assertEqual(len(held), stp.MAX_HELD)
        self.assertNotIn('S13', held)  # weakest is left out

    def test_selection_matches_rank_order(self):
        closes = self.field()
        import trend_rank
        scores, _ = stp.qualified(closes)
        expected = set(trend_rank.rank(sorted(scores), closes)[:10])
        self.assertEqual(stp.targets(closes)[0], expected)

    def test_held_name_stays_inside_top_twenty_but_new_names_need_top_ten(self):
        closes = self.field(14)
        held, _ = stp.targets(closes, held_before={'S12'})  # rank ~13, still in top 20
        self.assertIn('S12', held)
        self.assertEqual(len(held), stp.MAX_HELD)

    def test_held_name_outside_top_twenty_is_released(self):
        closes = self.field(25)
        held, _ = stp.targets(closes, held_before={'S24'})
        self.assertNotIn('S24', held)

    def test_never_more_than_ten_and_filter_switch(self):
        held, _ = stp.targets(self.field(30), held_before={f'S{i:02d}' for i in range(5, 20)})
        self.assertLessEqual(len(held), stp.MAX_HELD)
        off = self.field(14)
        off['SPY'] = down()
        held, regime = stp.targets(off, regime_filter=True)
        self.assertEqual(regime, 'RISK_OFF')
        self.assertEqual(held, set())
        held, _ = stp.targets(off)  # filter off (default): the ten strongest are still held
        self.assertEqual(len(held), stp.MAX_HELD)

    def test_non_positive_score_is_not_held(self):
        closes = {'SPY': up(), 'GLD': up(), 'FLAT': [100.0] * 210}
        self.assertEqual(stp.targets(closes)[0], {'SPY', 'GLD'})


class RuleTests(unittest.TestCase):
    def test_etf_rule_and_stock_rule_with_regime(self):
        closes = {'SPY': up(), 'AAPL': up(), 'MSFT': down(), 'GLD': up(), 'TLT': down()}
        held, regime = stp.targets(closes)
        self.assertEqual(regime, 'RISK_ON')
        self.assertEqual(held, {'SPY', 'AAPL', 'GLD'})

    def test_risk_off_keeps_only_trending_etfs(self):
        closes = {'SPY': down(), 'AAPL': up(), 'GLD': up()}
        held, regime = stp.targets(closes, regime_filter=True)
        self.assertEqual(regime, 'RISK_OFF')
        self.assertEqual(held, {'GLD'})

    def test_filter_is_off_by_default_so_trending_stocks_are_held_in_risk_off(self):
        closes = {'SPY': down(), 'AAPL': up(), 'MSFT': down(), 'GLD': up()}
        held, regime = stp.targets(closes)
        self.assertFalse(stp.STOCK_REGIME_FILTER)
        self.assertEqual(regime, 'RISK_OFF')  # still reported
        self.assertEqual(held, {'AAPL', 'GLD'})  # own 100d trend is enough, SPY itself is below 200d

    def test_control_file_can_turn_the_filter_back_on(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(stp.regime_filter_on(d))
            (Path(d) / 'control.json').write_text(json.dumps({'stock_regime_filter': True}), encoding='utf-8')
            self.assertTrue(stp.regime_filter_on(d))
            (Path(d) / 'control.json').write_text('{bad', encoding='utf-8')
            self.assertFalse(stp.regime_filter_on(d))

    def test_shared_limits(self):
        self.assertEqual(trend_risk.LIMITS['stocks'], {'total': 0.20, 'per_symbol': 0.02, 'kill_loss': 0.15})
        self.assertEqual(trend_risk.LIMITS['crypto'], {'total': 0.20, 'per_symbol': 0.07, 'kill_loss': 0.15})
        self.assertAlmostEqual(trend_risk.slot_notional(100000, 3, 'stocks'), 2000.0)
        self.assertAlmostEqual(trend_risk.slot_notional(100000, 40, 'stocks'), 500.0)

    def test_legacy_engines_are_data_only(self):
        self.assertFalse(trend_risk.legacy_entries_enabled())


class ShortSessionTests(unittest.TestCase):
    def test_short_day_waits_thirty_minutes_after_the_open(self):
        close = '2026-11-27T18:00:00Z'  # 13:00 ET early close
        clock = {'is_open': True, 'next_close': close}
        self.assertFalse(stp._session_ready(clock, epoch('2026-11-27 14:35')))  # 09:35 ET
        self.assertFalse(stp._session_ready(clock, epoch('2026-11-27 14:59')))
        self.assertTrue(stp._session_ready(clock, epoch('2026-11-27 15:00')))   # 10:00 ET
        self.assertFalse(stp._session_ready(clock, epoch('2026-11-27 17:55')))  # < 10 min left

    def test_full_day_unchanged(self):
        clock = {'is_open': True, 'next_close': '2026-12-14T21:00:00Z'}
        self.assertFalse(stp._session_ready(clock, epoch('2026-12-14 14:35')))
        self.assertTrue(stp._session_ready(clock, epoch('2026-12-14 15:00')))
        self.assertFalse(stp._session_ready({'is_open': False, 'next_close': '2026-12-14T21:00:00Z'},
                                            epoch('2026-12-14 16:00')))


class GuardTests(Base):
    def test_live_is_refused(self):
        self.assertEqual(stp.tick(self.root, paper=False, trading_base=PAPER, api=self.api)['state'],
                         'PAPER_REQUIRED')
        self.assertEqual(stp.tick(self.root, paper=True, trading_base='https://api.alpaca.markets',
                                  api=self.api)['state'], 'PAPER_REQUIRED')
        self.assertEqual(self.api.submitted, [])

    def test_waits_for_open_session_and_thirty_minutes(self):
        self.api.is_open = False
        self.assertEqual(self.tick()['state'], 'MONITORED')
        self.api.is_open = True
        self.assertEqual(self.tick('2026-12-14 14:40')['state'], 'MONITORED')  # 10 min after open
        self.assertEqual(self.api.submitted, [])

    def test_paused_controls_block_buys(self):
        self.control(armed=True, paused=True, symbols=['AAPL'])
        result = self.tick()
        self.assertEqual(result['state'], 'DECIDED')
        self.assertEqual(self.api.submitted, [])
        self.assertEqual(stp.owned_symbols(self.root), frozenset())


class DecisionTests(Base):
    def test_buys_trend_names_within_limits_once_per_week(self):
        result = self.tick()
        self.assertEqual(result['state'], 'DECIDED')
        self.assertEqual(result['target_held'], ['AAPL', 'GLD', 'SPY'])
        self.assertIn('EWJ', self.asked)
        buys = [x for x in self.api.submitted if x[0] == 'buy']
        self.assertEqual(sorted(b[1] for b in buys), ['AAPL', 'GLD', 'SPY'])
        self.assertTrue(all(b[2] <= 2000.0 + 1e-6 for b in buys))  # 2 % per name
        self.assertTrue(buys[0][3].startswith('tbp-strend-'))
        self.assertEqual(stp.owned_symbols(self.root), frozenset({'AAPL', 'GLD', 'SPY'}))
        self.assertEqual(self.tick('2026-12-15 15:30')['state'], 'MONITORED')
        self.assertEqual(len(self.api.submitted), 3)

    def test_strongest_names_are_bought_first(self):
        self.bars = daily({'SPY': [100.0 + i for i in range(210)],
                           'AAPL': [100.0 + 0.05 * i for i in range(210)],
                           'GLD': [100.0 + 3.0 * i for i in range(210)]})
        self.control(armed=True, symbols=['AAPL', 'SPY'])
        self.tick()
        buys = [x[1] for x in self.api.submitted if x[0] == 'buy']
        self.assertEqual(buys, ['GLD', 'SPY', 'AAPL'])  # not alphabetical

    def test_total_never_above_twenty_percent(self):
        names = {f'S{i}': up() for i in range(60)}
        names['SPY'] = up()
        self.bars = daily(names)
        self.control(armed=True, symbols=sorted(names))
        self.tick()
        total = sum(n for side, _, n, _ in self.api.submitted if side == 'buy')
        self.assertLessEqual(total, 20000.0 + 1e-6)

    def test_name_held_elsewhere_is_not_claimed(self):
        self.api.pos['AAPL'] = {'qty': '2', 'market_value': '300'}
        self.api.open_symbols = {'GLD'}
        result = self.tick()
        self.assertEqual(result['blocked'], ['AAPL', 'GLD'])
        self.assertEqual([x[1] for x in self.api.submitted], ['SPY'])

    def test_weekly_exit_sells_full_quantity_and_releases(self):
        self.tick()
        self.bars = daily({'SPY': down(), 'AAPL': up(), 'GLD': up()}, last_day='2026-12-18')
        self.api.next_close = '2026-12-21T21:00:00Z'
        self.control(armed=True, symbols=['AAPL', 'SPY'], stock_regime_filter=True)
        result = self.tick('2026-12-21 15:30')
        self.assertEqual(result['exits'], ['AAPL', 'SPY'])  # filter on, risk off: stocks out, SPY below its 200d
        sells = [x for x in self.api.submitted if x[0] == 'sell']
        self.assertEqual(sorted(s[1] for s in sells), ['AAPL', 'SPY'])
        self.tick('2026-12-21 15:45')
        self.assertEqual(stp.owned_symbols(self.root), frozenset({'GLD'}))


class VolatilityScaleTests(Base):
    def test_vol_scale_only_shrinks_and_handles_bad_data(self):
        calm = [100.0 * (1.0005 ** i) for i in range(30)]
        wild = [100.0 * (1.03 if i % 2 else 0.97) ** 1 for i in range(30)]
        wild = [100.0]
        for i in range(29):
            wild.append(wild[-1] * (1.03 if i % 2 else 0.97))
        self.assertEqual(trend_risk.vol_scale(calm), 1.0)
        shrunk = trend_risk.vol_scale(wild)
        self.assertTrue(0.0 < shrunk < 0.5)
        self.assertEqual(trend_risk.vol_scale(None), 1.0)
        self.assertEqual(trend_risk.vol_scale([100.0] * 5), 1.0)
        self.assertEqual(trend_risk.vol_scale([100.0] * 20 + [-1.0]), 1.0)
        self.assertLessEqual(shrunk, 1.0)

    def test_high_market_volatility_gives_smaller_buys_never_larger(self):
        calm = self.tick()
        base = sorted(b[2] for b in self.api.submitted if b[0] == 'buy')
        self.setUp()
        spy = up(200)
        for i in range(10):
            spy.append(spy[-1] * (1.03 if i % 2 else 0.97))
        self.bars = daily({'SPY': spy, 'AAPL': up(210), 'MSFT': down(), 'GLD': up(), 'TLT': down()})
        self.tick()
        wild = sorted(b[2] for b in self.api.submitted if b[0] == 'buy')
        self.assertEqual(len(wild), len(base))
        self.assertTrue(all(w < b for w, b in zip(wild, base)))
        self.assertTrue(all(w <= 2000.0 + 1e-6 for w in wild))


class KillSwitchTests(Base):
    def test_fifteen_percent_loss_closes_and_stops(self):
        self.tick()
        self.assertAlmostEqual(stp.read_state(self.root)['budget_usd'], 20000.0)
        for p in self.api.pos.values():
            p['market_value'] = '0.01'
        self.api.pos['AAPL']['market_value'] = str(6000 - 3100)
        result = self.tick('2026-12-14 16:00')
        self.assertEqual(result['state'], 'KILLED')
        self.assertEqual(self.api.pos, {})
        count = len(self.api.submitted)
        self.api.next_close = '2026-12-21T21:00:00Z'
        self.assertEqual(self.tick('2026-12-21 15:30')['state'], 'KILLED')
        self.assertEqual(len(self.api.submitted), count)


class OldEngineSeparationTests(Base):
    def test_supervisor_skips_trend_owned_names(self):
        class Guard:
            def get_exit(self, *a):
                return None
        pos = [{'symbol': 'GLD', 'qty': '3'}]
        out = runtime_audit.supervise_stocks(None, pos, [], {}, Guard(), {'armed': True}, {'is_open': True},
                                             None, skip=frozenset({'GLD'}), open_orders=[])
        self.assertEqual(out['unknown_positions'], [])
        self.assertEqual(out['actions'], {})

    def test_saxo_sim_has_the_shared_data_only_switch(self):
        self.assertIs(saxo_sim.trend_risk, trend_risk)


if __name__ == '__main__':
    unittest.main()


class LostStateRecoveryTests(Base):
    """The state file is gone but the broker still holds what the engine bought."""

    def lose_state(self):
        (self.root / stp.STATE_FILE).unlink()
        stp._owned_cache.update(mtime=None, owned=frozenset())

    def history(self):
        # what the broker keeps: our orders, newest first, plus a foreign one
        out = [dict(client_order_id=cid, symbol=sym, side=side, **o)
               for cid, (sym, side, o) in self.api.history.items()]
        out.append({'client_order_id': 'manual-1', 'symbol': 'ZZZ', 'side': 'buy', 'status': 'filled',
                    'filled_qty': '1', 'filled_avg_price': '5'})
        return out

    def setUp(self):
        super().setUp()
        self.api.history = {}
        api = self.api
        orig_buy, orig_sell = api.submit_notional_order, api.submit_order

        def buy(symbol, side, notional, **kw):
            orig_buy(symbol, side, notional, **kw)
            api.history[kw['client_order_id']] = (symbol, side, dict(api.orders[kw['client_order_id']]))

        def sell(symbol, side, qty, **kw):
            orig_sell(symbol, side, qty, **kw)
            api.history[kw['client_order_id']] = (symbol, side, dict(api.orders[kw['client_order_id']]))

        api.submit_notional_order, api.submit_order = buy, sell
        api.get_orders = lambda limit=30, status='all', nested=True: self.history()

    def test_positions_are_owned_again_without_any_new_order(self):
        self.tick()
        before = len(self.api.submitted)
        self.lose_state()
        result = self.tick('2026-12-15 15:30')
        self.assertEqual(len(self.api.submitted), before)  # nothing bought or sold
        state = stp.read_state(self.root)
        self.assertEqual(sorted(state['owned']), ['AAPL', 'GLD', 'SPY'])
        self.assertEqual(stp.owned_symbols(self.root), frozenset({'AAPL', 'GLD', 'SPY'}))
        self.assertEqual(state['decided_week'], '2026-W51')  # this week's decision stays made
        self.assertEqual(result['state'], 'MONITORED')
        self.assertTrue(any(e.get('event') == 'RECOVERED' for e in state['history']))
        self.assertNotIn('ZZZ', state['owned'])  # a manual order is never claimed

    def test_cash_flow_is_rebuilt_so_the_loss_rule_sees_real_pnl(self):
        self.tick()
        self.lose_state()
        self.tick('2026-12-15 15:30')
        state = stp.read_state(self.root)
        self.assertAlmostEqual(state['net_cash_out'], sum(n for s, _, n, _ in self.api.submitted if s == 'buy'), places=2)

    def test_recovered_orders_cannot_be_sent_twice(self):
        self.tick()
        self.lose_state()
        self.tick('2026-12-15 15:30')
        self.assertTrue(all(r.get('accounted') for r in stp.read_state(self.root)['orders'].values()))
        self.assertEqual(len(stp.read_state(self.root)['orders']), 3)

    def test_old_decision_week_decides_again_with_owned_names_kept(self):
        self.tick()
        self.lose_state()
        self.api.next_close = '2026-12-21T21:00:00Z'
        result = self.tick('2026-12-21 15:30')  # a later week: normal decision, held names are not rebought
        self.assertEqual(result['state'], 'DECIDED')
        self.assertEqual(len([x for x in self.api.submitted if x[0] == 'buy']), 3)  # no rebuy of held names

    def test_open_buy_order_claims_the_name(self):
        self.api.history['tbp-strend-aapl-2026W51-b'] = ('AAPL', 'buy', {'status': 'new', 'filled_qty': '0', 'filled_avg_price': '0'})
        self.api.orders['tbp-strend-aapl-2026W51-b'] = {'id': 'x', 'status': 'new', 'filled_qty': '0', 'filled_avg_price': '0'}
        self.tick()
        state = stp.read_state(self.root)
        self.assertIn('AAPL', state['owned'])
        self.assertFalse(state['orders']['tbp-strend-aapl-2026W51-b'].get('accounted'))

    def test_broker_history_unreadable_changes_nothing(self):
        def orders(limit=30, status='all', nested=True):
            if status == 'all':
                raise ConnectionError('history down')
            return []
        self.api.get_orders = orders
        result = self.tick()  # recovery is skipped quietly; the tick itself carries on as before
        self.assertEqual(result['state'], 'DECIDED')
        self.assertFalse(any(e.get('event') == 'RECOVERED' for e in stp.read_state(self.root)['history']))

    def test_intact_state_is_never_touched(self):
        self.tick()
        state_before = stp.read_state(self.root)
        self.tick('2026-12-15 15:30')
        self.assertFalse(any(e.get('event') == 'RECOVERED' for e in stp.read_state(self.root)['history']))
        self.assertEqual(sorted(stp.read_state(self.root)['owned']), sorted(state_before['owned']))
