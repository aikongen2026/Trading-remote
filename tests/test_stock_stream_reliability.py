import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import websocket
from intelligence_engine import IntelligenceEngine


def packet(**message):
    return json.dumps([message])


AUTH = packet(T='success', msg='authenticated')
ACK = packet(T='subscription', quotes=['AAPL', 'MSFT'], bars=['AAPL', 'MSFT'])
QUOTE = {'T': 'q', 'S': 'AAPL', 'bp': 100, 'ap': 101, 't': '2026-12-08T20:00:00Z'}


class StockStreamReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.engine = IntelligenceEngine.__new__(IntelligenceEngine)
        self.engine.cfg = SimpleNamespace(stock_feed='iex', key='test-key', secret='test-secret')
        self.engine.stock_stream_symbols = ['AAPL', 'MSFT']
        self.engine.source_health = {'stock_stream': 'STARTING'}
        self.engine._stop = threading.Event()
        self.engine._consume_stream_message = Mock()
        self.engine._stock_stream_quotes_on = lambda: True  # these tests cover the quotes-on subscription
        self.socket = Mock()

    def run_stream(self, messages):
        states = []
        def receive():
            states.append(self.engine.source_health['stock_stream'])
            item = next(messages)
            if isinstance(item, BaseException):
                raise item
            return item
        self.socket.recv.side_effect = receive
        with patch('intelligence_engine.websocket.create_connection', return_value=self.socket) as create, \
             patch.object(self.engine._stop, 'wait', side_effect=lambda _: self.engine._stop.set()):
            self.engine._stock_stream_loop()
        create.assert_called_once()
        self.socket.close.assert_called_once()
        return states

    def test_idle_timeout_keeps_subscription_and_reads_next_quote(self):
        states = self.run_stream(iter([AUTH, ACK, websocket.WebSocketTimeoutException(),
                                       packet(**QUOTE), '']))
        self.socket.ping.assert_called_once()
        self.engine._consume_stream_message.assert_called_once_with(QUOTE, 'STOCK', feed='iex')
        self.assertIn('CONNECTED:2:IEX', states)

    def test_auth_rejection_never_subscribes_or_reports_connected(self):
        states = self.run_stream(iter([packet(T='error', code=402, msg='private provider text'),
                                       AUTH, ACK, '']))
        self.socket.send.assert_not_called()
        self.assertFalse(any(s.startswith('CONNECTED') for s in states))
        self.assertEqual(self.engine.source_health['stock_stream'], 'ERR:PermissionError:402')

    def test_no_subscription_ack_never_reports_connected(self):
        states = self.run_stream(iter([AUTH, packet(T='success', msg='other'),
                                       packet(T='success', msg='other'), packet(T='success', msg='other')]))
        self.assertFalse(any(s.startswith('CONNECTED') for s in states))
        self.assertEqual(self.engine.source_health['stock_stream'], 'ERR:RuntimeError')

    def test_partial_subscription_is_not_full_coverage(self):
        states = self.run_stream(iter([AUTH, packet(T='subscription', quotes=['AAPL'], bars=['AAPL', 'MSFT']), '']))
        self.assertIn('DEGRADED:PARTIAL_SUBSCRIPTION:1/2:2/2:IEX', states)
        self.assertFalse(any(s.startswith('CONNECTED') for s in states))

    def test_server_error_after_ack_is_visible_and_not_consumed(self):
        self.run_stream(iter([AUTH, ACK, packet(T='error', code=407, msg='private provider text'), '']))
        self.assertEqual(self.engine.source_health['stock_stream'], 'ERR:RuntimeError:407')
        self.engine._consume_stream_message.assert_not_called()


if __name__ == '__main__':
    unittest.main()
