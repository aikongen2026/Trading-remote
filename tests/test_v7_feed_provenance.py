"""Feed separation and research provenance regressions (offline only)."""
import threading
import unittest
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from intelligence_engine import IntelligenceEngine
from resource_policy import merge_stream_bars, stream_quotes_first
from trading_bot import BarsCache, merge_fresh_stream_quotes, intelligence_from_status


class FeedProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.quote = {'ts': self.now.isoformat(), 'bid': 99, 'ask': 100,
                      'feed': 'iex', 'market': 'STOCK'}
        self.engine = SimpleNamespace(lock=threading.Lock(), live_quotes={'ABC': self.quote})

    def bar(self, minutes, **extra):
        return {'t': (self.now.replace(second=0, microsecond=0)-timedelta(minutes=minutes)).isoformat(),
                'o': 99, 'h': 101, 'l': 98, 'c': 100, 'v': 10, **extra}

    def test_matching_quote_avoids_rest(self):
        rest = Mock()
        result = stream_quotes_first(['ABC'], self.engine, 20, rest,
                                    expected_feed='iex', expected_market='STOCK')
        rest.assert_not_called()
        self.assertEqual(result['ABC']['bp'], 99)

    def test_wrong_or_unknown_origin_uses_rest(self):
        for row in ({**self.quote, 'feed': 'sip'}, {**self.quote, 'market': 'CRYPTO'},
                    {k: v for k, v in self.quote.items() if k != 'feed'}):
            self.engine.live_quotes['ABC'] = row
            rest = Mock(return_value={'ABC': {'bp': 97, 'ap': 98}})
            out = stream_quotes_first(['ABC'], self.engine, 20, rest,
                                      expected_feed='iex', expected_market='STOCK')
            rest.assert_called_once_with(['ABC'])
            self.assertEqual(out['ABC']['bp'], 97)

    def test_overnight_rest_cannot_be_overwritten_by_iex(self):
        rest = {'ABC': {'bp': 97, 'ap': 98, 't': (self.now-timedelta(seconds=3)).isoformat()}}
        out = merge_fresh_stream_quotes(rest, ['ABC'], self.engine, 20,
                                       expected_feed='overnight', expected_market='STOCK')
        self.assertEqual(out, rest)
        self.assertEqual(merge_fresh_stream_quotes(rest, ['ABC'], self.engine, 20,
                         expected_feed='iex', expected_market='STOCK')['ABC']['bp'], 99)

    def test_stream_bars_only_matching_market_and_feed(self):
        cache = BarsCache()
        cache.replace('ABC', [self.bar(5)], 20, timeframe='1Min', feed='iex')
        self.engine.stream_bar_history = {'ABC': [
            self.bar(4, feed='sip', market='STOCK'),
            self.bar(3, feed='iex', market='CRYPTO'),
            self.bar(2, feed='iex', market='STOCK')]}
        merge_stream_bars(cache, ['ABC'], self.engine, feed='iex', expected_market='STOCK')
        self.assertEqual([b['t'] for b in cache.get_bars('ABC')],
                         [self.bar(5)['t'], self.bar(2)['t']])

    def test_audit_rejects_mixed_unknown_and_nonminute(self):
        cache = BarsCache()
        cache.replace('ABC', [self.bar(5)], 20, timeframe='1Min', feed='iex')
        self.assertEqual(len(cache.audit_bars('ABC', 'iex')), 1)
        self.assertEqual(cache.audit_bars('ABC', 'sip'), [])
        cache.merge('ABC', [self.bar(4)], 20, timeframe='1Min', feed='overnight')
        self.assertEqual(cache.audit_bars('ABC', 'iex'), [])
        cache.merge('ABC', [self.bar(3)], 20, timeframe='1Min', feed='iex')
        self.assertEqual(cache.audit_bars('ABC', 'iex'), [])
        cache.replace('ABC', [self.bar(2)], 20, timeframe='5Min', feed='iex')
        self.assertEqual(cache.audit_bars('ABC', 'iex'), [])
        cache.replace('ABC', [self.bar(2)], 20, timeframe='1Min', feed='iex')
        self.assertEqual(len(cache.audit_bars('ABC', 'iex')), 1)
        cache.retain([])
        self.assertEqual(cache.audit_bars('ABC', 'iex'), [])

    def test_audit_can_preserve_each_configured_crypto_pair_without_relabeling(self):
        cache=BarsCache()
        for pair in ('BTC/USD','ETH/USD','SOL/USD','XRP/USD','DOGE/USD','LINK/USD','AVAX/USD'):
            cache.replace(pair,[self.bar(3)],20,timeframe='1Min',feed='crypto')
            self.assertEqual(len(cache.audit_bars(pair,'crypto')),1)
            self.assertEqual(cache.audit_bars(pair,'iex'),[])
        cache.merge('BTC/USD',[self.bar(2)],20,timeframe='1Min',feed='iex')
        self.assertEqual(cache.audit_bars('BTC/USD','crypto'),[])

    def test_audit_stock_and_crypto_captures_do_not_starve_each_other(self):
        import tempfile
        import sqlite3
        from unittest.mock import patch
        from runtime_audit import RuntimeAudit
        with tempfile.TemporaryDirectory() as root:
            audit=RuntimeAudit(root)
            with patch('resource_policy.telemetry_allowed',return_value=True):
                audit.capture_bars({'ABC':[self.bar(4),self.bar(-1)]},'iex')
                audit.capture_bars({'BTC/USD':[self.bar(4)]},'crypto')
                self.assertEqual(audit.capture_bars({'ABC':[self.bar(3)]},'iex'),'skipped_interval')
            with sqlite3.connect(audit.path) as db:
                self.assertEqual(db.execute('SELECT symbol,feed FROM bars ORDER BY symbol').fetchall(),
                                 [('ABC','iex'),('BTC/USD','crypto')])

    def test_ingestion_records_actual_origin(self):
        obj = IntelligenceEngine.__new__(IntelligenceEngine)
        obj.lock = threading.Lock()
        obj.live_quotes, obj.live_bars = {}, {}
        obj.quote_history = defaultdict(lambda: deque(maxlen=10))
        obj.stream_bar_history = defaultdict(lambda: deque(maxlen=10))
        obj._consume_stream_message({'T':'q','S':'ABC','t':self.now.isoformat(),
                                     'bp':99,'ap':100}, 'STOCK', feed='iex')
        obj._consume_stream_message({'T':'b','S':'ABC', **self.bar(2)}, 'STOCK', feed='iex')
        self.assertEqual(obj.live_quotes['ABC']['feed'], 'iex')
        self.assertEqual(obj.stream_bar_history['ABC'][-1]['market'], 'STOCK')
        self.assertEqual(obj.stream_bar_history['ABC'][-1]['feed'], 'iex')

    def test_snapshot_preserves_configured_hold_not_forecast(self):
        snapshot = intelligence_from_status({'debug': {'forecast_horizon_min': 15,
            'configured_hold_limit_sec': 1800, 'research_bar_feed':'iex',
            'research_trail_activate_pct':.003, 'research_trail_stop_pct':.002,
            'research_plan_source':'saved_entry'}})
        self.assertEqual(snapshot['context_json']['configured_hold_limit_sec'], 1800)
        self.assertEqual(snapshot['context_json']['forecast_horizon_min'], 15)
        self.assertEqual(snapshot['context_json']['bar_feed'], 'iex')
        self.assertEqual(snapshot['context_json']['trail_activate_pct'],.003)
        self.assertEqual(snapshot['context_json']['trail_stop_pct'],.002)
        self.assertEqual(snapshot['context_json']['plan_source'],'saved_entry')


if __name__ == '__main__':
    unittest.main()
