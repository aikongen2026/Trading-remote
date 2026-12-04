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
        self.assertFalse(b['beats_baseline'])
        self.assertFalse(a['auto_promotion'])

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
            keys=['id','ts','symbol','market','signal','price','position_qty','event_type','quote_age_sec',*JFEATURES,'outcome_60m','action','expected_value_bps']
            with sqlite3.connect(p) as db:
                db.execute('CREATE TABLE decisions('+','.join(keys)+')')
                t=datetime.fromtimestamp(BASE).astimezone().isoformat()
                row=[1,t,'AAPL','STOCK',1,100,0,'SNAPSHOT',1, *([1]*len(JFEATURES)),None,'WAIT_EDGE',-4]
                db.execute('INSERT INTO decisions VALUES('+','.join('?' for _ in keys)+')',row)
            before=p.read_bytes()
            groups,meta=journal_samples(folder,BASE+86400)
            self.assertEqual(groups['STOCK'],[])
            self.assertEqual(meta['markets']['STOCK']['missing_label'],1)
            self.assertEqual(before,p.read_bytes())

    def test_report_and_training_empty_sources(self):
        a=knowledge({'BTC/USD':{'selection':{'state':'NO_VALIDATED_CANDIDATE'}}},{})
        self.assertTrue(a['report_available'])
        self.assertEqual(a['current_strategy_results']['BTC/USD'],'NO_VALIDATED_CANDIDATE')
        with tempfile.TemporaryDirectory() as folder:
            result=train(folder,{}, {}, {},now=BASE)
            self.assertEqual(result['trained_models'],0)
            self.assertEqual(len(result['models']),6)
            self.assertFalse(result['order_authority'])
            self.assertFalse(result['auto_promotion'])

if __name__=='__main__': unittest.main()
