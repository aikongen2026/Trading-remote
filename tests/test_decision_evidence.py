import sqlite3
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch

from decision_evidence import review_rows,decision_evidence_review,model_ev_ceiling
from paper_research import select_research_candidate,replay,aggregate

NOW=datetime(2026,12,4,12,tzinfo=timezone.utc)


def row(i,minutes=180,**extra):
    return {**{'id':i,'ts':(NOW-timedelta(minutes=minutes)).isoformat(),'symbol':'AAPL',
              'market':'STOCK','signal':1,'price':100,'position_qty':0,'event_type':'SNAPSHOT',
              'action':'WAIT_EDGE_tp_before_sl+negative_ev','bot_version':'4.20.1',
              'quote_age_sec':4,'estimated_cost_bps':10,'take_profit_pct':.008,
              'stop_loss_pct':.0045,'outcome_15m':.002,'outcome_60m':.004},**extra}


class EvidenceTests(unittest.TestCase):
    def test_missing_first_outcome_never_selects_overlapping_later_winner(self):
        rows=[row(1,180,outcome_15m=None,outcome_60m=None),
              row(2,179,outcome_15m=.1,outcome_60m=.2),row(3,100,outcome_15m=.002)]
        result=review_rows(rows,asof=NOW)
        g=result['groups']['STOCK:recent:15m:edge_blocked']
        self.assertEqual(g['selected'],2)
        self.assertEqual(g['labeled'],1)
        self.assertEqual(g['missing_labels'],1)
        self.assertEqual(g['mean_net_mark_bps'],10)
        self.assertEqual(g['mean_with_extra_25bp'],-15)
        self.assertFalse(result['auto_promotion'])

    def test_excludes_stale_future_unknown_cost_existing_positions_and_embargo(self):
        rows=[row(1,quote_age_sec=21),row(2,minutes=-1),row(3,estimated_cost_bps=None),
              row(4,position_qty=1),row(5,minutes=7*1440+5),row(6,minutes=1)]
        result=review_rows(rows,asof=NOW)
        c=result['markets']['STOCK']
        self.assertEqual(c['stale_or_invalid'],1)
        self.assertEqual(c['outside_or_invalid_time'],1)
        self.assertEqual(c['missing_or_invalid_cost'],1)
        self.assertEqual(c['position_not_flat_or_unknown'],1)
        self.assertEqual(c['embargo_15m'],1)
        self.assertEqual(c['not_mature_15m'],1)
        self.assertEqual(result['groups'],{})

    def test_crypto_cost_ceiling_and_entry_cohort(self):
        self.assertAlmostEqual(model_ev_ceiling('CRYPTO',.008,.0045,64),-37.75)
        r=review_rows([row(1,market='CRYPTO',symbol='BTC/USD',estimated_cost_bps=64),
                       row(2,event_type='ENTRY',action='BUY',market='CRYPTO',symbol='BTCUSD',estimated_cost_bps=64)],asof=NOW)
        self.assertIn('CRYPTO:recent:15m:entry_submitted',r['groups'])
        self.assertIn('CRYPTO:recent:15m:edge_blocked',r['groups'])
        self.assertEqual(r['barrier_ceiling']['CRYPTO']['nonpositive_even_at_model_max'],1)

    def test_completed_batches_survive_time_budget_and_memory_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'learning_v3.sqlite'
            records=[row(i,minutes=180+i*70) for i in range(1,5)]
            keys=list(records[0])
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                db.executemany('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',
                               [list(r.values()) for r in records])
            before=path.read_bytes()
            clock=[0.]
            checks=[0]
            def memory_ok():
                checks[0]+=1
                if checks[0]==3:
                    clock[0]=7.
                return True
            with patch('decision_evidence.READ_BATCH',1),patch('decision_evidence.time.monotonic',side_effect=lambda:clock[0]):
                report=decision_evidence_review(folder,asof=NOW,memory_ok=memory_ok)
            self.assertEqual(report['state'],'PARTIAL_EVIDENCE')
            self.assertEqual(report['recorded_rows'],1)
            self.assertEqual(report['error'],'TIME_BUDGET')
            self.assertFalse(report['sample_read_complete'])
            self.assertFalse(report['auto_promotion'])
            with patch('decision_evidence.READ_BATCH',1):
                complete=decision_evidence_review(folder,asof=NOW)
            self.assertEqual(complete['state'],'EVALUATED')
            self.assertEqual(complete['recorded_rows'],4)
            self.assertTrue(complete['sample_read_complete'])
            deferred=decision_evidence_review(folder,asof=NOW,memory_ok=lambda:False)
            self.assertEqual(deferred['state'],'MEMORY_DEFERRED')
            self.assertEqual(before,path.read_bytes())

    def test_invalid_identity_does_not_discard_other_rows(self):
        result=review_rows([row('invalid'),row(2,minutes=300)],asof=NOW)
        self.assertEqual(result['markets']['STOCK']['invalid_identity'],1)
        self.assertEqual(result['markets']['STOCK']['fresh_candidates'],1)
        self.assertEqual(result['state'],'EVALUATED')

    def test_read_only_sqlite_and_unknown_schema(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'learning_v3.sqlite'
            data=row(1)
            keys=list(data)
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',list(data.values()))
            before=path.read_bytes()
            self.assertEqual(decision_evidence_review(folder,asof=NOW)['state'],'EVALUATED')
            self.assertEqual(before,path.read_bytes())
            with sqlite3.connect(path) as db:
                db.execute('DROP TABLE decisions')
            self.assertEqual(decision_evidence_review(folder,asof=NOW)['state'],'JOURNAL_UNAVAILABLE')


def variant(strategy,dev,hold):
    def metrics(x):return {'trades':60,'net_expectancy_bps':x,'profit_factor':1.5}
    return {'strategy':strategy,'timeframe_minutes':5,'execution':'market','exit_mode':'fixed',
            'development':metrics(dev),'holdout':metrics(hold),'data_ready':True,
            'development_data_ready':True,'development_gap_censored':0,'holdout_gap_censored':0,
            'development_lower_mean_bps':dev,'holdout_lower_mean_bps':hold}


class SelectionTests(unittest.TestCase):
    def test_holdout_cannot_choose_runner_up_after_development_winner_fails(self):
        models=[variant('a',10,-5),variant('b',5,100)]
        result=select_research_candidate(models)
        self.assertEqual(result['tested_development_candidate']['strategy'],'a')
        self.assertIsNone(result['candidate'])
        self.assertFalse(result['holdout_passed'])
        self.assertEqual(select_research_candidate([variant('a',10,2),variant('b',5,200)])['candidate']['strategy'],'a')

    def test_replay_shared_pure_setup_matches_uncached_and_embargo(self):
        base=1704067200
        bars=[{'t':base+i*60,'o':100.,'h':103.,'l':99.5,'c':100.,'v':10.} for i in range(800)]
        five,hourly=aggregate(bars,5),aggregate(bars,60)
        prepared=(five,hourly,[x['end'] for x in hourly],{x['t']:i for i,x in enumerate(bars)})
        split=base+400*60
        def setup(rows,hourly,strategy):
            if rows[-1]['end'] in (base+160*60,base+200*60,base+405*60):
                return {'price':100,'stop':99,'target':102,'atr':.5}
        with patch('paper_research.setup',side_effect=setup):
            plain=replay(bars,'sma_reference',fee_bps=0,spread_bps=0,slippage_bps=0,split_at=split)
            cached=replay(bars,'sma_reference',fee_bps=0,spread_bps=0,slippage_bps=0,split_at=split,prepared=prepared,candidate_cache={})
        self.assertEqual(plain,cached)
        self.assertNotIn(base+200*60,[x['entry_at'] for x in plain[0]])
        self.assertIn(base+405*60,[x['entry_at'] for x in plain[0]])


if __name__=='__main__':
    unittest.main()
