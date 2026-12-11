"""Offline audit attribution regressions; no change to exit execution."""
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock
from datetime import datetime, timedelta, timezone

from execution_guard import ExecutionGuard
from runtime_audit import RuntimeAudit, supervise_stocks


class ExitIntentEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.guard = ExecutionGuard(self.tmp.name)
        self.audit = RuntimeAudit(self.tmp.name)
        self.api = Mock()
        self.api.submit_order.return_value = {'id': 'exit-order', 'status': 'accepted'}
        self.now = datetime(2026, 1, 5, 16, tzinfo=timezone.utc)
        self.entry = {
            'id': 'entry-order', 'client_order_id': 'tbe-test',
            'symbol': 'TEST', 'side': 'buy', 'status': 'filled',
            'filled_qty': '1',
            'filled_at': (self.now - timedelta(seconds=60)).isoformat(),
            'legs': [{'id': 'stop-order', 'symbol': 'TEST', 'side': 'sell',
                      'type': 'stop', 'stop_price': '99',
                      'status': 'new', 'filled_qty': '0'}],
        }
        self.positions = [{'symbol': 'TEST', 'qty': '1',
                           'avg_entry_price': '100', 'asset_class': 'us_equity'}]
        self.control = {'armed': True, 'kill': False, 'test_mode': False,
                        'broker_bracket_enabled': True, 'max_hold_sec': 1800}
        self.clock = {'is_open': True, 'next_close':
                      (self.now + timedelta(hours=3)).isoformat()}

    def complete(self):
        self.entry['legs'][0]['status'] = 'canceled'
        result = supervise_stocks(self.api, self.positions, [self.entry], {},
                                  self.guard, self.control, self.clock,
                                  self.audit, now=self.now.timestamp())
        self.assertEqual(result['actions']['TEST']['action'], 'EXIT_SUBMITTED')
        self.api.submit_order.assert_called_once()
        with sqlite3.connect(self.audit.path) as db:
            rows = db.execute("SELECT payload FROM events WHERE kind='RISK_EXIT'").fetchall()
        self.assertEqual(len(rows), 1)
        event = json.loads(rows[0][0])
        self.assertEqual(event['order_id'], 'exit-order')
        return event, result['actions']['TEST']

    def test_pending_intent_retained_when_its_stop_is_cancelled(self):
        action = self.guard.advance_exit(self.api, [self.entry], market='STOCK',
                                         symbol='TEST', position_qty=1.,
                                         reason='TRAILING_STOP', regular_market_open=True)
        self.assertEqual(action, 'EXIT_CANCEL_PROTECTION')
        self.api.cancel_order.assert_called_once_with('stop-order')
        event, result = self.complete()
        self.assertEqual(result['reason'], 'MISSING_PROTECTION')
        self.assertEqual(event['reason'], 'MISSING_PROTECTION')
        self.assertEqual(event.get('initial_exit_intent_reason'), 'TRAILING_STOP')
        self.assertEqual(event.get('latest_exit_intent_reason'), 'MISSING_PROTECTION')
        self.assertIs(event.get('exit_intent_preexisting'), True)
        self.assertIs(event.get('exit_intent_adopted'), False)

    def test_genuine_missing_protection_preserves_original_risk_reason(self):
        event, result = self.complete()
        self.assertEqual(result['reason'], 'MISSING_PROTECTION')
        self.assertEqual(event['reason'], 'MISSING_PROTECTION')
        self.assertEqual(event.get('initial_exit_intent_reason'), 'MISSING_PROTECTION')
        self.assertEqual(event.get('latest_exit_intent_reason'), 'MISSING_PROTECTION')
        self.assertIs(event.get('exit_intent_preexisting'), False)
        self.assertIs(event.get('exit_intent_adopted'), False)

    def test_max_hold_remains_independent_risk_exit(self):
        self.entry['filled_at'] = (self.now - timedelta(seconds=1900)).isoformat()
        event, result = self.complete()
        self.assertEqual(result['reason'], 'MAX_HOLD')
        self.assertEqual(event['reason'], 'MAX_HOLD')
        self.assertEqual(event.get('initial_exit_intent_reason'), 'MAX_HOLD')
        self.assertEqual(event.get('latest_exit_intent_reason'), 'MAX_HOLD')
        self.assertIs(event.get('exit_intent_preexisting'), False)

    def test_pending_intent_without_additional_supervisory_reason(self):
        self.guard.start_exit('STOCK', 'TEST', 1., 'INTELLIGENCE_EXIT')
        self.control['broker_bracket_enabled'] = False
        event, result = self.complete()
        self.assertEqual(result['reason'], '')
        self.assertEqual(event['reason'], '')
        self.assertEqual(event.get('initial_exit_intent_reason'), 'INTELLIGENCE_EXIT')
        self.assertEqual(event.get('latest_exit_intent_reason'), 'INTELLIGENCE_EXIT')
        self.assertIs(event.get('exit_intent_preexisting'), True)

    def test_adopted_order_does_not_acquire_invented_original_intent(self):
        self.entry['legs'][0]['status'] = 'canceled'
        adopted = {'id': 'adopted-order', 'client_order_id': 'tbx-test',
                   'symbol': 'TEST', 'side': 'sell', 'type': 'market',
                   'status': 'accepted', 'filled_qty': '0'}
        orders = [self.entry, adopted]
        result = supervise_stocks(self.api, self.positions, orders, {},
                                  self.guard, self.control, self.clock,
                                  self.audit, now=self.now.timestamp())
        self.assertEqual(result['actions']['TEST']['action'], 'EXIT_PENDING')
        self.api.submit_order.assert_not_called()
        adopted['status'] = 'rejected'
        result = supervise_stocks(self.api, self.positions, orders, {},
                                  self.guard, self.control, self.clock,
                                  self.audit, now=self.now.timestamp())
        self.assertEqual(result['actions']['TEST']['action'], 'EXIT_RETRY_READY')
        self.api.submit_order.assert_not_called()
        with sqlite3.connect(self.audit.path) as db:
            rows = db.execute("SELECT payload FROM events WHERE kind='RISK_EXIT'").fetchall()
        self.assertEqual(len(rows), 1)
        event = json.loads(rows[0][0])
        self.assertEqual(event['order_id'], 'adopted-order')
        self.assertIs(event['exit_intent_adopted'], True)
        self.assertIs(event['exit_intent_preexisting'], True)
        self.assertIsNone(event['initial_exit_intent_reason'])
        self.assertEqual(event['first_local_exit_intent_reason'], 'MISSING_PROTECTION')
        self.assertEqual(event['exit_intent_origin'], 'ADOPTED_UNKNOWN')
        self.assertEqual(event['latest_exit_intent_reason'], 'MISSING_PROTECTION')
