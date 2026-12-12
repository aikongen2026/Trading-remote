import tempfile
import time
import unittest
from collections import Counter
from unittest.mock import patch

from v7_history_recovery import Recovery,window_index,compatible,fetch_alpaca_window
from tests.test_v7_historical_paths import AT,NOW,row,candidate,init,store
from v7_plan_learning import stock_paths,crypto_paths
from research_archive import archive_bars,inventory


class HistoryRecoveryTests(unittest.TestCase):
    def test_existing_rest_archive_supplies_whole_crypto_path(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT+i*60) for i in range(3)]
            store(path,'BTC/USD','crypto',[rows[0],rows[2]])
            archive_bars(root,{'BTC/USD':rows},'crypto_rest_backfill',now=NOW)
            recovery=Recovery(root,NOW)
            groups={'ENTRY':[],'EXIT':[]};cov=Counter()
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},
                              NOW,{},groups,cov,recovery=recovery)
            self.assertFalse(meta['partial'])
            self.assertEqual(len(groups['ENTRY']),1)
            self.assertEqual(recovery.counts['existing_rest_archive_complete'],1)


    def test_cached_crypto_gap_can_use_later_complete_rest_archive_without_network(self):
        from research_archive import append
        for empty in (False, True):
            with self.subTest(empty=empty), tempfile.TemporaryDirectory() as root:
                path=init(root)
                rows=[row(AT+i*60) for i in range(3)]
                store(path,'BTC/USD','crypto',[rows[0],rows[2]])
                before=path.read_bytes()
                key=f'crypto:BTC/USD:{int(AT)}:3'
                append(root,'v7_price_window',key,
                       {'feed':'crypto','symbol':'BTC/USD','start':int(AT),
                        'minutes':3,'bars':[] if empty else rows[:2]},
                       immutable=True,now=NOW-60)
                archive_bars(root,{'BTC/USD':rows},'crypto_rest_backfill',now=NOW)
                recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
                groups={'ENTRY':[],'EXIT':[]};cov=Counter()
                crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},NOW,{},
                             groups,cov,recovery=recovery)
                self.assertEqual(cov['ENTRY_selected'],1)
                self.assertEqual(cov['ENTRY_missing'],0)
                self.assertEqual(len(groups['ENTRY']),1)
                self.assertAlmostEqual(groups['ENTRY'][0][2],-12.)
                self.assertEqual(groups['ENTRY'][0][3],'TIMEOUT')
                self.assertEqual(recovery.counts['queued'],0)
                self.assertEqual(path.read_bytes(),before)
                self.assertEqual(inventory(root)['records']['v7_price_window'],1)

    def test_cached_crypto_conflicts_and_zero_volume_remain_unknown(self):
        from research_archive import append
        for reason in ('primary_conflict','archive_conflict','zero_volume','still_incomplete'):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as root:
                path=init(root)
                rows=[row(AT+i*60) for i in range(3)]
                store(path,'BTC/USD','crypto',[rows[0],rows[2]])
                cached={
                    'primary_conflict':[row(AT,101.)],
                    'archive_conflict':[rows[0],row(AT+60,101.)],
                    'zero_volume':[rows[0],dict(rows[1],v=0.)],
                    'still_incomplete':rows[:1],
                }[reason]
                append(root,'v7_price_window',f'crypto:BTC/USD:{int(AT)}:3',
                       {'feed':'crypto','symbol':'BTC/USD','start':int(AT),
                        'minutes':3,'bars':cached},immutable=True,now=NOW-60)
                archive_bars(root,{'BTC/USD':rows[:1] if reason=='still_incomplete' else rows},
                             'crypto_rest_backfill',now=NOW)
                recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
                groups={'ENTRY':[],'EXIT':[]};cov=Counter()
                crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},NOW,{},
                             groups,cov,recovery=recovery)
                self.assertEqual(cov['ENTRY_selected'],1)
                self.assertEqual(cov['ENTRY_missing'],1)
                self.assertEqual(groups['ENTRY'],[])
                self.assertEqual(recovery.counts['queued'],0)

    def test_exact_provider_replay_and_cached_reuse(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT+i*60) for i in range(3)]
            store(path,'GLD','iex',[rows[0],rows[2]])
            before=path.read_bytes()
            calls=[]
            def fetch(feed,symbol,at,n):
                calls.append((feed,symbol,at,n))
                return rows
            for iteration in range(2):
                recovery=Recovery(root,NOW,fetch)
                groups={'STOCK':{'ENTRY':[],'EXIT':[]},'CRYPTO':{'ENTRY':[],'EXIT':[]}}
                coverage={'STOCK':Counter(),'CRYPTO':Counter()}
                meta=stock_paths(root,{('STOCK','GLD'):[candidate()]},NOW,
                                 groups['STOCK'],coverage['STOCK'],recovery=recovery)
                self.assertFalse(meta['partial'])
                with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                     patch('render_usage_guard.read_usage',return_value={'policy':'NORMAL'}):
                    recovery.apply(groups,coverage)
                self.assertEqual(len(groups['STOCK']['ENTRY']),1)
                self.assertEqual(coverage['STOCK']['ENTRY_selected'],1)
                self.assertEqual(coverage['STOCK']['ENTRY_missing'],0)
            self.assertEqual(calls,[('iex','GLD',AT,3)])
            self.assertEqual(path.read_bytes(),before)
            self.assertEqual(inventory(root)['records']['v7_price_window'],1)

    def test_no_provider_on_conflicts_or_zero_volume(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT+i*60) for i in range(3)]
            rows[0]['v']=0
            store(path,'GLD','iex',[rows[0],rows[2]])
            recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
            groups={'ENTRY':[],'EXIT':[]};cov=Counter()
            stock_paths(root,{('STOCK','GLD'):[candidate()]},NOW,groups,cov,recovery=recovery)
            self.assertEqual(cov['ENTRY_missing'],1)
            self.assertEqual(recovery.counts['queued'],0)
            rows=[row(AT+i*60) for i in range(3)]
            observed=window_index([rows[0]],AT,3,NOW)
            rows[0]=row(AT,101.)
            self.assertIsNone(compatible(window_index(rows,AT,3,NOW),observed,AT,3))

    def test_usage_and_memory_guard(self):
        with tempfile.TemporaryDirectory() as root:
            recovery=Recovery(root,NOW,lambda *args:self.fail('unexpected fetch'))
            recovery.offer('iex','GLD',candidate(),{},time.monotonic()+5)
            self.assertEqual(recovery.counts['queued'],1)
            with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                 patch('render_usage_guard.read_usage',return_value={'policy':'HARD'}):
                self.assertEqual(recovery.apply({}, {})['deferred'],1)

    def test_incomplete_response_cached_without_label(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT+i*60) for i in range(3)]
            store(path,'GLD','iex',[rows[0]])
            calls=[]
            for i in range(2):
                recovery=Recovery(root,NOW,lambda *args:(calls.append(args) or rows[:1]))
                groups={'STOCK':{'ENTRY':[],'EXIT':[]}}
                coverage={'STOCK':Counter()}
                stock_paths(root,{('STOCK','GLD'):[candidate()]},NOW,
                            groups['STOCK'],coverage['STOCK'],recovery=recovery)
                with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                     patch('render_usage_guard.read_usage',return_value={'policy':'NORMAL'}):
                    recovery.apply(groups,coverage)
                self.assertEqual(coverage['STOCK']['ENTRY_missing'],1)
                self.assertFalse(groups['STOCK']['ENTRY'])
            self.assertEqual(len(calls),1)

    def test_provider_is_exact_data_only_and_reserved(self):
        from types import SimpleNamespace
        from trading_bot import AlpacaRest
        cfg=SimpleNamespace(paper=True,trading_base='https://paper-api.alpaca.markets',
                            data_base='https://data.alpaca.markets',key='fixture',secret='fixture')
        with patch.object(AlpacaRest,'_api_budget',object()), \
             patch.object(AlpacaRest,'_req',return_value={'bars':{'GLD':[]}}) as req, \
             patch('v7_history_recovery.time.time',return_value=NOW):
            self.assertEqual(fetch_alpaca_window(cfg,'iex','GLD',int(AT),3),[])
            args,kw=req.call_args
            self.assertEqual(args,('GET','https://data.alpaca.markets/v2/stocks/bars'))
            self.assertEqual(kw['params']['feed'],'iex')
            self.assertEqual(kw['params']['adjustment'],'raw')
            self.assertEqual(kw['params']['limit'],4)
            self.assertEqual(kw['budget_reserve'],20)
            with self.assertRaises(ValueError):
                fetch_alpaca_window(cfg,'sip','GLD',int(AT),3)
            cfg.paper=False
            with self.assertRaises(ValueError):
                fetch_alpaca_window(cfg,'iex','GLD',int(AT),3)
            self.assertEqual(req.call_count,1)

    def test_recovery_reports_exact_reason_without_weakening_label_gate(self):
        scenarios=('empty','gap','zero_volume','conflict')
        for reason in scenarios:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as root:
                path=init(root)
                rows=[row(AT+i*60) for i in range(3)]
                store(path,'GLD','iex',[rows[0]])
                response={
                    'empty':[],
                    'gap':rows[:2],
                    'zero_volume':[rows[0],dict(rows[1],v=0.),rows[2]],
                    'conflict':[row(AT,101.),rows[1],rows[2]],
                }[reason]
                calls=[]
                for phase in ('provider','cached'):
                    recovery=Recovery(root,NOW,lambda *args:(calls.append(args) or response))
                    groups={'STOCK':{'ENTRY':[],'EXIT':[]}}
                    coverage={'STOCK':Counter()}
                    stock_paths(root,{('STOCK','GLD'):[candidate()]},NOW,
                        groups['STOCK'],coverage['STOCK'],recovery=recovery)
                    with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                         patch('render_usage_guard.read_usage',return_value={'policy':'NORMAL'}):
                        recovery.apply(groups,coverage)
                    self.assertEqual(coverage['STOCK']['ENTRY_missing'],1)
                    self.assertFalse(groups['STOCK']['ENTRY'])
                    self.assertEqual(recovery.counts[phase+'_reject_'+reason],1)
                self.assertEqual(len(calls),1)
