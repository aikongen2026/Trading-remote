"""Short REST reuse is isolated from broker exposure and quote validity."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from quote_fallback import FlatQuoteFallback, priority_symbols
from crypto_universe_research import AlpacaReadSource, ResearchDeferred, QUOTES_URL, MAX_SCAN_BYTES
from resource_policy import stream_quotes_first


def quote(at, bid=99, ask=100):
    return {'bp':bid,'ap':ask,'t':datetime.fromtimestamp(at,timezone.utc).isoformat()}


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.at=1796640000.
        self.clock=0.
        self.cache=FlatQuoteFallback(clock=lambda:self.clock,wall=lambda:self.at+self.clock)
        self.symbols=['AAA','BBB']
        self.cache.prepare(('iex','REGULAR'),self.symbols,[],20)

    def test_repeat_flat_requests_reuse_original_fresh_timestamp(self):
        old=quote(self.at)
        rest=Mock(return_value={'AAA':old,'BBB':quote(self.at)})
        self.assertEqual(self.cache.fetch(self.symbols,rest)['AAA'],old)
        self.clock=1.
        self.assertEqual(self.cache.fetch(self.symbols,rest)['AAA'],old)
        self.clock=2.
        self.cache.fetch(self.symbols,rest)
        self.assertEqual(rest.call_count,1)
        self.clock=3.
        self.cache.fetch(self.symbols,rest)
        self.assertEqual(rest.call_count,2)
        self.assertEqual(self.cache.summary()['reused_fresh_symbols'],4)

    def test_stale_missing_or_invalid_is_never_reused_as_quote(self):
        for response in ({}, {'AAA':quote(self.at-60)}, {'AAA':quote(self.at+60)},
                         {'AAA':quote(self.at,bid=101,ask=100)}):
            self.cache.prepare(('iex','REGULAR',self.clock),['AAA'],[],20)
            rest=Mock(return_value=response)
            self.cache.fetch(['AAA'],rest)
            self.clock+=1.
            self.assertEqual(self.cache.fetch(['AAA'],rest),{})
            self.assertEqual(rest.call_count,1)

    def test_quote_aging_out_is_refetched_before_reuse(self):
        rest=Mock(return_value={'AAA':quote(self.at-19)})
        self.cache.fetch(['AAA'],rest)
        self.clock=2.
        self.cache.fetch(['AAA'],rest)
        self.assertEqual(rest.call_count,2)

    def test_priority_and_scope_changes_bypass_cached_values(self):
        rest=Mock(side_effect=lambda ss:{s:quote(self.at+self.clock) for s in ss})
        self.cache.fetch(self.symbols,rest)
        self.clock=1.
        self.cache.prepare(('iex','REGULAR'),self.symbols,['AAA'],20)
        self.cache.fetch(self.symbols,rest)
        rest.assert_called_with(['AAA'])
        self.cache.prepare(('overnight','OVERNIGHT'),self.symbols,[],20)
        self.cache.fetch(self.symbols,rest)
        rest.assert_called_with(self.symbols)
        self.cache.prepare(('overnight','OVERNIGHT'),self.symbols,self.symbols,20)
        self.cache.fetch(self.symbols,rest)
        rest.assert_called_with(self.symbols)
        self.assertEqual(self.cache.summary()['cached_entries'],0)

    def test_stream_first_and_budget_benchmark(self):
        # 60 one-second polls, one batch, same returned quote source.
        import threading
        engine=SimpleNamespace(lock=threading.Lock(),live_quotes={})
        rest=Mock(side_effect=lambda ss:{s:quote(self.at+self.clock) for s in ss})
        # Stream helper sees no stream quote, so no fixture wall-clock mismatch.
        for i in range(60):
            self.clock=float(i)
            stream_quotes_first(self.symbols,engine,20,lambda ss:self.cache.fetch(ss,rest))
        self.assertEqual(rest.call_count,20)
        self.assertEqual(self.cache.summary()['reused_fresh_symbols'],80)
        self.assertEqual(self.cache.summary()['rest_calls'],20)

    def test_exception_does_not_reuse_failed_request_and_bound_is_fail_safe(self):
        rest=Mock(side_effect=OSError('fixture'))
        with self.assertRaises(OSError):
            self.cache.fetch(['AAA'],rest)
        with self.assertRaises(OSError):
            self.cache.fetch(['AAA'],rest)
        self.assertEqual(rest.call_count,2)
        symbols=['S%d'%i for i in range(513)]
        self.cache.prepare(('iex','REGULAR'),symbols,[],20)
        rest=Mock(return_value={'S0':quote(self.at)})
        self.cache.fetch(['S0'],rest)
        self.cache.fetch(['S0'],rest)
        self.assertEqual(rest.call_count,2)
        self.assertEqual(self.cache.summary()['cached_entries'],0)

    def test_exposure_priority_includes_positions_orders_intents_and_unknown(self):
        guard=Mock()
        guard.entry_blocked.side_effect=lambda m,s:s=='CCC'
        guard.get_exit.side_effect=lambda m,s:{'pending':True} if s=='DDD' else None
        symbols=['AAA','BBB','CCC','DDD','EEE','FFF','BTC/USD']
        positions=[{'symbol':'AAA','qty':'1'},{'symbol':'BTCUSD','qty':'1'}]
        orders=[{'symbol':'BBB','legs':[{'symbol':'EEE'}]}]
        plans={'STOCK:FFF':{}}
        p=priority_symbols('STOCK',symbols,broker_fresh=True,positions=positions,
                           open_orders=orders,plans=plans,guard=guard)
        self.assertEqual(set(p),set(symbols))
        kwargs={'positions':[], 'open_orders':[], 'plans':{},'guard':guard}
        self.assertEqual(set(priority_symbols('STOCK',symbols,broker_fresh=False,**kwargs)),set(symbols))
        self.assertEqual(set(priority_symbols('STOCK',symbols,broker_fresh=True,
                         **{**kwargs,'open_orders':[{'legs':[{}]}]})),set(symbols))
        self.assertEqual(set(priority_symbols('STOCK',symbols,broker_fresh=True,**kwargs)),{'CCC','DDD'})

    def test_budget_denial_and_byte_budget_are_distinct_without_network(self):
        cfg=SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets',key='dummy',secret='dummy')
        budget=Mock()
        budget.try_before.return_value=False
        with AlpacaReadSource(cfg,budget) as source:
            source.session.get=Mock(side_effect=AssertionError('no network'))
            with self.assertRaisesRegex(ResearchDeferred,'^API_BUDGET_RESERVED$'):
                source.get(QUOTES_URL,{})
            budget.try_before.assert_called_once_with(QUOTES_URL,reserve=20)
            source.bytes=MAX_SCAN_BYTES
            with self.assertRaisesRegex(ResearchDeferred,'^SCAN_BYTE_BUDGET$'):
                source.get(QUOTES_URL,{})
            self.assertEqual(budget.try_before.call_count,1)
            source.session.get.assert_not_called()


if __name__=='__main__':
    unittest.main()
