import json
import tempfile
import unittest
from pathlib import Path

import status_snapshot as ss


class StatusSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def write(self, name, data):
        (self.root / name).write_text(json.dumps(data), encoding='utf-8')

    def test_summarizes_front_page_without_secrets(self):
        self.write('status.json', {
            'version': '4.20.1', 'engine_state': 'RUNNING', 'paper': True, 'auth_ok': True,
            'last_update': '2026-12-13T21:00:00+00:00', 'day_pnl_usd': 12.345,
            'symbols': {'AAPL': {'market': 'STOCK', 'pos_qty': 2, 'avg_entry': 100, 'price': 101},
                        'MSFT': {'market': 'STOCK', 'pos_qty': 0, 'error': 'No bars', 'action': 'WAIT_DATA'}},
            'orders': [{'symbol': 'BTC/USD', 'side': 'buy', 'status': 'accepted',
                        'client_order_id': 'tbp-ctrend-btcusd-20261213-b'},
                       {'symbol': 'AAPL', 'side': 'sell', 'status': 'filled'}],
            'broker': {'api_key': 'must-not-leak', 'account_number': 'PA123'},
            'storage_budget': {'used_mb': 2200, 'remaining_mb': 7000, 'new_entries_blocked': False},
        })
        self.write('control.json', {'armed': True, 'paused': False, 'kill': False, 'api_secret': 'x'})
        self.write('saxo_sim_status.json', {'environment': 'SIM', 'account_connected': True,
                                            'refresh_token': 'must-not-leak'})
        self.write('crypto_trend_paper.json', {'killed': False, 'owned': ['BTC/USD'], 'budget_usd': 20000,
                                               'orders': {'tbp-x': {}}, 'history': [{'event': 'DECISION'}]})
        self.write('trend_shadow.json', {'history': [{'stock_nav': 1.0}, {'stock_nav': 1.01}]})
        line = ss.line(self.root, now=1765659600.0, memory={'oom_kills': 0, 'cgroup_limit_bytes': 1})
        self.assertTrue(line.startswith('STATUS_SNAPSHOT '))
        self.assertNotIn('must-not-leak', line)
        self.assertNotIn('PA123', line)
        snap = json.loads(line.split(' ', 1)[1])
        self.assertEqual(snap['engine_state'], 'RUNNING')
        self.assertEqual(list(snap['positions']), ['AAPL'])
        self.assertEqual(len(snap['open_orders']), 1)
        self.assertEqual(snap['open_orders'][0]['tag'], 'tbp-ctrend-')
        self.assertEqual(snap['controls']['armed'], True)
        self.assertEqual(snap['saxo_sim']['environment'], 'SIM')
        self.assertEqual(snap['crypto_trend_paper']['owned'], ['BTC/USD'])
        self.assertNotIn('orders', snap['crypto_trend_paper'])
        self.assertEqual(snap['trend_shadow']['days'], 2)
        self.assertEqual(snap['memory']['oom_kills'], 0)
        self.assertEqual(snap['symbol_errors'], {'MSFT': 'No bars'})
        self.assertEqual(snap['symbol_actions']['WAIT_DATA'], 1)
        self.assertLess(len(line), 20000)

    def test_missing_files_still_produce_a_line(self):
        snap = json.loads(ss.line(self.root).split(' ', 1)[1])
        self.assertIsNone(snap['engine_state'])
        self.assertEqual(snap['positions'], {})


if __name__ == '__main__':
    unittest.main()
