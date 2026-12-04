import tempfile
import unittest
from unittest.mock import Mock,patch
from execution_guard import ExecutionGuard, OPEN_STATUSES, _known_rejection
from trading_bot import AlpacaRest, AlpacaApiError

BASE=1800000000.

class ExitReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.guard=ExecutionGuard(self.temp.name)
        self.api=Mock()
        self.api.submit_order.side_effect=TimeoutError('unknown')

    def tick(self,at,orders=None):
        with patch('execution_guard.time.time',return_value=at):
            return self.guard.advance_exit(self.api,orders or [],market='CRYPTO',
                symbol='BTC/USD',position_qty=.01,reason='STOP_LOSS')

    def test_loop_ticks_do_not_count_as_broker_absence(self):
        self.assertEqual(self.tick(BASE),'EXIT_SUBMIT_UNKNOWN')
        self.api.get_order_by_client_order_id.return_value=None
        self.assertEqual(self.tick(BASE+61),'EXIT_RECONCILING')
        for i in range(1,10):
            self.assertEqual(self.tick(BASE+61+i/10),'EXIT_RECONCILING')
        self.assertEqual(self.api.get_order_by_client_order_id.call_count,1)
        self.assertEqual(self.guard.get_exit('CRYPTO','BTC/USD')['verified_absence_count'],1)
        self.assertEqual(self.tick(BASE+71),'EXIT_RECONCILING')
        self.assertEqual(self.tick(BASE+81),'EXIT_RETRY_READY')
        self.assertEqual(self.api.submit_order.call_count,1)

    def test_failure_resets_absence_and_old_count_cannot_trigger_retry(self):
        self.tick(BASE)
        row=self.guard.get_exit('CRYPTO','BTC/USD')
        row['not_found_checks']=999
        self.guard._set_exit('CRYPTO','BTC/USD',row)
        self.api.get_order_by_client_order_id.return_value=None
        self.tick(BASE+61)
        self.api.get_order_by_client_order_id.side_effect=TimeoutError()
        self.assertEqual(self.tick(BASE+71),'EXIT_RECONCILING')
        self.assertEqual(row['verified_absence_count'],0)
        self.api.get_order_by_client_order_id.side_effect=None
        self.assertEqual(self.tick(BASE+81),'EXIT_RECONCILING')
        self.assertEqual(self.api.submit_order.call_count,1)

    def test_restart_and_partial_or_unresolved_states_do_not_resubmit(self):
        self.tick(BASE)
        self.guard=ExecutionGuard(self.temp.name)
        cid=self.guard.get_exit('CRYPTO','BTC/USD')['client_order_id']
        for i,status in enumerate(('partially_filled','pending_cancel','stopped','suspended','calculated','done_for_day','pending_review')):
            order={'id':'ord','client_order_id':cid,'symbol':'BTC/USD','side':'sell','status':status}
            self.assertEqual(self.tick(BASE+61+i*10,[order]),'EXIT_PENDING')
        self.assertEqual(self.api.submit_order.call_count,1)

    def test_missing_lookup_id_and_malformed_reply_do_not_count(self):
        self.tick(BASE)
        self.api.get_order_by_client_order_id.return_value={'id':'unrelated','client_order_id':'wrong'}
        for i in range(5):
            self.assertEqual(self.tick(BASE+61+i*10),'EXIT_RECONCILING')
        self.assertEqual(self.api.submit_order.call_count,1)

    def test_other_pending_sell_blocks_retry(self):
        self.tick(BASE)
        self.api.get_order_by_client_order_id.return_value=None
        self.tick(BASE+61);self.tick(BASE+71)
        self.assertEqual(self.tick(BASE+81),'EXIT_RETRY_READY')
        order={'id':'protection','client_order_id':'other','symbol':'BTC/USD','side':'sell','type':'limit','status':'pending_cancel'}
        self.assertEqual(self.tick(BASE+82,[order]),'EXIT_WAIT_OPEN_SELL')
        self.assertEqual(self.api.submit_order.call_count,1)

    def test_real_client_absence_requires_404_and_matching_identifier(self):
        client=object.__new__(AlpacaRest)
        client.cfg=Mock(trading_base='https://paper-api.alpaca.markets')
        client._req=Mock(side_effect=AlpacaApiError(404,'not found'))
        self.assertIsNone(client.get_order_by_client_order_id('cid'))
        for code in (429,500,403):
            client._req.side_effect=AlpacaApiError(code,'failed')
            with self.assertRaises(AlpacaApiError):
                client.get_order_by_client_order_id('cid')
        client._req.side_effect=None
        for result in (None,{},[],{'id':'other','client_order_id':'wrong'}):
            client._req.return_value=result
            with self.assertRaises(ValueError):
                client.get_order_by_client_order_id('cid')
        client._req.return_value={'id':'ok','client_order_id':'cid'}
        self.assertEqual(client.get_order_by_client_order_id('cid')['id'],'ok')

    def test_unknown_duplicate_rejection_not_definitive(self):
        self.assertTrue(_known_rejection(AlpacaApiError(422,'invalid price')))
        self.assertFalse(_known_rejection(AlpacaApiError(422,'client_order_id already exists')))
        self.assertFalse(_known_rejection(TimeoutError('text 422')))
