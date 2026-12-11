"""Synthetic orders only; do not confuse broker type with exit intent."""
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from exit_trade_audit import audit_recent_exits


class ExitBrokerEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.now = datetime(2026, 1, 5, 16, tzinfo=timezone.utc)
        self.stamp = self.now.isoformat()

    def fill(self, identity, order, symbol='TEST'):
        return {'id': identity, 'order_id': order, 'activity_type': 'FILL',
                'side': 'sell', 'symbol': symbol, 'transaction_time': self.stamp}

    def order(self, identity, kind, symbol='TEST', side='sell', **extra):
        return {'id': identity, 'symbol': symbol, 'side': side,
                'type': kind, **extra}

    def audit(self, fills, orders, sales=None):
        return audit_recent_exits(self.root, fills, sales or {}, self.now, orders=orders)

    def test_exact_nested_stop_limit_market_and_missing_journal(self):
        orders = [self.order('entry', 'market', side='buy', legs=[
            self.order('s', 'stop'), self.order('t', 'limit')]),
            self.order('m', 'market')]
        fills = [self.fill('fs', 's'), self.fill('ft', 't'),
                 self.fill('fm', 'm'), self.fill('fx', 'missing')]
        sales = {'fs': {'gross_usd': -2.0}, 'ft': {'gross_usd': 3.0},
                 'fm': {'gross_usd': 0.0}}
        r = self.audit(fills, orders, sales)
        self.assertEqual(r.get('broker_order_type_matched_fills'), 3)
        self.assertEqual(r['broker_order_type_state'], 'PARTIAL')
        types = r['by_broker_order_type']['TEST']
        self.assertEqual(types['STOP'], {'fills': 1, 'gross_known': 1,
                                         'gross_usd': -2.0, 'wins': 0, 'losses': 1, 'flat': 0})
        self.assertEqual(types['LIMIT']['wins'], 1)
        self.assertEqual(types['MARKET']['flat'], 1)
        self.assertEqual(types['UNKNOWN']['gross_known'], 0)
        self.assertEqual(r['matched_exit_requests'], 0)
        self.assertFalse(r['order_authority'])

    def test_conflicting_identity_symbol_side_and_type_remain_unknown(self):
        orders = [self.order('x', 'stop'), self.order('x', 'market'),
                  self.order('x', 'stop'), self.order('y', 'stop', symbol='OTHER'),
                  self.order('z', 'stop', side='buy'),
                  self.order('w', 'stop', order_type='market'),
                  self.order('q', 'custom')]
        r = self.audit([self.fill('f'+x, x) for x in 'xyzwq'], orders)
        self.assertEqual(r.get('broker_order_type_matched_fills'), 0)
        self.assertEqual(r['by_broker_order_type']['TEST']['UNKNOWN']['fills'], 5)
        self.assertEqual(r['broker_order_type_state'], 'UNAVAILABLE')

    def test_exact_journal_reason_preserved_separately(self):
        with sqlite3.connect(self.root/'learning_v3.sqlite') as db:
            db.execute('CREATE TABLE decisions(symbol,ts,order_id,event_type,exit_reason,held_sec)')
            db.execute('CREATE INDEX idx_decisions_sym_ts ON decisions(symbol,ts)')
            db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?)',
                       ('TEST', self.stamp, 'm', 'EXIT_REQUEST', 'MAX_HOLD', 1801))
        r = self.audit([self.fill('f','m')], [self.order('m','market')],
                       {'f': {'gross_usd': -1}})
        self.assertEqual(r['by_symbol']['TEST']['MAX_HOLD']['hold_seconds_min'], 1801)
        self.assertEqual(r.get('broker_order_type_matched_fills'), 1)
        self.assertEqual(r['by_broker_order_type']['TEST']['MARKET']['gross_usd'], -1)
        self.assertEqual(r['matched_exit_requests'], 1)
        self.assertEqual(r['broker_order_type_state'], 'MATCHED_SAMPLE')

    def test_corrupt_journal_does_not_erase_broker_evidence(self):
        (self.root/'learning_v3.sqlite').write_text('not sqlite')
        r = self.audit([self.fill('f','s')], [self.order('s','stop_limit')])
        self.assertEqual(r.get('broker_order_type_matched_fills'), 1)
        self.assertEqual(r['by_broker_order_type']['TEST']['STOP_LIMIT']['fills'], 1)
        self.assertEqual(r['state'], 'UNAVAILABLE')

    def test_partial_fills_and_duplicates_count_once_per_fill(self):
        f = self.fill('f','s','BTC/USD')
        r = self.audit([f, dict(f), self.fill('g','s','BTCUSD')],
                       [self.order('s','trailing_stop',symbol='BTC/USD')])
        self.assertEqual(r['sampled_sell_fills'], 2)
        self.assertEqual(r.get('broker_order_type_matched_fills'), 2)
        self.assertEqual(r['by_broker_order_type']['BTCUSD']['TRAILING_STOP']['fills'],2)

    def test_order_scan_budget_fails_closed(self):
        r = self.audit([self.fill('f','s')],
                       [self.order('s','stop'), {'legs': [{}]*50000}])
        self.assertEqual(r.get('broker_order_type_matched_fills'), 0)
        self.assertEqual(r['by_broker_order_type']['TEST']['UNKNOWN']['fills'], 1)
        self.assertEqual(r['broker_order_type_state'], 'LIMIT_EXCEEDED')
