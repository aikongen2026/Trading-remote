import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import performance_view as pv
import control_server as cs


def hist(n):
    rows = []
    for i in range(n):
        d = f'2026-12-{i + 1:02d}'
        rows.append({'stock_day': d, 'crypto_day': d, 'stock_nav': 1 + i * .01, 'crypto_nav': 1 - i * .005,
                     'spy_hold_nav': 1 + i * .005, 'etf_nav': 1.0})
    return rows


class PerformanceViewTests(unittest.TestCase):
    def test_aggregate_nav_weeks_and_months(self):
        rows = [('2026-12-01', 1.0), ('2026-12-04', 1.1), ('2026-12-08', 1.21), ('2027-01-05', 1.331)]
        m = pv.aggregate_nav(rows, 'month')
        self.assertEqual([r['period'] for r in m], ['2026-12', '2027-01'])
        self.assertAlmostEqual(m[0]['ret_pct'], 21.0, places=1)
        self.assertAlmostEqual(m[1]['ret_pct'], 10.0, places=1)
        self.assertEqual(len(pv.aggregate_nav(rows, 'week')), 3)

    def test_aggregate_equity_and_account(self):
        import datetime as dt
        base = int(dt.datetime(2026, 12, 1, tzinfo=dt.UTC).timestamp())
        h = {'timestamp': [base + i * 86400 for i in range(10)], 'equity': [0] + [100000 + i * 100 for i in range(1, 10)]}
        a = pv.account_periods(h)
        self.assertTrue(a['available'])
        self.assertEqual(a['start_equity'], 100100.0)
        self.assertAlmostEqual(sum(r['pnl_usd'] for r in a['monthly']), 800.0, places=1)
        self.assertFalse(pv.account_periods({})['available'])

    def test_trend_vs_spy_and_unrealized(self):
        t = pv.trend_vs_spy({'history': hist(5)})
        self.assertEqual(t['days'], 5)
        self.assertAlmostEqual(t['return_pct']['aksjer'], 4.0)
        self.assertAlmostEqual(t['stocks_minus_spy_pct'], 2.0)
        self.assertEqual(pv.trend_vs_spy({})['days'], 0)
        u = pv.unrealized({'symbols': {'A': {'pos_qty': 2, 'avg_entry': 10, 'price': 12}, 'B': {'pos_qty': 0}}})
        self.assertEqual(u, {'usd': None, 'positions': None})  # quotes alone are not broker P/L
        meta = dict(positions_status='OK', open_positions_count=1, open_unverified_rows=0)
        row = dict(open_state='OK', open_asof='1970-01-01T00:01:40Z', unrealized_usd=4)
        u = pv.unrealized(dict(symbol_pnl=meta, symbols={'A': dict(pnl=row)}), now=101)
        self.assertEqual(u, {'usd': 4.0, 'positions': 1})

    def test_endpoint_read_only_and_page_keeps_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'status.json').write_text(json.dumps({'symbols': {}}))
            with patch.object(cs, 'STATE_DIR', tmp), patch.object(cs, 'AUTH_REQUIRED', False), \
                    patch.object(cs, 'PUBLIC_MODE', False):
                pv._cache.update(ts=0.0, value=None)
                c = cs.app.test_client()
                d = c.get('/api/performance').get_json()
                self.assertTrue(d['ok'])
                self.assertTrue(d['paper_only'])
                self.assertEqual(d['trend']['days'], 0)
                page = c.get('/').get_data(as_text=True)
                self.assertIn('id="perfCard"', page)
                self.assertIn('Enkel resultatoversikt', page)
                self.assertIn('Strategitester', page)


if __name__ == '__main__':
    unittest.main()
