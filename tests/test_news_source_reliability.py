import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from intelligence_engine import IntelligenceEngine

UTC = timezone.utc


class Response:
    def __init__(self, body=b'', status=200, headers=None):
        self.body = body.encode() if isinstance(body, str) else body
        self.status_code = status
        self.headers = headers or {}
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            error = requests.HTTPError('source unavailable')
            error.response = self
            raise error

    def iter_content(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start+size]

    def json(self):
        return json.loads(self.body)

    def close(self):
        self.closed = True


class NewsSourceReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = datetime.now(UTC)
        with patch.object(IntelligenceEngine, '_start_news_stream'), patch.object(IntelligenceEngine, '_start_market_streams'):
            self.engine = IntelligenceEngine(Mock(), SimpleNamespace(stock_feed='iex', data_base='https://data.example'),
                                             self.temp.name, ['XOM'], [])
        self.addCleanup(self.engine.close)

    def rss(self, title='OPEC announces oil production cut', at=None, url='https://news.example/energy'):
        stamp = (at or self.now).isoformat()
        return ('<rss><channel><item><title>'+title+'</title><link>'+url+'</link>'
                '<description>Long publisher description must not be stored</description>'
                '<pubDate>'+stamp+'</pubDate></item></channel></rss>')

    def test_zero_new_items_keeps_fetched_and_fresh_counts(self):
        with patch.object(self.engine, '_provider_get', side_effect=[Response(self.rss()), Response(self.rss())]):
            self.assertEqual(self.engine._poll_rss('guardian_world', 'https://feed.example'), 1)
            self.assertEqual(self.engine._poll_rss('guardian_world', 'https://feed.example'), 0)
        diagnostic = self.engine.source_diagnostics['guardian_world']
        self.assertEqual(diagnostic['state'], 'OK')
        self.assertEqual(diagnostic['fetched_items'], 1)
        self.assertEqual(diagnostic['fresh_items'], 1)
        self.assertEqual(diagnostic['accepted_items'], 0)
        self.assertEqual(self.engine.items[0].summary, '')

    def test_304_preserves_publication_age_and_clears_failure(self):
        with patch.object(self.engine, '_provider_get', return_value=Response(self.rss(), headers={'ETag': 'v1'})):
            self.engine._poll_rss('guardian_world', 'https://feed.example')
        previous = self.engine.source_diagnostics['guardian_world']['latest_published_at']
        self.engine._source_failure('guardian_world', TimeoutError(), 1234567890)
        with patch.object(self.engine, '_provider_get', return_value=Response(status=304)) as get:
            self.engine._poll_rss('guardian_world', 'https://feed.example')
        self.assertEqual(get.call_args.kwargs['headers'], {'If-None-Match': 'v1'})
        diagnostic = self.engine.source_diagnostics['guardian_world']
        self.assertEqual(diagnostic['latest_published_at'], previous)
        self.assertEqual(diagnostic['state'], 'UNCHANGED')
        self.assertIsNone(diagnostic['error'])
        self.assertIsNone(diagnostic['next_retry_at'])

    def test_304_recalculates_item_age_instead_of_preserving_fresh_count_forever(self):
        published = self.now-timedelta(hours=47)
        with patch('intelligence_engine.utc_now', return_value=self.now), \
             patch.object(self.engine, '_provider_get', return_value=Response(self.rss(at=published), headers={'ETag': 'v1'})):
            self.engine._poll_rss('guardian_world', 'https://feed.example')
        with patch('intelligence_engine.utc_now', return_value=self.now+timedelta(hours=2)), \
             patch.object(self.engine, '_provider_get', return_value=Response(status=304)):
            self.engine._poll_rss('guardian_world', 'https://feed.example')
            diagnostic = self.engine._source_diagnostics_snapshot()['guardian_world']
        self.assertEqual(diagnostic['fresh_items'], 0)
        self.assertEqual(diagnostic['rejected_date_items'], 1)
        self.assertEqual(diagnostic['latest_published_at'], published.isoformat())

    def test_treasury_date_only_context_never_enters_news_scoring(self):
        # Freeze both the listing's date and the ingestion clock. At this
        # UTC instant it is still December 4 in New York, not December 5.
        now = datetime(2026, 12, 5, 0, 13, tzinfo=UTC)
        today = '2026-12-04'
        body = '<article><p>December 4, 2026</p><a href="/news/press-releases/sb999">Treasury announces oil production cut</a></article>'
        with patch('intelligence_engine.utc_now', return_value=now), \
             patch('intelligence_engine.PUBLIC_FEEDS', {'treasury': 'https://home.treasury.gov/news/press-releases'}), \
             patch.object(self.engine, '_provider_get', return_value=Response(body, headers={'ETag': 'treasury1'})):
            self.engine._poll_world()
        self.assertEqual(len(self.engine.items), 0)
        self.assertEqual(self.engine.news_score('XOM'), 0)
        row = self.engine.world['dated_context'][0]
        self.assertEqual(row['publication_precision'], 'DATE')
        self.assertEqual(row['published_at'], today)
        diagnostic = self.engine._source_diagnostics_snapshot()['treasury']
        self.assertEqual(diagnostic['state'], 'OK_CONTEXT_DATE_ONLY')
        self.assertEqual(diagnostic['publication_timezone'], 'America/New_York')
        self.assertIsNone(diagnostic['latest_item_age_sec'])
        self.assertNotIn('T', diagnostic['latest_published_at'])

    def test_treasury_rejects_future_local_date_around_utc_midnight(self):
        now = datetime(2026, 12, 5, 0, 13, tzinfo=UTC)
        body = '<article><p>December 5, 2026</p><a href="/news/press-releases/sb999">Treasury announces oil production cut</a></article>'
        with patch('intelligence_engine.utc_now', return_value=now), \
             patch('intelligence_engine.PUBLIC_FEEDS', {'treasury': 'https://home.treasury.gov/news/press-releases'}), \
             patch.object(self.engine, '_provider_get', return_value=Response(body, headers={'ETag': 'future'})):
            self.engine._poll_world()
        self.assertEqual(self.engine.world['dated_context'], [])
        self.assertEqual(len(self.engine.items), 0)
        self.assertEqual(self.engine.news_score('XOM'), 0)
        self.assertTrue(self.engine.source_health['treasury'].startswith('DEGRADED'))
        self.assertNotIn('treasury', self.engine.world_http_cache)

    def test_post_handshake_errors_change_connection_status_and_cooldown(self):
        for code, expected in ((409, 'REST_FALLBACK'), (500, 'STREAM_ERR')):
            with self.subTest(code=code):
                self.engine._stop.clear()
                self.engine._news_reconnect_after = 0
                self.engine.cfg.key, self.engine.cfg.secret = 'fake-key', 'fake-secret'
                socket = Mock()
                socket.recv.side_effect = [json.dumps([{'T': 'success', 'msg': 'authenticated'}]),
                                           json.dumps([{'T': 'subscription', 'news': ['*']}]),
                                           json.dumps([{'T': 'error', 'code': code}])]
                with patch('intelligence_engine.websocket.create_connection', return_value=socket), \
                     patch.object(self.engine._stop, 'wait', side_effect=lambda _: self.engine._stop.set()):
                    self.engine._news_stream_loop()
                self.assertTrue(self.engine.source_health['alpaca_news'].startswith(expected))
                diagnostic = self.engine.source_diagnostics['alpaca_news']
                self.assertEqual(diagnostic['state'], 'DEGRADED')
                self.assertEqual(diagnostic['provider_code'], code)
                self.assertTrue(diagnostic['next_retry_at'])
                if code == 500:
                    self.assertEqual(self.engine._news_reconnect_after, 0)

    def test_missing_dates_are_parser_degradation_not_successful_empty_news(self):
        response = Response('<rss><channel><item><title>Oil supply disrupted</title></item></channel></rss>', headers={'ETag': 'broken'})
        with patch('intelligence_engine.PUBLIC_FEEDS', {'example': 'https://feed.example'}), patch.object(self.engine, '_provider_get', return_value=response):
            self.engine._poll_world()
        self.assertTrue(self.engine.source_health['example'].startswith('DEGRADED'))
        self.assertNotIn('example', self.engine.news_source_last_success)
        self.assertNotIn('example', self.engine.world_http_cache)
        self.assertTrue(response.closed)

    def test_feed_failure_does_not_discard_previous_success_or_block_other_feed(self):
        previous = (self.now-timedelta(hours=1)).isoformat()
        self.engine.news_source_last_success['broken'] = previous
        self.engine.source_diagnostics['broken'] = {'last_success_at': previous, 'latest_published_at': previous}
        with patch('intelligence_engine.PUBLIC_FEEDS', {'broken': 'https://broken.example', 'working': 'https://working.example'}), \
             patch.object(self.engine, '_provider_get', side_effect=[Response(status=503), Response(self.rss())]):
            self.engine._poll_world()
        self.assertEqual(self.engine.news_source_last_success['broken'], previous)
        self.assertEqual(self.engine.source_diagnostics['broken']['last_success_at'], previous)
        self.assertEqual(self.engine.source_diagnostics['broken']['http_status'], 503)
        self.assertEqual(self.engine.source_diagnostics['working']['accepted_items'], 1)
        self.assertIn('working', self.engine.world['source_diagnostics'])

    def test_rss_byte_budget_closes_response_without_accepting_cache(self):
        response = Response(b'x'*(512*1024+1), headers={'ETag': 'oversized'})
        with patch.object(self.engine, '_provider_get', return_value=response):
            with self.assertRaisesRegex(ValueError, 'rss_response_budget'):
                self.engine._poll_rss('guardian_world', 'https://feed.example')
        self.assertTrue(response.closed)
        self.assertNotIn('guardian_world', self.engine.world_http_cache)

    def test_atom_alternate_link_and_dublin_core_date(self):
        body = ('<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<entry><title>OPEC production cut</title><link rel="alternate" href="https://news.example/story"/>'
                '<link rel="self" href="https://news.example/feed/id"/><dc:date>'+self.now.isoformat()+'</dc:date>'
                '</entry></feed>')
        with patch.object(self.engine, '_provider_get', return_value=Response(body)):
            self.assertEqual(self.engine._poll_rss('example', 'https://feed.example'), 1)
        self.assertEqual(self.engine.items[0].url, 'https://news.example/story')

    def test_editorial_feed_order_selects_newest_before_item_cap(self):
        items = []
        for i in range(45):
            age = timedelta(days=4) if i < 44 else timedelta(minutes=1)
            items.append('<item><title>Story '+str(i)+'</title><pubDate>'+(self.now-age).isoformat()+
                         '</pubDate><link>https://news.example/'+str(i)+'</link></item>')
        with patch.object(self.engine, '_provider_get', return_value=Response('<rss><channel>'+''.join(items)+'</channel></rss>')):
            self.assertEqual(self.engine._poll_rss('example', 'https://feed.example'), 1)
        self.assertEqual(self.engine.last_headline, 'Story 44')

    def test_alpaca_latest_headline_is_newest_not_last_in_response(self):
        self.engine.api._req.return_value = {'news': [
            {'headline': 'Newest story', 'created_at': self.now.isoformat(), 'id': 2, 'url': 'https://news.example/new'},
            {'headline': 'Older story', 'created_at': (self.now-timedelta(hours=1)).isoformat(), 'id': 1, 'url': 'https://news.example/old'}]}
        self.engine._poll_alpaca_news()
        self.assertEqual(self.engine.last_headline, 'Newest story')
        self.assertEqual(self.engine.summary()['latest_news'][0]['headline'], 'Newest story')
        self.engine._poll_alpaca_news()
        self.assertEqual(self.engine.source_diagnostics['alpaca_news_rest']['accepted_items'], 0)
        self.assertEqual(self.engine.source_diagnostics['alpaca_news_rest']['fetched_items'], 2)

    def test_sec_contact_required_is_not_retryable_source_error(self):
        with patch.dict(os.environ, {'SEC_USER_AGENT': ''}), patch.object(self.engine, '_provider_get') as get:
            self.engine._poll_sec()
        get.assert_not_called()
        self.assertEqual(self.engine.source_health['sec'], 'CONFIG_REQUIRED:CONTACT_REQUIRED')
        self.assertEqual(self.engine.source_diagnostics['sec']['state'], 'CONFIG_REQUIRED')
        self.assertIsNone(self.engine.source_diagnostics['sec']['next_retry_at'])
        self.assertNotIn('sec', self.engine.news_source_last_success)

    def test_usgs_listing_context_and_no_directional_score(self):
        now=datetime(2026,12,5,12,tzinfo=UTC)
        body='<article><time>December 4, 2026</time><h3><a href="/news/national-news-release/oil-resources-update">USGS oil resource update</a></h3></article>'
        with patch('intelligence_engine.utc_now',return_value=now),patch('intelligence_engine.PUBLIC_FEEDS',{'usgs':'https://www.usgs.gov/news/news-releases/national-news-releases'}),patch.object(self.engine,'_provider_get',return_value=Response(body)):
            self.engine._poll_world()
        self.assertEqual(self.engine.source_health['usgs'],'OK_CONTEXT_DATE_ONLY:1')
        self.assertEqual(self.engine.world['dated_context'][0]['source'],'USGS')
        self.assertEqual(self.engine.world['dated_context'][0]['published_at'],'2026-12-04')
        self.assertEqual(len(self.engine.items),0)
        self.assertIsNone(self.engine._source_diagnostics_snapshot()['usgs']['latest_item_age_sec'])


    def test_usgs_feed_fallback_preserves_date_only_context_and_endpoint_validators(self):
        from treasury_source import USGS_FEED_URL
        now=datetime(2026,12,5,12,tzinfo=UTC)
        listing=Response('<html><p>Changed listing markup</p></html>',headers={'ETag':'wrong-html'})
        xml=('<rss><channel><item><title>USGS oil resources update</title>'
             '<link>https://www.usgs.gov/news/national-news-release/oil-resources-update</link>'
             '<pubDate>Fri, 04 Dec 2026 22:30:00 GMT</pubDate></item></channel></rss>')
        feed=Response(xml,headers={'ETag':'feed-v1'})
        with patch('intelligence_engine.utc_now',return_value=now), \
             patch('intelligence_engine.PUBLIC_FEEDS',{'usgs':'https://www.usgs.gov/news/news-releases/national-news-releases'}), \
             patch.object(self.engine,'_provider_get',side_effect=[listing,feed,Response(status=304)]) as get:
            self.engine._poll_world()
            self.engine._poll_world()
        self.assertTrue(listing.closed and feed.closed)
        self.assertEqual(get.call_count,3)
        self.assertEqual(get.call_args_list[1].args[0],USGS_FEED_URL)
        self.assertEqual(get.call_args_list[1].kwargs['headers'],{})
        self.assertEqual(get.call_args_list[2].args[0],USGS_FEED_URL)
        self.assertEqual(get.call_args_list[2].kwargs['headers'],{'If-None-Match':'feed-v1'})
        self.assertEqual(len(self.engine.items),0)
        self.assertEqual(self.engine.world['dated_context'][0]['published_at'],'2026-12-04')
        d=self.engine._source_diagnostics_snapshot()['usgs']
        self.assertEqual(d['transport'],'OFFICIAL_RSS')
        self.assertEqual(d['publication_precision'],'DATE')
        self.assertIsNone(d['latest_item_age_sec'])
        self.assertNotIn('error_code',d)

    def test_usgs_feed_rejects_wrong_origin_future_date_and_updated_only(self):
        from treasury_source import parse_usgs_feed
        now=datetime(2026,12,5,12,tzinfo=UTC)
        for link,tag,when in (
            ('https://evil.invalid/news/national-news-release/fixture','pubDate','Fri, 04 Dec 2026 22:30:00 GMT'),
            ('https://www.usgs.gov/news/national-news-release/fixture','pubDate','Sun, 06 Dec 2026 22:30:00 GMT'),
            ('https://www.usgs.gov/news/national-news-release/fixture','updated','2026-12-04T22:30:00Z')):
            body='<rss><channel><item><title>Fixture</title><link>'+link+'</link><'+tag+'>'+when+'</'+tag+'></item></channel></rss>'
            with self.assertRaises(ValueError):
                parse_usgs_feed(body,now=now)
        with self.assertRaises(ValueError):
            parse_usgs_feed('<!DOCTYPE rss [<!ENTITY x "fixture">]><rss/>',now=now)

    def test_source_error_reason_allowlist_never_exposes_raw_exception(self):
        self.engine._source_failure('usgs',ValueError('USGS_FEED_UNVERIFIED'))
        self.assertEqual(self.engine.source_diagnostics['usgs']['error_code'],'USGS_FEED_UNVERIFIED')
        self.engine._source_failure('usgs',ValueError('private fixture'))
        self.assertNotIn('error_code',self.engine.source_diagnostics['usgs'])
        self.engine._source_failure('usgs',ValueError('USGS_FEED_UNVERIFIED'))
        self.engine._source_success('usgs',[])
        self.assertNotIn('error_code',self.engine.source_diagnostics['usgs'])

    def test_gdelt_bounded_json_and_retry_after(self):
        response=Response(json.dumps({'articles':[]}))
        with patch.object(self.engine,'_provider_get',return_value=response):
            self.engine._poll_gdelt()
        self.assertTrue(response.closed)
        self.assertEqual(self.engine.source_health['gdelt'],'OK:0')
        response=Response(status=429,headers={'Retry-After':'3600'})
        with patch.object(self.engine,'_provider_get',return_value=response):
            self.engine._poll_gdelt()
        self.assertTrue(response.closed)
        self.assertIn('BACKOFF_60M',self.engine.source_health['gdelt'])

    def test_gdelt_timeout_keeps_success_timestamp_and_sets_retry(self):
        previous = (self.now-timedelta(minutes=5)).isoformat()
        self.engine.source_diagnostics['gdelt'] = {'last_success_at': previous}
        with patch.object(self.engine, '_provider_get', side_effect=requests.ReadTimeout()):
            self.engine._poll_gdelt()
        self.assertEqual(self.engine.source_diagnostics['gdelt']['last_success_at'], previous)
        self.assertTrue(self.engine.source_diagnostics['gdelt']['next_retry_at'])
        self.assertEqual(self.engine.gdelt_interval, 600)

    def test_gdelt_read_timeout_allows_slow_provider(self):
        with patch.object(self.engine, '_provider_get', side_effect=requests.ReadTimeout()) as get:
            self.engine._poll_gdelt()
        self.assertEqual(get.call_args.kwargs['timeout'], (5, 45))

    def test_market_window_uses_same_positive_completed_bars_as_return(self):
        base = self.now.replace(second=0, microsecond=0)-timedelta(minutes=20)
        self.engine.api.bars.return_value = {'XLE': [
            {'t': (base+timedelta(minutes=15)).isoformat(), 'c': 0},
            {'t': (base+timedelta(minutes=10)).isoformat(), 'c': 105},
            {'t': base.isoformat(), 'c': 100}]}
        with patch('intelligence_engine.utc_now', return_value=self.now):
            self.engine._market_regime()
        self.assertAlmostEqual(self.engine.regime_returns['XLE'], .05)
        self.assertEqual(self.engine.market_windows['XLE']['minutes'], 10)
        self.assertEqual(self.engine.market_windows['XLE']['bars'], 2)
        self.assertEqual(self.engine.market_times['XLE'], (base+timedelta(minutes=15)).isoformat())

    def test_news_socket_requires_auth_and_subscription_ack(self):
        socket = Mock()
        socket.recv.side_effect = [json.dumps([{'T': 'success', 'msg': 'connected'}]),
                                   json.dumps([{'T': 'error', 'code': 401}])]
        with self.assertRaises(PermissionError):
            self.engine._news_stream_handshake(socket)
        socket.send.assert_not_called()
        socket = Mock()
        socket.recv.side_effect = [json.dumps([{'T': 'success', 'msg': 'authenticated'}]),
                                   json.dumps([{'T': 'subscription', 'news': ['*']}])]
        self.engine._news_stream_handshake(socket)
        socket.send.assert_called_once()

    def test_unsupported_world_hypothesis_cannot_push_composite_over_entry_threshold(self):
        self.engine.source_health = {key: 'OK' for key in self.engine.source_health}
        with patch.object(self.engine, 'technical_strength', return_value=9), \
             patch.object(self.engine, 'multi_timeframe_score', return_value=0), \
             patch.object(self.engine, 'relative_strength', return_value=0), \
             patch.object(self.engine, 'microstructure_score', return_value=(0, {})):
            before = self.engine.score_symbol('XOM', 'STOCK', [100, 101], 1, {})
            self.engine.ingest('example', 'OPEC announces oil production cut',
                               url='https://news.example/energy', ts=self.now.isoformat())
            after = self.engine.score_symbol('XOM', 'STOCK', [100, 101], 1, {})
        self.assertEqual(before['score'], 59)
        self.assertEqual(after['score'], 59)
        self.assertFalse(after['entry_allowed'])
        self.assertEqual(after['news'], 0)

    def test_conflicting_url_cannot_influence_company_or_world_scores(self):
        self.engine.ingest('example', 'OPEC announces oil production cut',
                           url='https://news.example/mismatch', ts=self.now.isoformat())
        self.engine.ingest('example', 'Company announces record earnings and raises guidance',
                           symbols=['XOM'], url='https://news.example/mismatch', ts=self.now.isoformat())
        self.assertEqual(self.engine.news_score('XOM'), 0)
        self.assertEqual(self.engine.global_risk, 0)

    def test_quarantined_copy_cannot_borrow_valid_cluster_with_same_headline(self):
        self.engine.stock_symbols = ['XOM', 'MSFT']
        rows = [
            ('one', 'OPEC announces oil production cut', '', 'https://one.example/a', []),
            ('two', 'OPEC announces large oil production cut', '', 'https://two.example/b', []),
            ('bad', 'Company pension board appoints chair', '', 'https://bad.example/reused', []),
            ('bad', 'OPEC announces oil production cut',
             'record profit strong growth beats expectations upgrades raises guidance',
             'https://bad.example/reused', ['MSFT']),
        ]
        for age, (source, title, summary, url, symbols) in zip((4, 3, 2, 1), rows):
            self.assertTrue(self.engine.ingest(source, title, summary, url, symbols,
                                               (self.now-timedelta(seconds=age)).isoformat()))
        self.assertEqual(self.engine.news_score('MSFT'), 0)
        self.assertGreater(self.engine.news_score('XOM'), 0)

        # A subsequent recalculation and reversed arrival order must agree.
        self.engine.items.reverse()
        self.engine._recompute_news_scores()
        self.assertEqual(self.engine.news_score('MSFT'), 0)
        self.assertGreater(self.engine.news_score('XOM'), 0)


if __name__ == '__main__':
    unittest.main()
