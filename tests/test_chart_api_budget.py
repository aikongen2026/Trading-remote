"""Optional chart fetches cannot wait in or overrun the trading request budget."""
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from alpaca_v49 import AlpacaEdgeV49, ApiBudget
from trading_bot import AlpacaRest


class ChartApiBudgetTests(unittest.TestCase):
    def test_concurrent_chart_admission_keeps_trading_reserve(self):
        budget = ApiBudget(30)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda _: budget.try_before('chart', reserve=10), range(40)))
        self.assertEqual(sum(results), 20)
        self.assertEqual(budget.summary()['calls_last_60s'], 20)
        self.assertEqual(budget.summary()['total_calls'], 20)
        self.assertEqual(budget.summary()['http_429_count'], 0)
        budget.before('position_protection')
        self.assertEqual(budget.summary()['calls_last_60s'], 21)

    def test_elapsed_window_recovers_without_manual_reset(self):
        budget = ApiBudget(30)
        with patch('alpaca_v49.time.time', return_value=100):
            for _ in range(20):
                self.assertTrue(budget.try_before())
            self.assertFalse(budget.try_before())
        with patch('alpaca_v49.time.time', return_value=160):
            self.assertTrue(budget.try_before())
            self.assertEqual(budget.summary()['calls_last_60s'], 1)

    def installed_client(self, budget):
        class FakeRest:
            def __init__(self):
                self._cooldowns = {}
                self.network = Mock(return_value={'ok': True})

            def _req(self, method, url, **kwargs):
                return self.network(method, url, **kwargs)

            def clock(self):
                return {}

        sidecar = AlpacaEdgeV49.__new__(AlpacaEdgeV49)
        sidecar._patches_installed = False
        sidecar.tb = SimpleNamespace(AlpacaRest=FakeRest)
        sidecar.budget = budget
        # Isolate unrelated recorder/news patches; exercise the real REST wrapper.
        with patch.dict(sys.modules, {'broker_history': None, 'state_storage': None, 'intelligence_engine': None}):
            sidecar.install_patches()
        return FakeRest()

    def test_chart_wrapper_refuses_full_budget_without_wait_or_network(self):
        budget = ApiBudget(30)
        budget.calls.extend([time.time()] * 20)
        client = self.installed_client(budget)
        client._chart_budget_reserve = 10
        with patch.object(budget, 'before', side_effect=AssertionError('must not wait')):
            with self.assertRaisesRegex(RuntimeError, '^chart_api_budget$'):
                client._req('GET', 'https://data.alpaca.markets/v2/stocks/bars')
        client.network.assert_not_called()
        self.assertEqual(len(budget.calls), 20)

    def test_chart_call_is_counted_once_and_normal_client_keeps_existing_behavior(self):
        budget = ApiBudget(30)
        chart = self.installed_client(budget)
        chart._chart_budget_reserve = 10
        chart._req('GET', 'https://data.alpaca.markets/v2/stocks/bars')
        self.assertEqual(budget.summary()['calls_last_60s'], 1)
        ordinary = type(chart)()
        with patch.object(budget, 'before', wraps=budget.before) as before:
            ordinary._req('GET', 'https://paper-api.alpaca.markets/v2/positions')
        before.assert_called_once()
        self.assertEqual(budget.summary()['calls_last_60s'], 2)

    def test_real_transport_does_not_retry_optional_chart_on_network_failure(self):
        cfg = SimpleNamespace(paper=True, trading_base='https://paper-api.alpaca.markets', key='fixture', secret='fixture')
        client = AlpacaRest(cfg)
        self.addCleanup(client.s.close)
        client.s.request = Mock(side_effect=requests.ConnectionError('synthetic offline transport'))
        client._chart_budget_reserve = 10
        with patch('trading_bot.time.sleep') as sleep:
            with self.assertRaises(requests.ConnectionError):
                client._req('GET', 'https://data.alpaca.markets/v2/stocks/bars')
        self.assertEqual(client.s.request.call_count, 1)
        sleep.assert_not_called()
        del client._chart_budget_reserve
        client.s.request.reset_mock()
        with patch('trading_bot.time.sleep'):
            with self.assertRaises(requests.ConnectionError):
                client._req('GET', 'https://data.alpaca.markets/v2/stocks/bars')
        self.assertEqual(client.s.request.call_count, 3)


if __name__ == '__main__':
    unittest.main()
