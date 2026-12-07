"""Provider quota scopes and physical transport attempts; offline only."""
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
import requests

from alpaca_v49 import EndpointBudgets
from trading_bot import AlpacaRest, AlpacaApiError

TRADE='https://paper-api.alpaca.markets/v2/positions'
DATA='https://data.alpaca.markets/v2/stocks/snapshots'

class EndpointBudgetTests(unittest.TestCase):
    def test_busy_trading_quota_does_not_starve_market_reads(self):
        budget=EndpointBudgets(30)
        for _ in range(30):
            budget.before(TRADE)
        self.assertFalse(budget.try_before(TRADE,reserve=10))
        for _ in range(20):
            self.assertTrue(budget.try_before(DATA,reserve=10))
        self.assertFalse(budget.try_before(DATA,reserve=10))
        self.assertEqual(budget.summary_for(DATA)['calls_last_60s'],20)
        self.assertEqual(budget.summary_for(TRADE)['calls_last_60s'],30)
        self.assertEqual(budget.summary()['calls_last_60s'],30)
        self.assertEqual(budget.summary()['total_calls_last_60s'],50)
        self.assertEqual(budget.summary()['total_calls'],50)

    def test_only_exact_https_data_origin_uses_data_quota(self):
        budget=EndpointBudgets(30)
        for url in ('https://data.alpaca.markets.evil.invalid/v2/stocks',
                    'http://data.alpaca.markets/v2/stocks',
                    'https://user@data.alpaca.markets/v2/stocks',
                    'https://data.alpaca.markets:8443/v2/stocks',
                    'unknown','/v3/clock'):
            budget.before(url)
        budget.before(DATA)
        self.assertEqual(budget.summary_for(TRADE)['calls_last_60s'],6)
        self.assertEqual(budget.summary_for(DATA)['calls_last_60s'],1)

    def test_default_and_custom_ceilings_and_scoped_429(self):
        budget=EndpointBudgets(9999)
        self.assertEqual(budget.summary_for(DATA)['soft_limit_per_min'],175)
        self.assertEqual(budget.summary_for(TRADE)['soft_limit_per_min'],175)
        budget.note_429(DATA)
        self.assertEqual(budget.summary_for(DATA)['http_429_count'],1)
        self.assertEqual(budget.summary_for(TRADE)['http_429_count'],0)
        self.assertEqual(budget.summary()['http_429_count'],1)
        self.assertEqual(EndpointBudgets(60).summary_for(DATA)['soft_limit_per_min'],60)

    def client(self):
        client=AlpacaRest(SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets',
                                         key='fixture',secret='fixture'))
        self.addCleanup(client.s.close)
        client._api_budget=EndpointBudgets(30)
        return client

    def test_every_get_retry_is_reserved_but_mutation_is_not_retried(self):
        client=self.client()
        client.s.request=Mock(side_effect=requests.ConnectionError('offline fixture'))
        with patch('trading_bot.time.sleep'):
            with self.assertRaises(requests.ConnectionError):
                client._req('GET',DATA)
        self.assertEqual(client.s.request.call_count,3)
        self.assertEqual(client._api_budget.summary_for(DATA)['calls_last_60s'],3)
        client.s.request.reset_mock()
        with self.assertRaises(requests.ConnectionError):
            client._req('POST','https://paper-api.alpaca.markets/v2/orders',json_body={})
        self.assertEqual(client.s.request.call_count,1)
        self.assertEqual(client._api_budget.summary_for(TRADE)['calls_last_60s'],1)

    def test_optional_request_reserve_denial_never_reaches_transport(self):
        client=self.client()
        for _ in range(20):
            client._api_budget.before(DATA)
        client._chart_budget_reserve=10
        client.s.request=Mock(side_effect=AssertionError('no transport'))
        with self.assertRaisesRegex(RuntimeError,'^chart_api_budget$'):
            client._req('GET',DATA)
        client.s.request.assert_not_called()
        self.assertEqual(client._api_budget.summary_for(DATA)['calls_last_60s'],20)
        self.assertEqual(client._api_budget.summary_for(TRADE)['calls_last_60s'],0)

    def test_429_counts_once_and_local_circuit_refusal_consumes_no_quota(self):
        client=self.client()
        client.s.request=Mock(return_value=Mock(status_code=429,headers={'Retry-After':'60'}))
        for _ in range(2):
            with self.assertRaises(AlpacaApiError):
                client._req('GET',DATA)
        client.s.request.assert_called_once()
        self.assertEqual(client._api_budget.summary_for(DATA)['calls_last_60s'],1)
        self.assertEqual(client._api_budget.summary_for(DATA)['http_429_count'],1)
        self.assertEqual(client._api_budget.summary_for(TRADE)['http_429_count'],0)


if __name__=='__main__':
    unittest.main()
