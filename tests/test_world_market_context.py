"""Read-only display context, separate from order-admission evidence."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from world_market_context import display_context, delayed_rows, context_cutoff, context_symbols, upcoming_calendar
from global_intelligence import world_snapshot, event_route
from intelligence_engine import IntelligenceEngine
from trading_bot import AlpacaRest
from alpaca_v49 import EndpointBudgets

UTC=timezone.utc
NOW=datetime(2026,12,7,13,30,tzinfo=UTC)
def iso(dt): return dt.isoformat()

class MarketContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with patch.object(IntelligenceEngine,'_start_news_stream'),patch.object(IntelligenceEngine,'_start_market_streams'):
            self.engine=IntelligenceEngine(Mock(),SimpleNamespace(stock_feed='iex'),self.tmp.name,['XLE'],['BTC/USD','ETH/USD'])
        self.addCleanup(self.engine.close)

    def test_delayed_fallback_never_changes_live_sector_confirmation(self):
        old=NOW-timedelta(days=3)
        recent=NOW-timedelta(minutes=20)
        world=world_snapshot([],{'XLE':.01},iso(old),{},NOW,
                             market_times={'XLE':iso(old)})
        ctx=display_context({'XLE':.01},{'XLE':iso(old)},{},
                            {'XLE':{'return':.02,'asof':iso(recent),'window':{'minutes':60}}},NOW,'iex')
        self.assertEqual(ctx['rows']['XLE']['state'],'SIP_DELAYED')
        self.assertEqual(ctx['rows']['XLE']['return'],.02)
        self.assertEqual(ctx['rows']['XLE']['asof'],iso(recent))
        self.assertIsNone(world['sectors']['ENERGY']['reaction'])
        self.assertFalse(event_route(world,'ENERGY',NOW)['eligible'])
        self.assertEqual(ctx['coverage']['total'],len(context_symbols()))
        self.assertEqual(ctx['coverage']['delayed'],1)
        self.assertEqual(ctx['coverage']['missing'],len(context_symbols())-1)

    def test_current_iex_wins_and_aged_delayed_quote_is_history(self):
        fresh=NOW-timedelta(minutes=2)
        old=NOW-timedelta(hours=2)
        delayed={'XLE':{'return':.04,'asof':iso(old),'window':{'minutes':60}}}
        current=display_context({'XLE':.01},{'XLE':iso(fresh)},{},delayed,NOW,'iex')
        self.assertEqual(current['rows']['XLE']['state'],'CURRENT')
        self.assertEqual(current['rows']['XLE']['return'],.01)
        stale=display_context({}, {}, {},delayed,NOW,'iex')
        self.assertEqual(stale['rows']['XLE']['state'],'HISTORICAL')
        self.assertEqual(stale['coverage']['historical'],1)

    def test_delayed_cutoff_and_completed_bars_keep_real_period(self):
        cut=context_cutoff(NOW)
        self.assertGreaterEqual((NOW-cut).total_seconds(),16*60)
        rows={'XLE':[{'t':iso(cut-timedelta(minutes=20)),'c':100},
                     {'t':iso(cut-timedelta(minutes=5)),'c':102},
                     {'t':iso(cut),'c':500},
                     {'t':iso(cut-timedelta(minutes=15)),'c':0}]}
        result=delayed_rows(rows,cut,['XLE'])
        self.assertAlmostEqual(result['XLE']['return'],.02)
        self.assertEqual(result['XLE']['window']['minutes'],15)
        self.assertEqual(result['XLE']['asof'],iso(cut))
        rows['XLE'].append({'t':iso(cut-timedelta(minutes=5)),'c':200})
        self.assertNotIn('XLE',delayed_rows(rows,cut,['XLE']))

    def test_delayed_context_one_reserved_request_only(self):
        client=AlpacaRest(SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets',
                    data_base='https://data.alpaca.markets',key='fixture',secret='fixture'))
        self.addCleanup(client.s.close)
        client._api_budget=EndpointBudgets(30)
        cut=context_cutoff(NOW)
        client._req=Mock(return_value={'bars':{'XLE':[]}})
        client.delayed_context_bars(['XLE'],iso(cut-timedelta(minutes=90)),iso(cut))
        method,url=client._req.call_args.args
        self.assertEqual(method,'GET')
        self.assertEqual(url,'https://data.alpaca.markets/v2/stocks/bars')
        kw=client._req.call_args.kwargs
        self.assertEqual(kw['budget_reserve'],20)
        self.assertEqual(kw['params']['feed'],'sip')
        self.assertLessEqual(kw['params']['limit'],500)
        self.assertEqual(kw['params']['end'],iso(cut))
        client._req.return_value={'bars':{},'next_page_token':'fixture'}
        with self.assertRaisesRegex(ValueError,'CONTEXT_INCOMPLETE_PAGE'):
            client.delayed_context_bars(['XLE'],iso(cut-timedelta(minutes=90)),iso(cut))

    def test_world_worker_fetches_delayed_only_for_missing_and_keeps_trade_inputs(self):
        cut=context_cutoff(NOW)
        self.engine.regime_returns={'XLE':.01}
        self.engine.market_times={'XLE':iso(NOW)}
        self.engine.market_asof=iso(NOW)
        self.engine.api.delayed_context_bars.return_value={'GLD':[
            {'t':iso(cut-timedelta(minutes=10)),'c':100},
            {'t':iso(cut-timedelta(minutes=5)),'c':101}]}
        with patch('intelligence_engine.utc_now',return_value=NOW),patch('intelligence_engine.PUBLIC_FEEDS',{}),patch('resource_policy.telemetry_allowed',return_value=False):
            self.engine._poll_world()
        self.engine.api.delayed_context_bars.assert_called_once()
        self.assertNotIn('XLE',self.engine.api.delayed_context_bars.call_args.args[0])
        self.assertEqual(self.engine.regime_returns,{'XLE':.01})
        self.assertIsNone(self.engine.world['sectors']['GOLD']['reaction'])
        self.assertEqual(self.engine.world['market_context']['rows']['GLD']['state'],'SIP_DELAYED')

    def test_crypto_reuses_engine_quotes_without_polluting_execution_cache(self):
        with patch('intelligence_engine.utc_now',return_value=NOW):
            self.engine.live_quotes['BTCUSD']={'bid':100,'ask':101,'ts':iso(NOW-timedelta(seconds=50)),'market':'CRYPTO'}
            result=self.engine.refresh_crypto_context(lambda s,n:[],quotes={
                'BTC/USD':{'bp':102,'ap':103,'t':iso(NOW-timedelta(seconds=2))},
                'ETH/USD':{'bp':20,'ap':21,'t':iso(NOW+timedelta(seconds=60))}})
            self.assertEqual(result['fresh_quotes'],1)
            self.assertEqual(result['market']['BTCUSD']['quote_source'],'ENGINE_CACHE')
            self.assertEqual(result['market']['BTCUSD']['quote_asof'],iso(NOW-timedelta(seconds=2)))
            self.assertFalse(result['market']['ETHUSD']['fresh'])
            self.assertEqual(self.engine.live_quotes['BTCUSD']['bid'],100)
            # A still-newer stream quote wins; the previous fallback ages out.
            self.engine.live_quotes['BTCUSD']={'bid':104,'ask':105,'ts':iso(NOW),'market':'CRYPTO'}
            self.assertEqual(self.engine._crypto_market_context(NOW)['market']['BTCUSD']['quote_source'],'STREAM')
            self.assertFalse(self.engine._crypto_market_context(NOW+timedelta(seconds=31))['market']['BTCUSD']['fresh'])

    def test_quiet_coin_keeps_coverage_healthy_but_not_fresh(self):
        with patch('intelligence_engine.utc_now',return_value=NOW):
            result=self.engine.refresh_crypto_context(lambda s,n:[],quotes={
                'BTC/USD':{'bp':102,'ap':103,'t':iso(NOW-timedelta(seconds=90))}})
        row=result['market']['BTCUSD']
        self.assertFalse(row['fresh'])      # trading-side 30 s gate unchanged
        self.assertTrue(row['recent'])
        self.assertEqual((result['fresh_quotes'],result['recent_quotes']),(0,1))

    def test_calendar_retains_future_dates_after_old_rows(self):
        old=[{'at':iso(NOW-timedelta(days=i+2)),'name':str(i),'source':'BLS'} for i in range(40)]
        upcoming=[{'at':'2026-12-07','name':'date only','source':'FOMC'},
                  {'at':iso(NOW+timedelta(hours=2)),'name':'timed','source':'EIA'}]
        rows=upcoming_calendar(old+upcoming,NOW)
        self.assertEqual(rows,upcoming)

if __name__=='__main__':
    unittest.main()
