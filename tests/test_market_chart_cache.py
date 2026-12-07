"""Shared-data regression: an unsubscribed stock renders at a full API budget."""
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from market_chart import MarketChart
from market_chart_cache import engine_chart_bars
from resource_policy import compact_status, merge_stream_bars
from trading_bot import BarsCache


def minute_bars(count=160):
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    return [{'t': (end - timedelta(minutes=count - i)).isoformat(),
             'o': 100., 'h': 102., 'l': 99., 'c': 101., 'v': 10.} for i in range(count)]


class SharedChartCacheTests(unittest.TestCase):
    def engine(self, cache, stream=None, feed='iex'):
        return SimpleNamespace(cfg=SimpleNamespace(stock_feed=feed), lock=threading.Lock(),
                               stream_bar_history={k: [{**row, 'market': 'STOCK', 'feed': feed}
                                                      for row in rows] for k, rows in (stream or {}).items()},
                               chart_stock_bars=cache.chart_snapshot)

    def test_view_reuses_bounded_engine_list_but_returned_rows_are_independent(self):
        cache = BarsCache()
        cache.replace('XLP', minute_bars(700), 700, timeframe='1Min', feed='iex')
        self.assertIs(cache._chart_snapshots['XLP'][1], cache.data['XLP'])
        result = cache.chart_snapshot('xlp')
        self.assertEqual(len(result['bars']), 600)
        self.assertEqual((result['interval'], result['feed']), ('1m', 'iex'))
        result['bars'][-1]['c'] = 999
        self.assertEqual(cache.get_bars('XLP')[-1]['c'], 101)

    def test_unknown_or_nonminute_provenance_is_never_guessed(self):
        for timeframe, feed in ((None, None), ('5Min', 'iex'), ('1Min', 'overnight')):
            cache = BarsCache()
            cache.replace('XLP', minute_bars(), 160, timeframe=timeframe, feed=feed)
            self.assertTrue(cache.get_closes('XLP'))
            self.assertEqual(cache.chart_snapshot('XLP'), {})

    def test_mixed_feed_merge_requires_known_full_backfill(self):
        cache = BarsCache()
        rows = minute_bars()
        cache.replace('XLP', rows[:-1], 160, timeframe='1Min', feed='iex')
        cache.merge('XLP', rows[-1:], 160, timeframe='1Min', feed='sip')
        self.assertEqual(cache.chart_snapshot('XLP'), {})
        cache.merge('XLP', rows[-1:], 160, timeframe='1Min', feed='iex')
        self.assertEqual(cache.chart_snapshot('XLP'), {})
        cache.replace('XLP', rows, 160, timeframe='1Min', feed='iex')
        self.assertEqual(len(cache.chart_snapshot('XLP')['bars']), 160)

    def test_stream_merge_preserves_explicit_minute_provenance(self):
        cache = BarsCache()
        rows = minute_bars()
        cache.replace('XLP', rows[:-1], 160, timeframe='1Min', feed='iex')
        engine = self.engine(cache, {'XLP': rows[-1:]})
        merge_stream_bars(cache, ['XLP'], engine, 160, feed='iex', expected_market='STOCK')
        self.assertEqual(cache.chart_snapshot('XLP')['bars'], cache.get_bars('XLP'))
        self.assertEqual(len(cache.chart_snapshot('XLP')['bars']), 160)

    def test_engine_history_and_newer_stream_share_one_feed(self):
        cache = BarsCache()
        rows = minute_bars()
        cache.replace('XLP', rows[:-1], 160, timeframe='1Min', feed='iex')
        result = engine_chart_bars(self.engine(cache, {'XLP': rows[-1:]}), 'XLP')
        self.assertEqual(len(result['bars']), 160)
        self.assertEqual(result['source'], 'alpaca_iex_bot_cache')
        self.assertEqual(len(cache.get_bars('XLP')), 159)  # chart read cannot mutate trading data

    def test_foreign_feed_cache_is_not_merged_into_current_stream(self):
        cache = BarsCache()
        rows = minute_bars()
        cache.replace('XLP', rows, 160, timeframe='1Min', feed='sip')
        result = engine_chart_bars(self.engine(cache, {'XLP': rows[-1:]}), 'XLP')
        self.assertEqual(result['source'], 'alpaca_iex_stream')
        self.assertEqual(len(result['bars']), 1)

    def test_wrong_stream_origin_cannot_enter_chart(self):
        cache = BarsCache()
        rows = minute_bars()
        cache.replace('XLP', rows[:-1], 160, timeframe='1Min', feed='iex')
        engine = self.engine(cache)
        engine.stream_bar_history = {'XLP': [{**rows[-1], 'feed':'sip','market':'STOCK'}]}
        result = engine_chart_bars(engine, 'XLP')
        self.assertEqual(len(result['bars']), 159)

    def test_full_budget_unsubscribed_xlp_five_minute_chart_uses_no_network(self):
        cache = BarsCache()
        cache.replace('XLP', minute_bars(), 160, timeframe='1Min', feed='iex')
        engine = self.engine(cache)  # XLP has no live stream subscription
        factory = Mock(side_effect=AssertionError('chart must not create a network client'))
        with tempfile.TemporaryDirectory() as root:
            Path(root, 'status.json').write_text(json.dumps({'paper': True, 'stock_session': 'REGULAR',
                'symbols': {'XLP': {'market': 'STOCK'}}, 'market_data': {'stock_feed': 'iex'}}))
            def read(path, default):
                try:
                    return json.loads(Path(path).read_text())
                except OSError:
                    return default
            service = MarketChart(root, read, api_factory=factory,
                                  live_bars_provider=lambda s: engine_chart_bars(engine, s),
                                  api_budget_provider=lambda: {'calls_last_60s': 175, 'soft_limit_per_min': 175})
            with patch('market_chart.export_memory_status', return_value={'allowed': True}):
                data, code = service.get('XLP', '5m')
        self.assertEqual(code, 200)
        self.assertTrue(data['ok'])
        self.assertGreater(len(data['candles']), 20)
        self.assertEqual(data['interval'], '5m')
        self.assertIn('bot_cache', data['source']['id'])
        self.assertFalse(data['coverage']['history_complete'])
        factory.assert_not_called()

    def test_compact_status_keeps_authoritative_universe_and_account_history_separate(self):
        universe = {'stock_symbols': ['XLP', 'XLE'], 'crypto_symbols': ['BTC/USD']}
        status = {'market_chart_universe': universe,
                  'symbols': {'AEP': {'display_only': True, 'market': 'STOCK'}}}
        compact = compact_status(status)
        self.assertEqual(compact['market_chart_universe'], universe)
        self.assertNotIn('AEP', compact['market_chart_universe']['stock_symbols'])


if __name__ == '__main__':
    unittest.main()
