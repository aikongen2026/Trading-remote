"""Pure offline regressions for verified, simultaneous position totals."""
import ast
import copy
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import performance_view as pv


class VerifiedPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 18, tzinfo=UTC)

    def snapshot(self):
        stamp = self.now.isoformat()
        return {'symbol_pnl': {'positions_status': 'OK', 'open_positions_count': 3,
                               'open_unverified_rows': 0},
                'symbols': {
                    'AAPL': {'pos_qty': 2, 'price': 999, 'avg_entry': 100,
                             'pnl': {'open_state': 'OK', 'open_asof': stamp, 'unrealized_usd': 10.25}},
                    'SHORT': {'pos_qty': -1, 'pnl': {'open_state': 'OK', 'open_asof': stamp,
                                                   'unrealized_usd': -3}},
                    'BTC/USD': {'pos_qty': .1, 'pnl': {'open_state': 'OK', 'open_asof': stamp,
                                                      'unrealized_usd': 0}},
                    'SOLD': {'pos_qty': 0, 'pnl': {'open_state': 'FLAT', 'open_asof': stamp}}
                }}

    def test_simultaneous_long_short_crypto_total_uses_broker_pnl(self):
        status = self.snapshot()
        before = copy.deepcopy(status)
        result = pv.unrealized(status, now=self.now.timestamp())
        self.assertEqual(result['usd'], 7.25)
        self.assertEqual(result['positions'], 3)
        self.assertEqual(status, before)

    def test_missing_invalid_stale_or_partial_data_never_becomes_zero_or_subtotal(self):
        for bad in (None, '', True, 'nan', 'inf', '-inf', 'bad'):
            status = self.snapshot()
            status['symbols']['SHORT']['pnl']['unrealized_usd'] = bad
            with self.subTest(bad=bad):
                self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])
        for state in ('STALE', 'UNAVAILABLE', 'PENDING'):
            status = self.snapshot()
            status['symbols']['SHORT']['pnl']['open_state'] = state
            self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])
        for offset in (-61, 1):
            status = self.snapshot()
            status['symbols']['SHORT']['pnl']['open_asof'] = (self.now + timedelta(seconds=offset)).isoformat()
            self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])
        status = self.snapshot()
        del status['symbols']['SHORT']
        self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])

    def test_missing_metadata_or_raw_prices_are_not_verified_results(self):
        for status in ({}, None, {'symbols': {}}, {'symbols': {'X': {'pos_qty': 2, 'price': 12, 'avg_entry': 10}}}):
            self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])

    def test_mixed_snapshots_and_duplicate_aliases_are_not_double_counted(self):
        status = self.snapshot()
        status['symbols']['BTCUSD'] = copy.deepcopy(status['symbols']['BTC/USD'])
        self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])
        status = self.snapshot()
        status['symbols']['SHORT']['pnl']['open_asof'] = (self.now - timedelta(seconds=1)).isoformat()
        self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])

    def test_verified_flat_is_zero_only_with_fresh_evidence(self):
        status = self.snapshot()
        status['symbol_pnl']['open_positions_count'] = 0
        status['symbols'] = {'X': {'pnl': {'open_state': 'FLAT', 'open_asof': self.now.isoformat()}}}
        self.assertEqual(pv.unrealized(status, now=self.now.timestamp())['usd'], 0)
        status['symbol_pnl']['positions_status'] = 'STALE'
        self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])

    def test_real_producer_snapshot_sums_manual_and_crypto_positions(self):
        from symbol_pnl_view import dashboard_symbol_pnl
        positions = [
            {'symbol': 'AAPL', 'qty': '2', 'unrealized_pl': '10.25'},
            {'symbol': 'SHORT', 'qty': '-1', 'unrealized_pl': '-3'},
            {'symbol': 'BTCUSD', 'qty': '.1', 'asset_class': 'crypto', 'unrealized_pl': '0'},
        ]
        # Pending realized history does not prevent a verified open total.
        rows, meta = dashboard_symbol_pnl({'AAPL': {'price': 999}}, {}, positions,
                                          self.now, now=self.now)
        self.assertEqual(pv.unrealized({'symbols': rows, 'symbol_pnl': meta},
                                      now=self.now.timestamp()), {'usd': 7.25, 'positions': 3})

    def test_coverage_metadata_and_numeric_overflow_fail_closed(self):
        for change in ({'open_positions_count': 4}, {'open_positions_count': True},
                       {'open_unverified_rows': 1}, {'open_unverified_rows': False},
                       {'positions_status': 'STALE'}):
            status = self.snapshot()
            status['symbol_pnl'].update(change)
            self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])
        status = self.snapshot()
        status['symbols']['AAPL']['pnl']['unrealized_usd'] = 1e308
        status['symbols']['SHORT']['pnl']['unrealized_usd'] = 1e308
        self.assertIsNone(pv.unrealized(status, now=self.now.timestamp())['usd'])

    def test_build_uses_injected_clock_for_snapshot_freshness(self):
        import sys
        import types
        from unittest.mock import patch
        with patch.dict(sys.modules, {'trend_shadow': types.SimpleNamespace(read_state=lambda root: {})}), \
                patch.object(pv, '_read', return_value=self.snapshot()), \
                patch.object(pv, '_cache', {'ts': 0.0, 'value': None}):
            result = pv.build('/unused', now=self.now.timestamp())
        self.assertEqual(result['unrealized'], {'usd': 7.25, 'positions': 3})
        self.assertFalse(result['account']['available'])

    def test_dashboard_missing_account_results_default_to_unknown(self):
        tree = ast.parse((Path(pv.__file__).parent / 'control_server.py').read_text())
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'api_status')
        defaults = next(node.value for node in fn.body if isinstance(node, ast.Assign)
                        and any(isinstance(target, ast.Name) and target.id == 'defaults' for target in node.targets))
        values = {key.value: value for key, value in zip(defaults.keys, defaults.values)}
        self.assertIsNone(ast.literal_eval(values['day_pnl_usd']))
        self.assertIsNone(ast.literal_eval(values['profit_summary'])['today_usd'])
        self.assertIsNone(ast.literal_eval(values['profit_summary'])['today_pct'])


if __name__ == '__main__':
    unittest.main()
