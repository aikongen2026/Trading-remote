import tempfile
import unittest
import sqlite3
from pathlib import Path
from datetime import datetime
from trading_intelligence_v6 import fit,predict,candle_examples,journal_samples,knowledge,train,JFEATURES

BASE=1704067200

class V6Tests(unittest.TestCase):
    def test_fit_learns_and_does_not_train_on_holdout(self):
        rows=[(BASE+i*3600,[float(i%2)],20. if i%2 else -20.,None) for i in range(240)]
        a=fit(rows,['x'])
        self.assertEqual(a['state'],'TRAINED_SHADOW')
        self.assertTrue(a['beats_baseline'])
        self.assertGreater(predict(a['model'],[1]),predict(a['model'],[0]))
        split=datetime.fromisoformat(a['split_utc']).timestamp()
        revised=[(t,x,-r if t>=split else r,s) for t,x,r,s in rows]
        b=fit(revised,['x'])
        self.assertEqual(a['model'],b['model'])
        self.assertEqual(a['payoff_validation']['development_policy'],b['payoff_validation']['development_policy'])
        self.assertEqual(a['payoff_validation']['policies']['payoff']['selected'],b['payoff_validation']['policies']['payoff']['selected'])
        self.assertFalse(b['beats_baseline'])
        self.assertFalse(a['auto_promotion'])

    def test_payoff_research_rejects_cost_sensitive_and_unfamiliar_examples(self):
        from ai_payoff_research import evaluate
        dev=[(BASE+i*60,[0.],10. if i%2 else -50.,None) for i in range(100)]
        hold=[(BASE+86400+i*60,[10. if i==0 else 0.],20.,None) for i in range(30)]
        model={'means':[0.],'scales':[1.]}
        a=evaluate(dev,hold,[.9]*30,model)
        self.assertEqual(a['policies']['fixed']['selected'],30)
        self.assertEqual(a['policies']['payoff']['selected'],0)
        self.assertGreater(a['development_policy']['probability_threshold'],1)
        self.assertEqual(a['outside_support_count'],1)
        self.assertEqual(a['calibration_bins'][0]['count'],30)
        self.assertFalse(a['order_authority'])
        self.assertFalse(a['auto_promotion'])
    def test_feature_drift_and_fixed_technical_challenger(self):
        from ai_payoff_research import feature_audit
        from trading_intelligence_v6 import TECHNICAL_FEATURES
        rows=[]
        for i in range(240):
            x=[float(i%2)]*len(JFEATURES)
            x[JFEATURES.index('global_risk')]=10. if i<168 else 30.
            rows.append((BASE+i*3600,x,30. if i%2 else -20.,None))
        a=fit(rows,JFEATURES)
        self.assertEqual(a['state'],'TRAINED_SHADOW')
        drift=a['feature_support']
        self.assertEqual(drift['outside_any'],a['holdout'])
        self.assertTrue(drift['features']['global_risk']['development_constant'])
        self.assertEqual(drift['features']['global_risk']['holdout_outside_4sigma'],a['holdout'])
        self.assertEqual(drift['features']['technical']['holdout_outside_4sigma'],0)
        c=a['technical_challenger']
        self.assertEqual(c['state'],'TRAINED_SHADOW')
        self.assertEqual(c['split_utc'],a['split_utc'])
        self.assertEqual(c['holdout'],a['holdout'])
        self.assertEqual(c['features'],list(TECHNICAL_FEATURES))
        self.assertEqual(c['feature_support']['outside_any'],0)
        self.assertFalse(c['order_authority'])
        self.assertIsNotNone(c['model'])
    def test_candle_prefix_is_invariant_after_label_horizon(self):
        bars=[{'t':BASE+i*60,'o':100.,'h':100.1,'l':99.9,'c':100.,'v':10.} for i in range(121)]
        later=[{'t':BASE+i*60,'o':110.,'h':112.,'l':108.,'c':111.,'v':999.} for i in range(121,245)]
        short,_=candle_examples(bars,12.)
        long,_=candle_examples(bars+later,12.)
        self.assertEqual(len(short),1)
        self.assertEqual(short[0],long[0])
    def test_read_only_drift_and_crypto_coverage_without_model_or_disk(self):
        import json
        from unittest.mock import patch
        from trading_intelligence_v6 import supervise,MODEL_FILE,SUPERVISOR
        now=BASE+2*86400
        fields=('technical_score','mtf_score','relative_strength','news_score','regime_score','global_risk','intel_score','spread_bps','estimated_rt_cost_bps')
        debug={**{k:0. for k in fields},'quote_age_sec':0.,'global_risk':20.}
        def row(m,d): return {'market':m,'quote_time':now,'pos_qty':0,'signal':1,'debug':d}
        symbols={f'S{i}':row('STOCK',debug) for i in range(10)}
        symbols['BTCUSD']=row('CRYPTO',{**debug,'relative_strength':None})
        symbols['ETHUSD']=row('CRYPTO',debug)
        status={'paper':True,'auth_ok':True,'last_update':now,'symbols':symbols,'symbol_pnl':{'status':'OK'}}
        ai={'version':'older','asof':'2024-01-01T00:00:00+00:00','trained_models':1,
            'models':{'decision_stock':{'model':{'means':[0.]*9,'scales':[1.]*9,'weights':[0.]*9,'bias':0.}}}}
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'status.json').write_text(json.dumps(status));(root/MODEL_FILE).write_text(json.dumps(ai))
            with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':False,'small_research_allowed':False,'remaining_mb':23.9}),patch('memory_runtime.memory_snapshot',return_value={'cgroup_working_set_headroom_bytes':256*1048576}):
                report=supervise(root,now)
            self.assertFalse((root/SUPERVISOR).exists())
            self.assertFalse(report['summary_storage_allowed'])
            self.assertIn('FEATURE_SUPPORT_DRIFT',report['alerts'])
            self.assertIn('MODEL_VERSION_BEHIND',report['alerts'])
            self.assertIn('MODEL_TRAINING_STALE',report['alerts'])
            self.assertEqual(report['predictions']['STOCK']['outside_by_feature']['global_risk'],10)
            self.assertEqual(report['predictions']['CRYPTO']['eligible_for_features'],2)
            self.assertEqual(report['predictions']['CRYPTO']['complete_features'],1)
            self.assertEqual(report['predictions']['CRYPTO']['missing_by_feature']['relative'],1)
            self.assertEqual(report['predictions']['CRYPTO']['scored'],0)
    def test_insufficient_evidence(self):
        a=fit([(BASE,[1.],10.,None)],['x'])
        self.assertIsNone(a['model'])
        self.assertEqual(a['state'],'INSUFFICIENT_EVIDENCE')

    def test_candle_gap_stop_and_target_same_bar(self):
        bars=[{'t':BASE+i*60,'o':100.,'h':100.1,'l':99.9,'c':100.,'v':10.} for i in range(121)]
        bars[61].update(h=110.,l=90.)
        rows,c=candle_examples(bars,12.)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][3],'STOP')
        self.assertEqual(rows[0][2],-12.)
        self.assertEqual(c['STOP'],1)
        rows,c=candle_examples(bars[:70]+bars[71:]+[dict(bars[-1],t=BASE+121*60)],12.)
        self.assertEqual(rows,[])
        self.assertEqual(c['gap'],1)

    def test_journal_is_read_only_and_keeps_missing_labels(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                row=[1,t,'AAPL','STOCK',1,100,0,'SNAPSHOT',1, *([1]*len(JFEATURES)),None,None,'WAIT_EDGE',-4]
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',row)
            before=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['STOCK'],[])
            self.assertEqual(meta['markets']['STOCK']['missing_label'],1)
            self.assertEqual(before,p.read_bytes())

    def test_held_exit_labels_are_separate_and_use_15m_not_entry_60m(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                row=[1,t,'AAPL','STOCK',-1,100,1,'SNAPSHOT',1,*([1]*len(JFEATURES)),.05,-.01,'HOLD',-4]
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',row)
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['STOCK'],[])
            self.assertEqual(len(groups['STOCK_EXIT']),1)
            self.assertEqual(groups['STOCK_EXIT'][0][2],100.)
            self.assertEqual(len(groups['STOCK_EXIT'][0][1]),5)

    def test_held_crypto_exit_is_separate_from_entry_and_uses_15m(self):
        from trading_intelligence_v6 import CRYPTO_TECHNICAL_FEATURES
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                x=[1. if k in CRYPTO_TECHNICAL_FEATURES else None for k in JFEATURES]
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',
                    [1,t,'BTC/USD','CRYPTO',-1,100,0.01,'SNAPSHOT',1,*x,.05,-.01,'HOLD',4])
            original=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['CRYPTO'],[])
            self.assertEqual(groups['CRYPTO_TECH'],[])
            self.assertEqual(len(groups['CRYPTO_EXIT']),1)
            self.assertEqual(groups['CRYPTO_EXIT'][0][2],100.)
            self.assertEqual(len(groups['CRYPTO_EXIT'][0][1]),len(CRYPTO_TECHNICAL_FEATURES))
            self.assertEqual(p.read_bytes(),original)

    def test_report_and_training_empty_sources(self):
        a=knowledge({'BTC/USD':{'selection':{'state':'NO_VALIDATED_CANDIDATE'}}},{})
        self.assertTrue(a['report_available'])
        self.assertEqual(a['current_strategy_results']['BTC/USD'],'NO_VALIDATED_CANDIDATE')
        with tempfile.TemporaryDirectory() as folder:
            result=train(folder,{}, {}, {},now=BASE)
            self.assertEqual(result['trained_models'],0)
            self.assertEqual(len(result['models']),17)
            multi=result['sources']['v7_multistrategy']
            self.assertEqual(set(multi['markets']),{'STOCK','CRYPTO'})
            self.assertFalse(multi['order_authority'])
            self.assertFalse(multi['activation_ready'])
            self.assertFalse(multi['auto_promotion'])
            for market in ('stock','crypto'):
                for kind in ('entry','exit'):
                    replay=result['models']['v7_replay_'+kind+'_'+market]
                    self.assertFalse(replay['order_authority'])
                    self.assertFalse(replay['activation_ready'])
            self.assertEqual(result['models']['exit_crypto']['target'],'exit_mark')
            self.assertFalse(result['models']['exit_crypto']['order_authority'])
            self.assertFalse(result['order_authority'])
            self.assertFalse(result['auto_promotion'])

    def test_technical_cohort_retains_samples_missing_unrelated_features(self):
        from trading_intelligence_v6 import TECHNICAL_FEATURES
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                x=[None if k in ('news','global_risk','regime','composite') else 1. for k in JFEATURES]
                rows=[[1,t,'AAPL','STOCK',1,100,0,'SNAPSHOT',1,*x,.01,None,'WAIT_EDGE',4],
                      [2,t,'MSFT','STOCK',-1,100,1,'SNAPSHOT',1,*x,None,-.01,'HOLD',4]]
                db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',rows)
            original=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['STOCK'],[])
            self.assertEqual(len(groups['STOCK_TECH']),1)
            self.assertEqual(groups['STOCK_TECH'][0][1],[1.]*len(TECHNICAL_FEATURES))
            self.assertEqual(groups['STOCK_TECH'][0][2],99.)
            self.assertEqual(groups['STOCK_EXIT'][0][2],100.)
            self.assertEqual(meta['markets']['STOCK']['missing_features'],1)
            self.assertEqual(original,p.read_bytes())

    def test_wider_fixed_windows_cover_small_journal_and_preserve_read_only(self):
        from trading_intelligence_v6 import JOURNAL_WINDOWS,JOURNAL_WINDOW_WIDTH
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                rows=[]
                for i in range(1200):
                    t=datetime.fromtimestamp(BASE+i*60).astimezone().isoformat()
                    rows.append([i+1,t,'AAPL','STOCK',1,100,0,'SNAPSHOT',1,*([1]*len(JFEATURES)),.01,None,'WAIT_EDGE',4])
                db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',rows)
            original=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(meta['rows'],1200)
            self.assertEqual(meta['max_rows'],JOURNAL_WINDOWS*JOURNAL_WINDOW_WIDTH)
            self.assertFalse(meta['partial'])
            self.assertEqual(original,p.read_bytes())
            _,partial=journal_samples(folder,BASE+86400,memory_ok=lambda:False)
            self.assertTrue(partial['partial'])
            self.assertEqual(partial['windows_read'],0)

    def test_crypto_technical_cohort_preserves_missing_external_features(self):
        from trading_intelligence_v6 import CRYPTO_TECHNICAL_FEATURES
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                x=[1. if k in CRYPTO_TECHNICAL_FEATURES else None for k in JFEATURES]
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',
                    [1,t,'BTC/USD','CRYPTO',1,100,0,'SNAPSHOT',1,*x,.01,None,'WAIT_EDGE',-4])
            before=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['CRYPTO'],[])
            self.assertEqual(len(groups['CRYPTO_TECH']),1)
            self.assertEqual(groups['CRYPTO_TECH'][0][2],99.)
            self.assertEqual(meta['markets']['CRYPTO']['missing_news'],1)
            self.assertEqual(before,p.read_bytes())

    def test_indexed_crypto_sampling_is_bounded_and_outcome_independent(self):
        from trading_intelligence_v6 import crypto_snapshot_rows,CRYPTO_SAMPLE_MAX_ROWS,iso
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id INTEGER PRIMARY KEY','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                db.execute('CREATE INDEX idx_decisions_sym_ts ON decisions(symbol,ts)')
                rows=[]
                for i in range(240):
                    rows.append([i+1,iso(BASE+i*3600),'BTC/USD','CRYPTO',1,100,0,'SNAPSHOT',1,*([1]*len(JFEATURES)),None,None,'WAIT_EDGE',-4])
                rows.append([999,iso(BASE+240*3600),'BTC/USD','STOCK',1,100,0,'SNAPSHOT',1,*([1]*len(JFEATURES)),.1,None,'WAIT_EDGE',-4])
                db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',rows)
            before=p.read_bytes()
            sample,meta=crypto_snapshot_rows(p,BASE+241*3600)
            ids=[r['id'] for r in sample]
            self.assertEqual(meta['state'],'SAMPLED')
            self.assertGreater(len(ids),50)
            self.assertLessEqual(len(ids),CRYPTO_SAMPLE_MAX_ROWS)
            self.assertNotIn(999,ids)
            self.assertEqual(before,p.read_bytes())
            with sqlite3.connect(p) as db:
                db.execute('UPDATE decisions SET outcome_60m=.01 WHERE id%2=0')
            revised,_=crypto_snapshot_rows(p,BASE+241*3600)
            self.assertEqual(ids,[r['id'] for r in revised])
            empty,guard=crypto_snapshot_rows(p,BASE+241*3600,memory_ok=lambda:False)
            self.assertEqual(empty,[])
            self.assertEqual(guard['state'],'DEFERRED')

    def test_exit_nonoverlap_matches_15m_label_not_60m_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)/'learning_v3.sqlite'
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','outcome_15m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                rows=[]
                for i,m in enumerate((0,5,17,34,51)):
                    t=datetime.fromtimestamp(BASE+m*60).astimezone().isoformat()
                    rows.append([i+1,t,'AAPL','STOCK',-1,100,1,'SNAPSHOT',1,*([1]*len(JFEATURES)),None,-.01,'HOLD',4])
                db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',rows)
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(len(groups['STOCK_EXIT']),4)
            self.assertEqual(meta['markets']['STOCK_EXIT']['overlap'],1)

if __name__=='__main__': unittest.main()
