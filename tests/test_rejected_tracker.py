import json
import tempfile
import unittest
from datetime import datetime, timedelta, UTC
from pathlib import Path

import rejected_tracker as rt


def days(n, end='2026-12-14'):
    e = datetime.strptime(end, '%Y-%m-%d')
    return [(e - timedelta(days=n - 1 - i)).strftime('%Y-%m-%d') for i in range(n)]


def ser(closes, end='2026-12-14'):
    return list(zip(days(len(closes), end), closes))


def line(n, start, step):
    return [start + i * step for i in range(n)]


class ClassifyTests(unittest.TestCase):
    def test_stock_categories(self):
        s = {'SPY': ser(line(210, 100, 1)), 'UP': ser(line(120, 100, 1)), 'DOWN': ser(line(120, 300, -1)),
             'GLD': ser(line(210, 100, -0.1)), 'SHY': ser(line(210, 80, 0.1))}
        got = rt.classify_stocks(s)
        self.assertEqual(got['UP'], 'STOCK_pass')
        self.assertEqual(got['DOWN'], 'STOCK_below100')
        self.assertEqual(got['GLD'], 'ETF_below200')
        self.assertNotIn('SHY', got)

    def test_regime_off_labels_blocked_names(self):
        s = {'SPY': ser(line(210, 400, -1)), 'UP': ser(line(120, 100, 1)), 'DOWN': ser(line(120, 300, -1))}
        got = rt.classify_stocks(s)
        self.assertEqual(got['UP'], 'STOCK_blocked_by_SPY_regime')
        self.assertEqual(got['DOWN'], 'STOCK_below100_regimeoff')

    def test_short_history_gives_nothing(self):
        self.assertEqual(rt.classify_stocks({'SPY': ser(line(50, 100, 1))}), {})

    def test_crypto_breakout_with_and_without_long_average(self):
        up = line(230, 100, 1)
        down_then_pop = line(220, 500, -1) + [300, 301, 302, 303, 304, 305, 306, 307, 308, 330]
        got = rt.classify_crypto({'UP/USD': ser(up), 'POP/USD': ser(down_then_pop)})
        self.assertEqual(got['UP/USD'], 'BRK_pass')
        self.assertEqual(got['POP/USD'], 'BRK_below_SMA200')


class StepTests(unittest.TestCase):
    def stocks(self, end, n=210, bump=0.0):
        return {'SPY': ser(line(n, 100, 1), end), 'UP': ser(line(n, 100, 1 + bump), end)}

    def test_records_once_per_week_and_measures_horizons(self):
        st = rt.step({}, self.stocks('2026-12-14'), {})
        self.assertEqual({o['sym'] for o in st['pending']}, {'SPY', 'UP'})
        again = rt.step(st, self.stocks('2026-12-15'), {})
        self.assertEqual(len(again['pending']), 2)  # same ISO week: no new rows
        self.assertEqual({k.split('|')[2] for k in again['stats']}, {'1'})  # only the 1-day horizon is due
        # 14 days later: 1, 3, 7, 14 day horizons are measured
        far = {'SPY': ser(line(224, 100, 1), '2026-12-28'), 'UP': ser(line(224, 100, 1), '2026-12-28')}
        out = rt.step(again, far, {})
        keys = sorted(k.split('|')[2] for k in out['stats'] if k.startswith('stocks|STOCK_pass'))
        self.assertEqual(keys, ['1', '14', '3', '7'])
        stat = out['stats']['stocks|STOCK_pass|14']
        self.assertEqual(stat['n'], 1)
        self.assertGreater(stat['sum'], 0)
        self.assertEqual(stat['wins'], 1)

    def test_horizon_not_measured_before_data_reaches_it(self):
        st = rt.step({}, self.stocks('2026-12-14'), {})
        near = rt.step(st, {'SPY': ser(line(211, 100, 1), '2026-12-15'), 'UP': ser(line(211, 100, 1), '2026-12-15')}, {})
        self.assertEqual({k.split('|')[2] for k in near['stats']}, {'1'})

    def test_pending_dropped_after_last_horizon(self):
        st = rt.step({}, self.stocks('2026-12-14'), {})
        end = {'SPY': ser(line(280, 100, 1), '2027-02-20'), 'UP': ser(line(280, 100, 1), '2027-02-20')}
        out = rt.step(st, end, {})
        self.assertEqual([o for o in out['pending'] if o['day'] == '2026-12-14'], [])
        self.assertEqual(out['stats']['stocks|STOCK_pass|60']['n'], 1)

    def test_crypto_is_recorded_daily_and_bounded(self):
        c1 = {'UP/USD': ser(line(230, 100, 1), '2026-12-14')}
        st = rt.step({}, {}, c1)
        self.assertEqual(len(st['pending']), 1)
        self.assertEqual(len(rt.step(st, {}, c1)['pending']), 1)  # same day: no duplicate
        c2 = {'UP/USD': ser(line(231, 100, 1), '2026-12-15')}
        self.assertEqual(len(rt.step(st, {}, c2)['pending']), 2)
        st['pending'] = [dict(o, day='2026-12-14') for o in st['pending']] * 5000
        self.assertLessEqual(len(rt.step(st, {}, {})['pending']), rt.MAX_PENDING)

    def test_no_order_authority_and_summary(self):
        st = rt.step({}, self.stocks('2026-12-14'), {})
        self.assertIs(st['order_authority'], False)
        far = {'SPY': ser(line(224, 100, 1), '2026-12-28'), 'UP': ser(line(224, 100, 1), '2026-12-28')}
        summ = rt.summary(rt.step(st, far, {}))
        self.assertIn('stocks:STOCK_pass', summ['categories'])
        self.assertEqual(summ['categories']['stocks:STOCK_pass']['14d']['hit_pct'], 100.0)


class StateFileTests(unittest.TestCase):
    def test_roundtrip_and_corrupt_state(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(rt.read_state(d), {})
            summ = rt.observe(d, {'SPY': ser(line(210, 100, 1)), 'UP': ser(line(210, 100, 1))}, {})
            self.assertEqual(summ['pending'], 2)
            self.assertEqual(rt.read_state(d)['schema'], rt.SCHEMA)
            (Path(d) / rt.STATE_FILE).write_text('{bad', encoding='utf-8')
            self.assertEqual(rt.read_state(d), {})

    def test_trend_shadow_tick_logs_and_survives_tracker_failure(self):
        import trend_shadow as ts
        bars = lambda n, end: [{'t': d + 'T00:00:00Z', 'c': 100.0 + i} for i, d in enumerate(days(n, end))]
        def fetch(kind, symbols, start):
            return {s: bars(230, '2026-12-14') for s in (['SPY', 'AAPL'] if kind == 'stocks' else ['BTC/USD'])}
        now = datetime(2026, 12, 14, 23, 0, tzinfo=UTC).timestamp()
        with tempfile.TemporaryDirectory() as d:
            out = ts.tick(d, now, paper=True, fetch=fetch)
            self.assertEqual(out['state'], 'EVALUATED')
            self.assertTrue((Path(d) / rt.STATE_FILE).exists())
            orig = rt.observe
            rt.observe = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom'))
            try:
                out = ts.tick(d, now + 86400 * 2, paper=True, fetch=fetch)
            finally:
                rt.observe = orig
            self.assertIn(out['state'], ('EVALUATED', 'SESSION_ALREADY_RECORDED'))


if __name__ == '__main__':
    unittest.main()
