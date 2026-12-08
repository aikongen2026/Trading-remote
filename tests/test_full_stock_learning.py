"""Full-universe training and historical sampling regressions."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from stock_learning_universe import universe, sample_journal, PLAN
from trading_intelligence_v6 import JOURNAL_FIELDS, JFEATURES, iso, stock_samples, journal_samples
from decision_plan_evidence import review_stock_paths

NOW = datetime(2026,12,7,20,0,tzinfo=timezone.utc).timestamp()
AT = datetime(2026,12,3,16,0,tzinfo=timezone.utc).timestamp()


def status(root, symbols):
    Path(root,'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,
        'last_update':iso(NOW),'market_chart_universe':{'stock_symbols':symbols,'crypto_symbols':['BTC/USD']}}))


def seed_journal(root):
    path=Path(root,'learning_v3.sqlite')
    cols=['id INTEGER PRIMARY KEY','ts','symbol','market','signal','price','position_qty',
          'event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action',
          'expected_value_bps','take_profit_pct','stop_loss_pct','bot_version']
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE decisions('+','.join(cols)+')')
        db.execute('CREATE INDEX idx_decisions_sym_ts ON decisions(symbol,ts)')
        rows=[]
        for i,s in enumerate(('GLD','TLT','XLP','SPY')):
            for j in range(2):
                # Earliest observation has no label; do not select the later winner.
                rows.append([i*10+j+1,iso(AT+j*60),s,'STOCK',1,100,0,'SNAPSHOT',1,
                    *([1.]*len(JFEATURES)),None if j==0 else .01,None if j==0 else .01,
                    'WAIT_EDGE',4,.01,.02,'v4.1'])
            rows.append([i*10+3,iso(AT+120),s,'STOCK',-1,100,1,'SNAPSHOT',1,
                *([1.]*len(JFEATURES)),None,-.01,'HOLD',4,.01,.02,'v4.1'])
        db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in cols)+')',rows)
    return path


def seed_bars(root, symbols):
    path=Path(root,'runtime_audit.sqlite')
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))')
        for s in symbols:
            for i in range(-65,61):
                b={'t':iso(AT+i*60),'o':100.,'h':101.2,'l':99.8,'c':100.1,'v':100.}
                db.execute('INSERT INTO bars VALUES(?,?,?,?)',(s,b['t'],'iex',json.dumps(b)))
    return path


class FullStockLearningTests(unittest.TestCase):
    def test_engine_universe_includes_all_configured_and_discovered_symbols(self):
        with tempfile.TemporaryDirectory() as root:
            symbols=['GLD','TLT','XLP','SPY','ABC']+[f'S{i}' for i in range(75)]
            status(root,symbols+['SPY','BTC/USD'])
            actual,meta=universe(root,NOW,('QQQ',))
            self.assertEqual(set(actual),set(symbols))
            self.assertEqual(meta['universe_source'],'engine_stock_universe')
            self.assertFalse(meta['universe_truncated'])

    def test_older_regular_session_candidates_and_held_samples_no_label_selection(self):
        with tempfile.TemporaryDirectory() as root:
            path=seed_journal(root)
            before=path.read_bytes()
            symbols=('GLD','TLT','XLP')
            rows,meta=sample_journal(path,NOW,symbols,JOURNAL_FIELDS)
            self.assertEqual(meta['symbols_read'],3)
            self.assertEqual(meta['entry_rows'],3)
            self.assertEqual(meta['held_rows'],3)
            self.assertTrue(all(r['outcome_60m'] is None for r in rows))
            self.assertFalse(meta['partial'])
            self.assertEqual(path.read_bytes(),before)

    def test_deferred_journal_is_explicit(self):
        with tempfile.TemporaryDirectory() as root:
            rows,meta=sample_journal(seed_journal(root),NOW,('GLD',),JOURNAL_FIELDS,
                                    memory_ok=lambda:False)
            self.assertEqual(rows,[])
            self.assertTrue(meta['partial'])

    def test_full_stock_price_training_reads_noncore_symbols(self):
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD','TLT','XLP','ABC'])
            path=seed_bars(root,['GLD','TLT','XLP'])
            before=path.read_bytes()
            rows,meta=stock_samples(root,NOW)
            self.assertEqual(meta['sampling_plan'],PLAN)
            self.assertEqual(set(meta['symbols']),{'GLD','TLT','XLP','ABC'})
            self.assertGreater(len(rows),0)
            self.assertEqual(meta['symbols']['ABC']['bars'],0)
            self.assertFalse(meta['partial'])
            self.assertEqual(path.read_bytes(),before)

    def test_v7_plan_reuses_earliest_compatible_record_even_without_old_mark(self):
        from collections import Counter
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD'])
            journal=seed_journal(root)
            bars=seed_bars(root,['GLD'])
            ctx={'configured_hold_limit_sec':1800,'quote_feed':'iex','bar_feed':'iex',
                 'bar_timeframe':'1Min','trail_activate_pct':0.,'trail_stop_pct':0.,
                 'plan_source':'planned_entry'}
            with sqlite3.connect(journal) as db:
                for col in ('context_json','avg_entry','held_sec','peak_price'):
                    db.execute('ALTER TABLE decisions ADD COLUMN '+col)
                db.execute("UPDATE decisions SET context_json=? WHERE symbol='GLD'",
                           (json.dumps(ctx),))
                db.execute("UPDATE decisions SET context_json=?,avg_entry=100,held_sec=60,peak_price=100 WHERE id=3",
                           (json.dumps({**ctx,'plan_source':'saved_entry'}),))
            before=(journal.read_bytes(),bars.read_bytes())
            sink={'candidates':{},'groups':{'STOCK':{'ENTRY':[],'EXIT':[]}},
                  'coverage':{'STOCK':Counter()}}
            selection=universe(root,NOW)
            _,meta=journal_samples(root,NOW,stock_selection=selection,v7_sink=sink)
            self.assertEqual(sink['metadata']['selected'],2)
            stock_samples(root,NOW,stock_selection=selection,v7_sink=sink)
            entry=sink['groups']['STOCK']['ENTRY']
            exit=sink['groups']['STOCK']['EXIT']
            self.assertEqual(entry[0][0],AT)
            self.assertAlmostEqual(entry[0][2],99.)
            self.assertEqual(entry[0][3],'TARGET')
            self.assertAlmostEqual(exit[0][2],-100.)
            self.assertEqual((journal.read_bytes(),bars.read_bytes()),before)

    def test_v7_recovers_historical_plan_in_existing_journal_and_bars(self):
        from collections import Counter
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD'])
            journal=seed_journal(root)
            bars=seed_bars(root,['GLD'])
            ctx={'configured_hold_limit_sec':1800,'quote_feed':'iex','bar_feed':'iex',
                 'bar_timeframe':'1Min',
                 'probability_model':'directional_calibration_with_unvalidated_barrier_prior',
                 'debug':{'dynamic_tp_pct':.01,'dynamic_sl_pct':.005}}
            with sqlite3.connect(journal) as db:
                for col in ('context_json','avg_entry','held_sec','peak_price'):
                    db.execute('ALTER TABLE decisions ADD COLUMN '+col)
                db.execute("UPDATE decisions SET context_json=?,bot_version=?,stop_loss_pct=.005 WHERE symbol='GLD'",
                           (json.dumps(ctx),'4.20.1+aba730d'))
            before=(journal.read_bytes(),bars.read_bytes())
            sink={'candidates':{},'groups':{'STOCK':{'ENTRY':[],'EXIT':[]}},
                  'coverage':{'STOCK':Counter()}}
            selection=universe(root,NOW)
            journal_samples(root,NOW,stock_selection=selection,v7_sink=sink)
            self.assertEqual(sink['metadata']['selected'],1)
            self.assertGreater(sink['metadata']['counts']['STOCK_entry_geometry_reconstructed'],0)
            stock_samples(root,NOW,stock_selection=selection,v7_sink=sink)
            entry=sink['groups']['STOCK']['ENTRY']
            self.assertEqual(len(entry),1)
            self.assertEqual(entry[0][0],AT)
            self.assertEqual((journal.read_bytes(),bars.read_bytes()),before)

    def test_v7_paths_use_entire_runtime_universe(self):
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD','TLT','SPY'])
            seed_bars(root,['GLD','TLT'])
            ordered=[(AT,i,'STOCK',s,'SNAPSHOT','edge_blocked',12.,
                      {'take_profit_pct':.01,'stop_loss_pct':.02})
                     for i,s in enumerate(('GLD','TLT'))]
            result=review_stock_paths(ordered,root,NOW)
            self.assertEqual(result['opportunities'],2)
            self.assertEqual(result['variants']['immediate_45m']['measured'],2)
            self.assertFalse(result['order_authority'])

    def test_existing_training_sample_includes_broader_stock_cohort(self):
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD','TLT','XLP'])
            seed_journal(root)
            groups,meta=journal_samples(root,NOW)
            self.assertEqual(meta['stock_coverage']['symbols_planned'],3)
            self.assertEqual(meta['stock_coverage']['held_rows'],3)
            self.assertGreater(len(groups['STOCK_EXIT']),0)

    def test_pinned_universe_survives_status_update_during_fit(self):
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD','TLT','XLP'])
            pinned=universe(root,NOW)
            status(root,['SPY'])
            seed_bars(root,['GLD','TLT','XLP','SPY'])
            _,meta=stock_samples(root,NOW,stock_selection=pinned)
            self.assertEqual(set(meta['symbols']),{'GLD','TLT','XLP'})
            self.assertEqual(meta['universe_source'],'engine_stock_universe')

    def test_dense_window_probe_has_fixed_cap_and_no_label_search(self):
        from stock_learning_universe import PROBE_LIMIT
        with tempfile.TemporaryDirectory() as root:
            path=seed_journal(root)
            with sqlite3.connect(path) as db:
                db.execute("DELETE FROM decisions WHERE symbol='GLD'")
                for i in range(PROBE_LIMIT+10):
                    db.execute("INSERT INTO decisions VALUES("+','.join('?' for _ in range(25))+")",
                        [100+i,iso(AT+i),'GLD','STOCK',1,100,0,'SNAPSHOT',1,
                         *([1.]*len(JFEATURES)),None if i==0 else .01,None,'WAIT_EDGE',4,.01,.02,'v4.1'])
            rows,meta=sample_journal(path,NOW,('GLD',),JOURNAL_FIELDS)
            self.assertEqual(meta['probe_capped_windows'],1)
            self.assertEqual(meta['probed_rows'],PROBE_LIMIT)
            self.assertEqual(meta['entry_rows'],1)
            self.assertIsNone(rows[0]['outcome_60m'])
            self.assertFalse(meta['partial'])

    def test_exact_broker_fill_anchors_held_sample_not_sale_or_manual_order(self):
        from broker_entry_samples import held_samples
        with tempfile.TemporaryDirectory() as root:
            journal=seed_journal(root)
            archive=Path(root,'broker_history.sqlite')
            with sqlite3.connect(archive) as db:
                db.execute('CREATE TABLE activities(id TEXT PRIMARY KEY,payload TEXT)')
                db.execute('CREATE TABLE orders(id TEXT PRIMARY KEY,payload TEXT)')
                for i,symbol in enumerate(('GLD','TLT','XLP')):
                    oid=f'order-{i}'
                    a={'id':f'fill-{i}','activity_type':'FILL','side':'buy','symbol':symbol,
                       'order_id':oid,'qty':'1','transaction_time':iso(AT)}
                    order={'id':oid,'client_order_id':'manual-1' if i==1 else f'tbe-test-{i}',
                           'asset_class':'us_equity','symbol':symbol,'side':'buy',
                           'status':'filled','filled_qty':'1','filled_at':iso(AT+60 if i==2 else AT)}
                    db.execute('INSERT INTO activities VALUES(?,?)',(a['id'],json.dumps(a)))
                    db.execute('INSERT INTO orders VALUES(?,?)',(oid,json.dumps(order)))
            before=(archive.read_bytes(),journal.read_bytes())
            rows,meta=held_samples(root,NOW,JOURNAL_FIELDS)
            self.assertEqual(meta['state'],'SAMPLED')
            self.assertEqual(meta['confirmed_buy_orders'],1)
            self.assertEqual(meta['unmatched_orders'],2)
            self.assertEqual(meta['stock_snapshots'],1)
            self.assertEqual(rows[0]['symbol'],'GLD')
            self.assertEqual(rows[0]['position_qty'],1)
            self.assertEqual((archive.read_bytes(),journal.read_bytes()),before)

    def test_explicit_longer_journal_budget_is_not_silently_clamped_to_eight_seconds(self):
        with tempfile.TemporaryDirectory() as root:
            path=seed_journal(root)
            # A simulated slow disk takes nine seconds before the first probe.
            # Explicitly requested bounded larger budget must remain effective.
            clock=iter([0.,0.,9.,9.,9.,9.,9.,9.,9.,9.,9.,9.,9.,9.,9.,9.])
            with patch('stock_learning_universe.time.monotonic',side_effect=lambda:next(clock,9.)):
                rows,meta=sample_journal(path,NOW,('GLD',),JOURNAL_FIELDS,time_budget=30.)
            self.assertFalse(meta['partial'])
            self.assertEqual(meta['entry_rows'],1)
            self.assertEqual(meta['held_rows'],1)

    def test_new_training_plan_requests_fit_without_waiting_six_hours(self):
        from ai_training_worker import tick
        from trading_intelligence_v6 import MODEL_FILE,VERSION
        with tempfile.TemporaryDirectory() as root:
            status(root,['GLD','TLT'])
            old={'version':VERSION,'asof':iso(NOW-60),'trained_models':1}
            Path(root,MODEL_FILE).write_text(json.dumps(old))
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':False}):
                self.assertEqual(tick(root,NOW)['state'],'STORAGE_DEFERRED')
            old['sources']={'stock':{'sampling_plan':PLAN}}
            Path(root,MODEL_FILE).write_text(json.dumps(old))
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':False}):
                result=tick(root,NOW)
            self.assertEqual(result['state'],'CURRENT')
            self.assertEqual(result['next_due_epoch'],NOW-60+21600)

    def test_only_selected_journal_rows_load_full_feature_projection(self):
        from trading_intelligence_v6 import readonly
        with tempfile.TemporaryDirectory() as root:
            path=seed_journal(root)
            trace=[]
            def traced(path,deadline):
                db=readonly(path,deadline)
                db.set_trace_callback(trace.append)
                return db
            with patch('trading_intelligence_v6.readonly',side_effect=traced):
                rows,meta=sample_journal(path,NOW,('GLD',),JOURNAL_FIELDS)
            self.assertEqual([r['id'] for r in rows],[1,3])
            self.assertEqual(meta.get('hydrated_rows'),2)
            self.assertFalse(meta['partial'])
            wide=[q for q in trace if 'technical,mtf,relative' in q]
            self.assertEqual(len(wide),2)
            self.assertTrue(all('WHERE id=' in q for q in wide))


if __name__=='__main__':
    unittest.main()
