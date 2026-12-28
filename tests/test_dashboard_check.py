import json
import tempfile
import unittest
from pathlib import Path

from dashboard_check import dashboard_avvik, dashboard_merknader, dashboard_merknader


def write(root, name, data):
    (Path(root) / name).write_text(json.dumps(data), encoding='utf-8')


class DashboardCheckTests(unittest.TestCase):
    def test_ok_and_deviations(self):
        with tempfile.TemporaryDirectory() as d:
            sym = {'AAA': {'pos_qty': 1}, 'BBB': {'pos_qty': 0}}
            ok = {'positions_status': 'OK', 'reconciliation_state': 'OK', 'open_positions_count': 1, 'open_unverified_rows': 0}
            write(d, 'status.json', {'symbols': sym, 'symbol_pnl': ok})
            self.assertEqual(dashboard_avvik(d, account_positions=1), [])
            write(d, 'status.json', {'symbols': sym, 'symbol_pnl': {**ok, 'positions_status': 'STALE', 'open_positions_count': 2}})
            text = ' '.join(dashboard_avvik(d, account_positions=11))
            self.assertIn('uavklart', text)
            self.assertIn('avviker', text)

    def test_missing_basis_only_is_note_not_deviation(self):
        with tempfile.TemporaryDirectory() as d:
            pnl = {'positions_status': 'OK', 'reconciliation_state': 'INCOMPLETE', 'open_positions_count': 1,
                   'open_unverified_rows': 0, 'incomplete_rows': 1, 'report_incomplete_rows': 1,
                   'incomplete_reasons': {'AEP': 'MISSING_OPENING_COST_BASIS'}}
            write(d, 'status.json', {'symbol_pnl': pnl})
            self.assertEqual(dashboard_avvik(d, account_positions=1), [])
            self.assertIn('AEP', ' '.join(dashboard_merknader(d)))
            for bad in ({'incomplete_reasons': {'AEP': 'INVALID_FILL'}},
                        {'incomplete_reasons': {'AEP': 'MISSING_OPENING_COST_BASIS'}, 'report_incomplete_rows': 2},
                        {'incomplete_reasons': {}}, {'reason': 'X'}):
                write(d, 'status.json', {'symbol_pnl': {**pnl, **bad}})
                self.assertTrue(any('uavklart' in x for x in dashboard_avvik(d, account_positions=1)), bad)
                self.assertEqual(dashboard_merknader(d), [])

    def test_flat_shadow_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, 'status.json', {'symbols': {}, 'symbol_pnl': {'positions_status': 'OK', 'open_positions_count': 0}})
            write(d, 'trend_shadow.json', {'history': [{'stock_nav': 1.0}] * 10, 'stock_regime': 'RISK_ON'})
            write(d, 'stock_trend_paper.json', {'owned': ['AAA']})
            self.assertTrue(any('flat' in x for x in dashboard_avvik(d)))
            write(d, 'trend_shadow.json', {'history': [{'stock_nav': 1.0}] * 10, 'stock_regime': 'RISK_OFF'})
            self.assertFalse(any('flat' in x for x in dashboard_avvik(d)))

    def test_pause_and_disarm_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            write(d, 'status.json', {'symbol_pnl': {'positions_status': 'OK', 'open_positions_count': 0}})
            write(d, 'control.json', {'armed': False, 'paused': True})
            text = ' '.join(dashboard_avvik(d, account_positions=0))
            self.assertIn('PAUSET', text)
            self.assertIn('ikke armert', text)
            write(d, 'control.json', {'armed': True, 'paused': False})
            self.assertEqual(dashboard_avvik(d, account_positions=0), [])


if __name__ == '__main__':
    unittest.main()
