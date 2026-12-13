import json
import tempfile
import unittest
from datetime import UTC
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


class FillFeeSummaryTests(unittest.TestCase):
    def test_fees_per_symbol_with_order_types(self):
        import sqlite3
        from datetime import datetime
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(Path(d) / 'broker_history.sqlite')
            db.execute('CREATE TABLE orders(id TEXT PRIMARY KEY,payload TEXT)')
            db.execute('CREATE TABLE activities(id TEXT PRIMARY KEY,payload TEXT)')
            db.execute('INSERT INTO orders VALUES(?,?)', ('o1', json.dumps({'id': 'o1', 'type': 'limit'})))
            db.execute('INSERT INTO orders VALUES(?,?)', ('o2', json.dumps({'id': 'o2', 'type': 'market'})))
            rows = [
                {'activity_type': 'FILL', 'symbol': 'BTC/USD', 'qty': '0.1', 'price': '50000', 'order_id': 'o1',
                 'transaction_time': '2026-12-12T10:00:00Z'},
                {'activity_type': 'FILL', 'symbol': 'BTC/USD', 'qty': '0.1', 'price': '50000', 'order_id': 'o2',
                 'transaction_time': '2026-12-12T11:00:00Z'},
                {'activity_type': 'CFEE', 'symbol': 'BTC/USD', 'qty': '-0.0002', 'price': '50000',
                 'date': '2026-12-12'},
                {'activity_type': 'FILL', 'symbol': 'AAPL', 'qty': '1', 'price': '100', 'order_id': 'x',
                 'transaction_time': '2026-11-01T10:00:00Z'},
            ]
            for i, r in enumerate(rows):
                db.execute('INSERT INTO activities VALUES(?,?)', (str(i), json.dumps(r)))
            db.commit()
            db.close()
            now = datetime(2026, 12, 13, 12, tzinfo=UTC).timestamp()
            out = ss.fill_fee_summary(d, now)
        btc = out['symbols']['BTCUSD']
        self.assertEqual((btc['fills'], btc['limit_fills'], btc['market_fills']), (2, 1, 1))
        self.assertEqual(btc['notional_usd'], 10000.0)
        self.assertEqual(btc['fee_usd'], 10.0)
        self.assertEqual(btc['fee_bps'], 10.0)
        self.assertNotIn('AAPL', out['symbols'])  # outside the 7-day window

    def test_symbol_less_crypto_fee_is_attributed(self):
        import sqlite3
        from datetime import datetime
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(Path(d) / 'broker_history.sqlite')
            db.execute('CREATE TABLE orders(id TEXT PRIMARY KEY,payload TEXT)')
            db.execute('CREATE TABLE activities(id TEXT PRIMARY KEY,payload TEXT)')
            rows = [
                {'activity_type': 'FILL', 'symbol': 'ETH/USD', 'qty': '1', 'price': '3000',
                 'transaction_time': '2026-12-12T10:00:00Z'},
                {'activity_type': 'CFEE', 'net_amount': '-0.25', 'date': '2026-12-12'},
                {'activity_type': 'FILL', 'symbol': 'BTC/USD', 'qty': '0.01', 'price': '50000',
                 'transaction_time': '2026-12-11T10:00:00Z'},
                {'activity_type': 'FILL', 'symbol': 'SOL/USD', 'qty': '1', 'price': '200',
                 'transaction_time': '2026-12-11T11:00:00Z'},
                {'activity_type': 'CFEE', 'net_amount': '-0.11', 'date': '2026-12-11'},
            ]
            for i, r in enumerate(rows):
                db.execute('INSERT INTO activities VALUES(?,?)', (str(i), json.dumps(r)))
            db.commit()
            db.close()
            out = ss.fill_fee_summary(d, datetime(2026, 12, 13, 12, tzinfo=UTC).timestamp())
        self.assertNotIn('?', out['symbols'])
        self.assertEqual(out['symbols']['ETHUSD']['fee_usd'], 0.25)
        self.assertEqual(out['symbols']['CRYPTO_UNATTRIBUTED']['fee_usd'], 0.11)
        self.assertEqual(out['total_fee_usd'], 0.36)

    def test_missing_archive(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(ss.fill_fee_summary(d)['state'], 'NO_ARCHIVE')


class TrendWeeklyTests(unittest.TestCase):
    def test_once_per_week_on_monday_evening(self):
        from datetime import datetime
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'trend_shadow.json').write_text(json.dumps({'history': [
                {'stock_day': '2026-12-11', 'stock_nav': 1.0, 'etf_nav': 1.0, 'crypto_nav': 1.0, 'spy_hold_nav': 1.0},
                {'stock_day': '2026-12-14', 'stock_nav': 1.01, 'etf_nav': 1.005, 'crypto_nav': 0.99,
                 'spy_hold_nav': 1.02, 'stock_regime': 'RISK_OFF'}]}))
            (root / 'stock_trend_paper.json').write_text(json.dumps({
                'budget_usd': 20000, 'owned': ['GLD'], 'history': [{'event': 'DECISION', 'pnl': -100.0}]}))
            sunday = datetime(2026, 12, 13, 23, tzinfo=UTC).timestamp()
            monday_noon = datetime(2026, 12, 14, 12, tzinfo=UTC).timestamp()
            monday_night = datetime(2026, 12, 14, 22, 30, tzinfo=UTC).timestamp()
            self.assertIsNone(ss.weekly_line(d, sunday))
            self.assertIsNone(ss.weekly_line(d, monday_noon))
            line = ss.weekly_line(d, monday_night)
            self.assertTrue(line.startswith('TREND_WEEKLY_REPORT '))
            data = json.loads(line.split(' ', 1)[1])
            self.assertEqual(data['week'], '2026-W51')
            self.assertEqual(data['shadow']['spy_hold_pct'], 2.0)
            self.assertEqual(data['shadow']['etf_trend_pct'], 0.5)
            self.assertEqual(data['stock_trend_paper']['pnl_pct_of_budget'], -0.5)
            self.assertIsNone(data['crypto_trend_paper'])
            self.assertIsNone(ss.weekly_line(d, monday_night + 60))


if __name__ == '__main__':
    unittest.main()
