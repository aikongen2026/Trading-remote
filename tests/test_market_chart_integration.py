"""Real dashboard wiring and authentication; synthetic data, no broker calls."""
import unittest
from unittest.mock import Mock, patch

import control_server as cs


class MarketChartIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = cs.app.test_client()
        self.service = cs.app.extensions['market_chart']

    def login(self):
        with self.client.session_transaction() as session:
            session['auth'] = True

    def test_account_chart_requires_existing_dashboard_session(self):
        with patch.object(cs, 'AUTH_REQUIRED', True), patch.object(self.service, 'get') as get:
            response = self.client.get('/api/market-chart?symbol=SPY&interval=5m')
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json['error'], 'login_required')
        get.assert_not_called()

    def test_head_and_mutating_methods_do_no_collection(self):
        self.login()
        with patch.object(self.service, 'get') as get:
            for method in ('head', 'post', 'put', 'delete'):
                response = getattr(self.client, method)('/api/market-chart?symbol=SPY')
                self.assertEqual(response.status_code, 405)
        get.assert_not_called()

    def test_authenticated_get_uses_shared_service_and_private_cache(self):
        self.login()
        payload = {'ok': True, 'paper': True, 'symbol': 'SPY', 'candles': [], 'markers': []}
        with patch.object(self.service, 'get', return_value=(payload, 200)) as get:
            response = self.client.get('/api/market-chart?symbol=SPY&interval=5m')
        get.assert_called_once_with('SPY', '5m')
        self.assertEqual(response.json, payload)
        self.assertIn('private', response.headers['Cache-Control'])
        self.assertIn('ETag', response.headers)

    def test_production_factory_is_lazy_and_uses_existing_paper_client(self):
        cfg, api = object(), object()
        with patch('trading_bot.load_cfg', return_value=cfg), patch('trading_bot.AlpacaRest', return_value=api) as constructor:
            self.assertIs(self.service.api_factory(), api)
        constructor.assert_called_once_with(cfg)

    def test_live_budget_callback_is_resolved_after_cloud_initialization(self):
        summary = {'calls_last_60s': 3, 'soft_limit_per_min': 175}
        provider = Mock(return_value=summary)
        with patch.dict(cs.app.extensions, {'market_chart_api_budget': provider}):
            self.assertEqual(self.service.api_budget_provider(), summary)
        provider.assert_called_once_with()

    def test_real_dashboard_contains_overlay_and_local_scripts_once(self):
        self.login()
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertEqual(html.count('id="mtOverlay"'), 1)
        self.assertEqual(html.count('src="/static/market-terminal.js'), 1)
        self.assertEqual(html.count('src="/static/market-screener.js'), 1)
        self.assertIn('onclick="openMarketTerminal()"', html)
        self.assertIn('window.TradingMarketTerminal.updateStatus(s)', html)
        self.assertNotIn('{{ build_id }}', html)
        # The large renderer is lazy-loaded, not downloaded on each dashboard load.
        self.assertNotIn('<script src="/static/vendor/lightweight-charts', html)


if __name__ == '__main__':
    unittest.main()
