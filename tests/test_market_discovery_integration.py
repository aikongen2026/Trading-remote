"""Discovery must broaden analysis without adopting manual exposure or orders."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import control_server as cs
from alpaca_v49 import CorporateActionGuard
from market_discovery_integration import expand_stock_universe, owned_stock_exposure, reconcile_discovery_exposure
from trading_bot import BarsCache


STAMP = '2026-12-02T18:30:00+00:00'


def position(symbol='GE', qty=2):
    return {'symbol': symbol, 'qty': str(qty), 'asset_class': 'us_equity', 'avg_entry_price': '100'}


def order(symbol='GE', qty=2, client='tbe-s-fixture', status='filled'):
    return {'id': symbol + client, 'symbol': symbol, 'side': 'buy', 'qty': str(qty),
            'filled_qty': str(qty) if status == 'filled' else '0', 'filled_at': STAMP if status == 'filled' else None,
            'status': status, 'client_order_id': client}


class DiscoveryUniverseTests(unittest.TestCase):
    def test_additional_analysis_is_bounded_and_never_mutates_core(self):
        core = ['SPY', 'XLP']
        provider = SimpleNamespace(selected_symbols=Mock(return_value=['EX' + str(i) for i in range(1000)]))
        symbols, meta = expand_stock_universe(core, provider, paper=True, enabled=True)
        self.assertEqual(core, ['SPY', 'XLP'])
        self.assertEqual(len(symbols), 27)
        self.assertEqual(len(meta['discovery_symbols']), 25)
        self.assertEqual(meta['core_stock_symbols'], core)

    def test_roster_rotation_retains_bot_position_and_pending_entry(self):
        provider = SimpleNamespace(selected_symbols=Mock(return_value=['NEE']))
        symbols, meta = expand_stock_universe(['SPY'], provider, paper=True, enabled=True,
            positions=[position('GE')], orders=[order('GE'), order('F', status='accepted')])
        self.assertEqual(set(symbols), {'SPY', 'GE', 'F', 'NEE'})
        self.assertEqual(set(meta['retained_position_symbols']), {'GE', 'F'})

    def test_manual_long_short_and_open_order_are_never_adopted(self):
        provider = SimpleNamespace(selected_symbols=Mock(return_value=['GE', 'F', 'NEE', 'DE']))
        symbols, _ = expand_stock_universe(['SPY'], provider, paper=True, enabled=True,
            positions=[position('GE'), position('F', -2)], orders=[order('NEE', client='manual', status='accepted')])
        self.assertEqual(symbols, ['SPY', 'DE'])

    def test_pending_bot_order_cannot_claim_manual_or_mixed_position(self):
        for qty, fills in ((2, []), (3, [order('GE', qty=2)]), (-2, [])):
            owned, foreign = owned_stock_exposure([position('GE', qty)], fills + [order('GE', status='accepted')], {})
            self.assertNotIn('GE', owned)
            self.assertIn('GE', foreign)

    def test_saved_bot_fill_survives_truncated_order_history(self):
        plan = {'STOCK:GE': {'entry_filled_at': STAMP, 'confirmed_qty': 2, 'entry_client_order_id': 'tbe-s-fixture'}}
        owned, foreign = owned_stock_exposure([position()], [], plan)
        self.assertEqual(owned, {'GE'})
        self.assertFalse(foreign)
        plan['STOCK:GE']['entry_client_order_id'] = 'manual'
        owned, foreign = owned_stock_exposure([position()], [], plan)
        self.assertFalse(owned)
        self.assertEqual(foreign, {'GE'})

    def test_disabled_or_failed_research_cannot_drop_existing_owned_exposure(self):
        provider = SimpleNamespace(selected_symbols=Mock(side_effect=RuntimeError('offline')))
        for enabled in (False, True):
            symbols, _ = expand_stock_universe(['SPY'], provider, paper=True, enabled=enabled,
                positions=[position()], orders=[order()])
            self.assertEqual(symbols, ['SPY', 'GE'])

    def test_live_configuration_cannot_expand(self):
        provider = SimpleNamespace(selected_symbols=Mock(return_value=['GE']))
        self.assertEqual(expand_stock_universe(['SPY'], provider, paper=False, enabled=True)[0], ['SPY'])
        provider.selected_symbols.assert_not_called()

    def test_new_broker_snapshot_excludes_manual_fill_and_recovers_owned_fill(self):
        symbols, meta = expand_stock_universe(['SPY'], SimpleNamespace(selected_symbols=lambda **_: ['GE']),
                                             paper=True, enabled=True)
        symbols, meta = reconcile_discovery_exposure(symbols, meta, [position('GE'), position('F')],
                                                     [order('GE', client='manual'), order('F')], {})
        self.assertEqual(symbols, ['SPY', 'F'])
        self.assertEqual(meta['discovery_symbols'], ['F'])

    def test_retired_names_do_not_accumulate_candles_in_ram(self):
        cache = BarsCache()
        bar = {'t': STAMP, 'o': 100, 'h': 102, 'l': 99, 'c': 101, 'v': 10}
        for number in range(300):
            cache.replace('EX' + str(number), [bar], 160, timeframe='1Min', feed='iex')
            cache.retain(['SPY', 'EX' + str(number)])
        self.assertEqual(set(cache.data), {'EX299'})
        self.assertEqual(set(cache._chart_snapshots), {'EX299'})
        self.assertEqual(set(cache.last_refresh_ts), {'EX299'})

    def test_discovery_names_receive_existing_corporate_action_guard(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, 'control.json').write_text(json.dumps({'symbols': ['SPY']}))
            Path(root, 'status.json').write_text(json.dumps({'market_chart_universe': {'discovery_symbols': ['GE']},
                                                           'symbols': {'MANUAL': {'display_only': True}}}))
            guard = CorporateActionGuard.__new__(CorporateActionGuard)
            guard.state_dir = root
            self.assertEqual(guard._symbols(), ['SPY', 'GE'])


class DiscoveryEndpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name, 'status.json')
        path.write_text(json.dumps({'paper': True, 'market_chart_universe': {
            'core_stock_symbols': ['SPY'], 'stock_symbols': ['SPY', 'GE']}}))
        self.paths = patch.object(cs, 'STATUS_PATH', path)
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.env = patch.dict(os.environ, {'ALPACA_PAPER': 'true'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.scanner = SimpleNamespace(query=Mock(return_value={'ok': True, 'rows': [], 'summary': {}}),
                                       tick=Mock(), start=Mock())
        self.extension = patch.dict(cs.app.extensions, {'market_discovery': self.scanner})
        self.extension.start()
        self.addCleanup(self.extension.stop)
        self.client = cs.app.test_client()

    def login(self):
        with self.client.session_transaction() as session:
            session['auth'] = True

    def test_existing_authentication_protects_catalog_and_account_selection(self):
        with patch.object(cs, 'AUTH_REQUIRED', True):
            self.assertEqual(self.client.get('/api/market-discovery').status_code, 401)
        self.scanner.query.assert_not_called()

    def test_authenticated_filters_query_local_database_only(self):
        self.login()
        response = self.client.get('/api/market-discovery?min_price=5&limit=50')
        self.assertEqual(response.status_code, 200)
        self.scanner.query.assert_called_once_with({'min_price': '5', 'limit': '50'})
        self.assertEqual(response.json['summary']['core_count'], 1)
        self.assertEqual(response.json['summary']['combined_count'], 2)
        self.assertIn('private', response.headers['Cache-Control'])
        self.scanner.tick.assert_not_called()
        self.scanner.start.assert_not_called()

    def test_head_and_write_methods_do_no_work(self):
        self.login()
        for method in ('head', 'post', 'put', 'delete'):
            self.assertEqual(getattr(self.client, method)('/api/market-discovery').status_code, 405)
        self.scanner.query.assert_not_called()

    def test_invalid_filter_and_transient_failure_do_not_expose_details(self):
        self.login()
        self.scanner.query.side_effect = ValueError('private SQL text')
        response = self.client.get('/api/market-discovery')
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('private SQL', response.text)
        self.scanner.query.side_effect = RuntimeError('private filesystem path')
        response = self.client.get('/api/market-discovery')
        self.assertEqual(response.status_code, 503)
        self.assertNotIn('filesystem', response.text)

    def test_live_configuration_fails_closed(self):
        self.login()
        with patch.dict(os.environ, {'ALPACA_PAPER': 'false'}):
            self.assertEqual(self.client.get('/api/market-discovery').status_code, 403)
        self.scanner.query.assert_not_called()


if __name__ == '__main__':
    unittest.main()
