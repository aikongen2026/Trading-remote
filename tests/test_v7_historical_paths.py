"""Read-only exact-window regression tests for V7 historical plan labels."""
import json
import sqlite3
import tempfile
import time
import unittest
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from trading_intelligence_v6 import iso, stock_samples, readonly
from stock_learning_universe import universe

AT=datetime(2026,12,1,15,0,tzinfo=timezone.utc).timestamp()
NOW=AT+6*86400
G={'minutes':3,'tp':.01,'sl':.005,'trail_activate':0.,'trail_stop':0.}

def row(t, price=100., *, stamp=None):
    return {'t':iso(t) if stamp is None else stamp,'o':price,'h':price+.1,
            'l':price-.1,'c':price,'v':100.}

def init(root):
    path=Path(root)/'runtime_audit.sqlite'
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))')
    return path

def store(path,symbol,feed,rows):
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany('INSERT INTO bars VALUES(?,?,?,?)',
                       [(symbol,b['t'],feed,json.dumps(b)) for b in rows])

def candidate(kind='ENTRY'):
    held={'avg_entry':100.,'peak':100.,'minutes':3} if kind=='EXIT' else None
    return (AT-1,AT,kind,[1.],dict(G),12.,held)

class ExactV7HistoryTests(unittest.TestCase):
    def test_old_stock_window_survives_recent_4800_bar_cap(self):
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'GLD','iex',[row(AT+i*60) for i in range(3)])
            store(path,'GLD','iex',[row(AT+3600+i*60) for i in range(4801)])
            original=path.read_bytes()
            selection=universe(root,NOW,('GLD',))
            sink={'candidates':{('STOCK','GLD'):[candidate()]},
                  'groups':{'STOCK':{'ENTRY':[],'EXIT':[]}},'coverage':{'STOCK':Counter()}}
            _,meta=stock_samples(root,NOW,stock_selection=selection,v7_sink=sink)
            self.assertFalse(meta['partial'])
            self.assertEqual(len(sink['groups']['STOCK']['ENTRY']),1)
            self.assertEqual(sink['groups']['STOCK']['ENTRY'][0][0],AT-1)
            self.assertEqual(sink['coverage']['STOCK']['ENTRY_selected'],1)
            self.assertEqual(path.read_bytes(),original)

    def test_older_crypto_path_uses_archive_not_rolling_tail(self):
        from v7_plan_learning import crypto_paths
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'BTC/USD','crypto',[row(AT+i*60) for i in range(3)])
            store(path,'BTC/USD','crypto',[row(AT+3600+i*60) for i in range(4801)])
            original=path.read_bytes()
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate('EXIT')]},
                              NOW,{},groups,coverage)
            self.assertFalse(meta['partial'])
            self.assertEqual(len(groups['EXIT']),1)
            self.assertEqual(coverage['EXIT_selected'],1)
            self.assertEqual(path.read_bytes(),original)

    def test_missing_archive_minute_not_replaced_by_other_feed_or_rolling(self):
        from v7_plan_learning import crypto_paths
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'BTC/USD','crypto',[row(AT),row(AT+120)])
            store(path,'BTC/USD','sip',[row(AT+60)])
            history={'BTC/USD':[row(AT+i*60) for i in range(3)]}
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},
                              NOW,history,groups,coverage)
            self.assertFalse(meta['partial'])
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(coverage['ENTRY_missing'],1)

    def test_conflicting_archive_aliases_are_missing_not_last_wins(self):
        from v7_plan_learning import crypto_paths
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'BTC/USD','crypto',[row(AT+i*60) for i in range(3)])
            store(path,'BTCUSD','crypto',[row(AT+60,101.,stamp=iso(AT+60).replace('+00:00','Z'))])
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},
                              NOW,{},groups,coverage)
            self.assertFalse(meta['partial'])
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(coverage['ENTRY_missing'],1)

    def test_memory_refusal_is_partial_and_does_not_label(self):
        from v7_plan_learning import label_archived_symbol
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'GLD','iex',[row(AT+i*60) for i in range(3)])
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            deadline=time.monotonic()+5
            with closing(readonly(path,deadline)) as db:
                complete=label_archived_symbol(db,('GLD',),'iex',[candidate()],
                    NOW,groups,coverage,deadline=deadline,memory_ok=lambda:False)
            self.assertFalse(complete)
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(coverage['ENTRY_selected'],0)

    def test_new_archive_reader_requests_one_refit_without_changing_schedule(self):
        from unittest.mock import patch
        from ai_training_worker import tick
        from trading_intelligence_v6 import VERSION,MODEL_FILE
        from stock_learning_universe import PLAN
        from v7_plan_learning import SCHEMA,PATH_READER,SAMPLING_PLAN
        from v7_historical_replay import REPLAY_SCHEMA,REPLAY_COVERAGE_PLAN
        from v7_signal_intelligence import SIGNAL_SCHEMA
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,
                'last_update':iso(NOW),'market_chart_universe':{'stock_symbols':['GLD']}}))
            old={'version':VERSION,'asof':iso(NOW-60),'trained_models':1,
                 'sources':{'stock':{'sampling_plan':PLAN},
                            'v7_plan_learning':{'schema':SCHEMA,'sampling_plan':SAMPLING_PLAN},
                            'v7_replay':{'schema':REPLAY_SCHEMA,'coverage_plan':REPLAY_COVERAGE_PLAN,'signal_research':{'schema':SIGNAL_SCHEMA}}}}
            (root/MODEL_FILE).write_text(json.dumps(old))
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':False}):
                self.assertEqual(tick(root,NOW)['state'],'STORAGE_DEFERRED')
                from v7_multistrategy import SCHEMA as MULTISTRATEGY_SCHEMA
                old['sources']['v7_multistrategy']={'schema':MULTISTRATEGY_SCHEMA}
                old['sources']['v7_plan_learning']['path_reader']=PATH_READER
                (root/MODEL_FILE).write_text(json.dumps(old))
                self.assertEqual(tick(root,NOW)['state'],'CURRENT')

    def test_zero_volume_is_missing(self):
        from v7_plan_learning import label_archived_symbol
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            rows=[row(AT+i*60) for i in range(3)]
            rows[1]['v']=0.
            store(path,'GLD','iex',rows)
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            deadline=time.monotonic()+5
            with closing(readonly(path,deadline)) as db:
                self.assertTrue(label_archived_symbol(db,('GLD',),'iex',[candidate()],
                    NOW,groups,coverage,deadline=deadline))
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(coverage['ENTRY_missing'],1)

    def test_matching_duplicate_utc_spellings_are_not_conflicts(self):
        from v7_plan_learning import label_archived_symbol
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'GLD','iex',[row(AT+i*60) for i in range(3)])
            store(path,'GLD','iex',[row(AT+60,stamp=iso(AT+60).replace('+00:00','Z'))])
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            deadline=time.monotonic()+5
            with closing(readonly(path,deadline)) as db:
                self.assertTrue(label_archived_symbol(db,('GLD',),'iex',[candidate()],
                    NOW,groups,coverage,deadline=deadline))
            self.assertEqual(len(groups['ENTRY']),1)
            self.assertEqual(coverage['ENTRY_selected'],1)

    def test_mismatched_payload_timestamp_is_missing(self):
        from v7_plan_learning import label_archived_symbol
        with tempfile.TemporaryDirectory() as root:
            path=init(root)
            store(path,'GLD','iex',[row(AT+i*60) for i in range(3)])
            with closing(sqlite3.connect(path)) as db, db:
                db.execute('UPDATE bars SET payload=? WHERE ts=?',
                           (json.dumps(row(AT+180)),iso(AT+60)))
            groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
            deadline=time.monotonic()+5
            with closing(readonly(path,deadline)) as db:
                self.assertTrue(label_archived_symbol(db,('GLD',),'iex',[candidate()],
                    NOW,groups,coverage,deadline=deadline))
            self.assertEqual(groups['ENTRY'],[])
            self.assertEqual(coverage['ENTRY_missing'],1)

    def test_crypto_reference_mark_preserves_strict_missing_with_zero_volume_or_gap(self):
        from v7_plan_learning import crypto_paths
        for problem in ('zero_volume','interior_gap','missing_endpoint','conflict'):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as root:
                path=init(root)
                rows=[row(AT),row(AT+60),row(AT+120,101.)]
                if problem=='zero_volume':
                    rows[1]['v']=0.
                elif problem=='interior_gap':
                    rows.pop(1)
                elif problem=='missing_endpoint':
                    rows.pop()
                store(path,'BTC/USD','crypto',rows)
                if problem=='conflict':
                    store(path,'BTCUSD','crypto',[row(AT+60,102.)])
                before=path.read_bytes()
                groups={'ENTRY':[],'EXIT':[]};coverage=Counter()
                meta=crypto_paths(root,{('CRYPTO','BTCUSD'):[candidate()]},
                                  NOW,{},groups,coverage)
                self.assertFalse(meta['partial'])
                self.assertEqual(coverage['ENTRY_selected'],1)
                self.assertEqual(coverage['ENTRY_missing'],1)
                self.assertEqual(groups['ENTRY'],[])
                reference=meta['indicative_reference']
                self.assertFalse(reference['order_authority'])
                self.assertFalse(reference['auto_promotion'])
                entry=reference['ENTRY']
                self.assertEqual(entry['selected'],1)
                self.assertEqual(entry['strict_missing_reasons'][problem],1)
                if problem in ('zero_volume','interior_gap'):
                    self.assertEqual(entry['measured'],1)
                    self.assertAlmostEqual(entry['mean_net_bps'],88.)
                else:
                    self.assertEqual(entry['measured'],0)
                    self.assertIsNone(entry['mean_net_bps'])
                self.assertEqual(path.read_bytes(),before)
