import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from global_intelligence import classify, cluster_events, world_snapshot, event_route
from intelligence_engine import IntelligenceEngine, SignalJournal
from paper_research import validate_news_decisions
from archive_safety import verify_no_credentials
from state_storage import resolve_state_dir

UTC = timezone.utc


class GlobalIntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(UTC)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def item(self, headline='OPEC announces oil production cut', source='a.example', minutes=0):
        return {'headline': headline, 'source': source, 'url': 'https://'+source+'/story',
                'ts': (self.now-timedelta(minutes=minutes)).isoformat()}

    def test_ceasefire_does_not_raise_energy_on_war_words(self):
        e = classify('Iran war: oil markets welcome ceasefire')
        self.assertEqual(e['kind'], 'deescalation')
        self.assertLess(e['impacts']['ENERGY'], 0)

    def test_negation_rumour_and_failed_ceasefire_are_not_confirmed(self):
        for text in ('No supply disruption in Iran oil war', 'OPEC denies production cut',
                     'Unconfirmed crypto hack rumor', 'Ceasefire talks failed in oil war',
                     'No oil production cut; demand is stable', 'Iran attack unlikely'):
            self.assertEqual(classify(text)['kind'], 'context', text)

    def test_supply_demand_and_refining_are_distinct(self):
        self.assertGreater(classify('OPEC production cut')['impacts']['ENERGY'], 0)
        self.assertLess(classify('Oil demand falls')['impacts']['ENERGY'], 0)
        self.assertNotIn('ENERGY', classify('Refinery outage causes diesel shortage')['impacts'])

    def test_crypto_panel_covers_configured_universe_and_completed_cache(self):
        symbols=['BTC/USD','ETH/USD','SOL/USD','XRP/USD','DOGE/USD','LINK/USD','AVAX/USD']
        with patch.object(IntelligenceEngine,'_start_news_stream'), patch.object(IntelligenceEngine,'_start_market_streams'):
            engine=IntelligenceEngine(SimpleNamespace(),SimpleNamespace(stock_feed='iex'),self.temp.name,[],symbols)
        self.addCleanup(engine.close)
        now=self.now.replace(second=10,microsecond=0)
        end=now.replace(second=0)
        rows=[{'t':(end-timedelta(minutes=16-i)).isoformat(),'c':100+i} for i in range(16)]
        with patch('intelligence_engine.utc_now',return_value=now):
            engine.live_quotes['BTCUSD']={'bid':100,'ask':101,'ts':now.isoformat(),'market':'CRYPTO'}
            engine.refresh_crypto_context(lambda s,n:rows if s=='BTC/USD' else [])
            market=engine.world['crypto']['market']
            self.assertEqual(set(market),{s.replace('/','') for s in symbols})
            self.assertEqual(engine.world['crypto']['configured_count'],7)
            self.assertAlmostEqual(market['BTCUSD']['return_15m'],.15)
            self.assertTrue(market['BTCUSD']['fresh'])
            self.assertEqual(market['BTCUSD']['completed_bars'],16)
            self.assertEqual(market['BTCUSD']['return_state'],'OK')
            self.assertIsNone(market['ETHUSD']['return_15m'])
            self.assertFalse(market['ETHUSD']['fresh'])
            self.assertEqual(market['ETHUSD']['return_state'],'MISSING_BARS')
            engine.refresh_crypto_context(lambda s,n:rows[:7]+rows[8:] if s=='BTC/USD' else [])
            self.assertIsNone(engine.world['crypto']['market']['BTCUSD']['return_15m'])
            self.assertEqual(engine.world['crypto']['market']['BTCUSD']['return_state'],'MISSING_BARS')
            engine.crypto_symbols=['SOL/USD']
            engine.refresh_crypto_context(lambda s,n:[])
            self.assertEqual(set(engine.world['crypto']['market']),{'SOLUSD'})

    def test_crypto_has_distinct_events(self):
        self.assertLess(classify('Exchange hacked: crypto hack')['impacts']['CRYPTO'], 0)
        self.assertGreater(classify('Bitcoin ETF approved')['impacts']['CRYPTO'], 0)

    def test_syndication_is_one_cluster_one_origin(self):
        rows = [self.item('Reuters OPEC announces oil production cut', 'a.example'),
                self.item('Reuters OPEC announces oil production cut', 'b.example')]
        result = cluster_events(rows, self.now)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['independent_sources'], 1)
        self.assertFalse(result[0]['corroborated'])

    def test_independent_origins_corroborate_without_amplifying_copies(self):
        rows = [self.item(), self.item('OPEC ministers approve oil production cut', source='b.example')]
        one = world_snapshot(rows, {'XLE': 0.01}, self.now.isoformat(), {}, self.now)
        many = world_snapshot(rows*30, {'XLE': 0.01}, self.now.isoformat(), {}, self.now)
        self.assertTrue(one['events'][0]['corroborated'])
        self.assertEqual(one['sectors'], many['sectors'])
        self.assertTrue(event_route(one, 'ENERGY', self.now)['eligible'])

    def test_stale_future_or_contradictory_reaction_cannot_route(self):
        rows = [self.item(), self.item('OPEC ministers approve oil production cut', source='b.example')]
        for move, stamp in ((-0.01, self.now), (0.01, self.now-timedelta(hours=2))):
            world = world_snapshot(rows, {'XLE':move}, stamp.isoformat(), {}, self.now)
            self.assertFalse(event_route(world, 'ENERGY', self.now)['eligible'])
        self.assertEqual(cluster_events([self.item(minutes=-5)], self.now), [])

    def test_proxies_explicit_and_missing_prices_are_unknown(self):
        world = world_snapshot([], {}, '', {}, self.now)
        self.assertIsNone(world['proxies']['USO']['return'])
        self.assertEqual(world['proxies']['USO']['kind'], 'ETF_PROXY')
        self.assertIn('ULSD', world['unavailable'])

    def test_24h_and_4h_outcomes_no_current_price_backfill(self):
        path = str(Path(self.temp.name)/'learning.sqlite')
        journal = SignalJournal(path)
        at = self.now-timedelta(minutes=1445)
        journal.log({'ts':at.isoformat(),'symbol':'XOM','price':100,'signal':1,'action':'WAIT_EDGE'})
        bars = [{'t':(at+timedelta(minutes=h-1)).isoformat(),'c':100+h/100} for h in (5,15,60,240,1440)]
        journal.update_outcomes('XOM',99999,bars)
        with closing(sqlite3.connect(path)) as db:
            values = db.execute('SELECT outcome_5m,outcome_15m,outcome_60m,outcome_240m,outcome_1440m FROM decisions').fetchone()
        for h, v in zip((5,15,60,240,1440), values):
            self.assertAlmostEqual(v,h/10000)

    def test_snapshot_under_onedrive_is_refused(self):
        with patch.dict(os.environ, {'TRADINGBOT_STATE_DIR':str(Path(self.temp.name)/'OneDrive - Example'/'active')}):
            with self.assertRaisesRegex(ValueError,'ONEDRIVE_FORBIDDEN'):
                resolve_state_dir(self.temp.name)

    def test_credentials_inside_database_payload_block_export(self):
        path=Path(self.temp.name)/'test.sqlite'
        with closing(sqlite3.connect(path)) as db, db:
            db.execute('CREATE TABLE evidence(payload TEXT)')
            db.execute('INSERT INTO evidence VALUES(?)', ('{"refresh_token":"dummy-secret-credential-123456789"}',))
        with self.assertRaisesRegex(ValueError,'CREDENTIAL_PATTERN'):
            verify_no_credentials(path)

    def test_holdout_excludes_lookahead_embargo_and_immature_outcomes(self):
        split=self.now-timedelta(days=5)
        def row(at, world=None):
            return {'ts':at.isoformat(),'symbol':'XOM','signal':1,'action':'WAIT_EDGE','estimated_cost_bps':10,
                    'outcome_5m':0.002,'outcome_1440m':0.003,
                    'context_json':{'world_asof':(world or at).isoformat(),'event_ids':['e1']}}
        rows=[row(split-timedelta(days=2)),row(split+timedelta(days=1)),
              row(split-timedelta(minutes=10)),row(self.now-timedelta(minutes=1)),
              row(split+timedelta(days=2),self.now)]
        report=validate_news_decisions(rows,asof=self.now.isoformat(),split_at=split.isoformat())
        self.assertEqual(report['groups']['holdout:rejected:5m']['samples'],1)
        self.assertEqual(report['groups']['holdout:rejected:5m']['mean_net_bps'],10)
        self.assertFalse(report['automatic_promotion'])
        self.assertGreaterEqual(report['excluded'],2)

    def test_world_worker_fault_isolated_and_no_broker_calls(self):
        with patch.object(IntelligenceEngine,'_start_news_stream'), patch.object(IntelligenceEngine,'_start_market_streams'):
            engine=IntelligenceEngine(SimpleNamespace(),SimpleNamespace(stock_feed='iex'),self.temp.name,['XOM'],[])
        self.addCleanup(engine.close)
        old=(self.now-timedelta(days=90)).isoformat()
        with closing(sqlite3.connect(engine.journal.path)) as db,db:
            db.execute('INSERT INTO world_analysis VALUES(?,?)',(old,'{"fixture":true}'))
        with patch.object(engine,'_poll_rss',side_effect=ValueError('invalid XML')),patch('resource_policy.telemetry_allowed',return_value=True):
            engine._poll_world()
        with closing(sqlite3.connect(engine.journal.path)) as db:
            self.assertEqual(db.execute('SELECT snapshot_json FROM world_analysis WHERE ts=?',(old,)).fetchone()[0],'{"fixture":true}')
            self.assertGreaterEqual(db.execute('SELECT count(*) FROM world_analysis').fetchone()[0],2)
        self.assertEqual(engine.world['mode'],'PAPER/SIM')
        self.assertTrue(all(v.startswith('DEGRADED') for k,v in engine.source_health.items() if k in __import__('global_intelligence').PUBLIC_FEEDS))

    def test_fomc_parser_retains_date_only_precision(self):
        from economic_calendar import fomc_events
        body='<h4>2026 FOMC Meetings</h4><div class="fomc-meeting__month">December</div><div class="fomc-meeting__date">8-9*</div>'
        rows=fomc_events(body,datetime(2026,12,1,tzinfo=UTC))
        self.assertEqual(rows[0]['at'],'2026-12-09')
        self.assertEqual(rows[0]['precision'],'DATE_ONLY')

    def test_eia_holiday_exception_and_dst(self):
        from economic_calendar import eia_events
        body='10:30 eastern Wednesday <table><tr><td>May 22, 2026</td><td>May 28, 2026</td><td>Thursday</td><td>12:00 p.m.</td></tr></table>'
        rows=eia_events(body,datetime(2026,5,25,tzinfo=UTC))
        self.assertEqual(rows[0]['at'],'2026-05-28T16:00:00+00:00')

    def test_delayed_writer_keeps_frozen_event_context(self):
        with patch.object(IntelligenceEngine,'_start_news_stream'), patch.object(IntelligenceEngine,'_start_market_streams'):
            engine=IntelligenceEngine(SimpleNamespace(),SimpleNamespace(stock_feed='iex'),self.temp.name,['XOM'],[])
        self.addCleanup(engine.close)
        older=(self.now-timedelta(minutes=5)).isoformat()
        engine.world={'asof':self.now.isoformat(),'events':[{'id':'newer'}]}
        engine.record_decision('XOM','STOCK',100,1,'WAIT_EDGE',{'context_json':{'world_asof':older,'event_ids':['original']}},force=True,observed_at=older)
        with closing(sqlite3.connect(engine.journal.path)) as db:
            context=json.loads(db.execute('SELECT context_json FROM decisions').fetchone()[0])
        self.assertEqual(context['event_ids'],['original'])
        self.assertEqual(context['world_asof'],older)

    def test_ingest_scores_and_router_are_exercised_together(self):
        from adaptive_edge import AdaptiveRouter
        with patch.object(IntelligenceEngine,'_start_news_stream'), patch.object(IntelligenceEngine,'_start_market_streams'):
            engine=IntelligenceEngine(SimpleNamespace(),SimpleNamespace(stock_feed='iex'),self.temp.name,['XOM','DAL'],[])
        self.addCleanup(engine.close)
        for source, title in (('a.example', 'OPEC announces oil production cut'),
                              ('b.example', 'OPEC ministers approve oil production cut')):
            self.assertTrue(engine.ingest(source,title,url='https://'+source+'/story',ts=self.now.isoformat()))
        engine._recompute_news_scores()
        self.assertGreater(engine.news_score('XOM'),0)
        self.assertLess(engine.news_score('DAL'),0)
        engine.world=world_snapshot([self.item(),self.item('OPEC ministers approve oil production cut', source='b.example')],{'XLE':0.01},self.now.isoformat(),{},self.now)
        mode,detail=AdaptiveRouter(engine).route('XOM')
        self.assertTrue(detail['world_evidence']['eligible'])
        self.assertIn(mode,{'event','meanrev','scalp'})

    def test_stale_unrelated_proxy_does_not_disable_fresh_sector(self):
        rows=[self.item(),self.item('OPEC ministers approve oil production cut', source='b.example')]
        fresh=self.now.isoformat()
        stale=(self.now-timedelta(hours=4)).isoformat()
        world=world_snapshot(rows,{'XLE':0.01,'BNO':0.02},fresh,{},self.now,
                             market_times={'XLE':fresh,'BNO':stale})
        self.assertTrue(event_route(world,'ENERGY',self.now)['eligible'])
        self.assertIsNone(world['proxies']['BNO']['return'])
        self.assertIsNotNone(world['proxies']['XLE']['return'])
        self.assertFalse(event_route(world,'ENERGY',self.now+timedelta(minutes=16))['eligible'])


if __name__ == '__main__':
    unittest.main()
