import json,tempfile,unittest
from pathlib import Path
from datetime import datetime,timezone
from paper_ai_stock_pilot import PaperStockPilot,enabled,ready,owned_pilot_position,FIELDS
from trading_intelligence_v6 import VERSION,MODEL_FILE,TECHNICAL_FEATURES
NOW=1780000000
def valid(target):
    return {'state':'TRAINED_SHADOW','target':target,'features':list(TECHNICAL_FEATURES),
            'model':{'means':[1.]*5,'scales':[1.]*5,'weights':[0.]*5,'bias':4.},
            'brier':.1,'baseline_brier':.25,
            'payoff_validation':{'development_policy':{'probability_threshold':.8},
            'policies':{'payoff_supported':{'selected':30,'days':5,'mean_net_mark_bps':50,'mean_per_opportunity_extra_25bp':5}}}}
def report():
    return {'mode':'PAPER_SHADOW_ONLY','order_authority':False,'model_id':'0123456789abcdef','version':VERSION,'asof':datetime.fromtimestamp(NOW,timezone.utc).isoformat(),
            'sources':{'decisions':{'state':'SAMPLED','partial':False}},
            'models':{'pilot_stock':valid('net_mark'),'exit_stock':valid('exit_mark')}}
def row(qty=0,sig=1):
    return {'pos_qty':qty,'signal':sig,'quote_time':NOW,'debug':{'quote_age_sec':0,**{k:1. for k in FIELDS}}}
class PilotTests(unittest.TestCase):
    def test_paper_only(self):
        self.assertTrue(enabled(True,True,'https://paper-api.alpaca.markets'))
        self.assertFalse(enabled(False,False,'https://api.alpaca.markets'))
        with self.assertRaises(RuntimeError): enabled(True,True,'https://api.alpaca.markets')
        with self.assertRaises(RuntimeError): enabled(True,False,'https://paper-api.alpaca.markets')
    def test_explicit_owner_selected_strict_entry_does_not_depend_on_new_model(self):
        from paper_ai_stock_pilot import stock_entry_mode, entry_admission
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            mode=stock_entry_mode('legacy_strict',True,True,'https://paper-api.alpaca.markets')
            pilot=PaperStockPilot(d,True,entry_mode=mode)
            candidate=pilot.decide('ENTRY',row(),NOW)
            self.assertEqual(candidate['state'],'LEGACY_STRICT_CANDIDATE')
            strict=SimpleNamespace(strict_allowed=True,allowed=True,entry_policy='strict')
            research=SimpleNamespace(strict_allowed=False,allowed=True,entry_policy='paper_stock_exploration')
            self.assertTrue(entry_admission(candidate,True,strict))
            self.assertFalse(entry_admission(candidate,True,research))
            self.assertFalse(entry_admission(candidate,False,strict))
            self.assertFalse(entry_admission(candidate,True,None))
            self.assertFalse(pilot.decide('ENTRY',row(1,1),NOW)['allowed'])
            self.assertFalse(pilot.decide('ENTRY',row(),NOW+21)['allowed'])
            self.assertFalse(pilot.decide('EXIT',row(1,-1),NOW)['allowed'])
            self.assertEqual(pilot.status(NOW)['mode'],'LEGACY_STRICT_PAPER')
            self.assertEqual(pilot.status(NOW)['max_shares_per_new_entry'],1)
            self.assertTrue(pilot.status(NOW)['no_legacy_entry_fallback'])
            a=report();(Path(d)/MODEL_FILE).write_text(json.dumps(a))
            self.assertTrue(pilot.decide('EXIT',{**row(1,-1),'quote_time':NOW+15},NOW+15)['allowed'])

    def test_explicit_strict_selection_is_paper_only_and_not_automatic(self):
        from paper_ai_stock_pilot import stock_entry_mode
        base='https://paper-api.alpaca.markets'
        self.assertEqual(stock_entry_mode('',True,True,base),'guarded')
        for mode,active,paper,url in (
            ('legacy_strict',True,False,base),
            ('legacy_strict',True,True,'https://api.alpaca.markets'),
            ('legacy_strict',False,True,base),
            ('typo',True,True,base)):
            with self.assertRaises(RuntimeError):
                stock_entry_mode(mode,active,paper,url)
        with tempfile.TemporaryDirectory() as d:
            pilot=PaperStockPilot(d,True)
            self.assertFalse(pilot.decide('ENTRY',row(),NOW)['allowed'])
            self.assertEqual(pilot.status(NOW)['mode'],'AI_PAPER_GUARDED')

    def test_no_fallback_and_separate_exit(self):
        with tempfile.TemporaryDirectory() as d:
            pilot=PaperStockPilot(d,True);self.assertFalse(pilot.decide('ENTRY',row(),NOW)['allowed'])
            a=report();a['models'].pop('exit_stock');(Path(d)/MODEL_FILE).write_text(json.dumps(a))
            self.assertTrue(pilot.decide('ENTRY',row(),NOW+15)['allowed'])
            self.assertFalse(pilot.decide('EXIT',row(1,-1),NOW+15)['allowed'])
            a['models']['exit_stock']=valid('exit_mark');(Path(d)/MODEL_FILE).write_text(json.dumps(a))
            self.assertTrue(pilot.decide('EXIT',{**row(1,-1),'quote_time':NOW+30},NOW+30)['allowed'])
            self.assertFalse(pilot.decide('ENTRY',{**row(1,1),'quote_time':NOW+30},NOW+30)['allowed'])
    def test_stale_unsupported_and_insufficient_stress(self):
        a=report()
        self.assertIsNone(ready(a,'ENTRY',NOW+86401)[0])
        a['models']['pilot_stock']['payoff_validation']['policies']['payoff_supported']['selected']=29
        self.assertIsNone(ready(a,'ENTRY',NOW)[0])
        a=report()
        a['models']['exit_stock']['payoff_validation']['policies']['payoff_supported']['mean_net_mark_bps']=20
        self.assertIsNone(ready(a,'EXIT',NOW)[0])
        with tempfile.TemporaryDirectory() as d:
            (Path(d)/MODEL_FILE).write_text(json.dumps(report()))
            pilot=PaperStockPilot(d,True);r=row();r['debug'][FIELDS[0]]=20.
            self.assertEqual(pilot.decide('ENTRY',r,NOW)['state'],'WAIT_AI_OUTSIDE_SUPPORT')
    def test_owner_and_independent_order_protection(self):
        t=datetime.fromtimestamp(NOW,timezone.utc).isoformat()
        order={'id':'own','symbol':'AAPL','side':'buy','status':'filled','client_order_id':'tbe-s-test','filled_qty':'1','filled_at':t,
               'legs':[{'id':'leg','symbol':'AAPL','side':'sell','status':'new','filled_qty':'0'}]}
        plan={'entry_client_order_id':'tbe-s-test','order_id':'own','ai_stock_pilot':{'mode':'AI_PAPER_GUARDED'}}
        pos={'qty':'1','symbol':'AAPL'}
        self.assertTrue(owned_pilot_position('AAPL',pos,plan,[order],[]))
        self.assertFalse(owned_pilot_position('AAPL',pos,{},[order],[]))
        self.assertFalse(owned_pilot_position('AAPL',{'qty':'2'},plan,[order],[]))
        self.assertFalse(owned_pilot_position('AAPL',pos,plan,[order],[{'id':'manual','symbol':'AAPL','side':'sell','status':'new'}]))
        self.assertFalse(owned_pilot_position('AAPL',pos,plan,[],[]))


    def test_pilot_uses_predeclared_cohort_and_reports_validation(self):
        from paper_ai_stock_pilot import validation_detail
        a=report()
        self.assertEqual(validation_detail(a,'ENTRY')['selected'],30)
        a['sources']['decisions']['partial']=True
        self.assertEqual(ready(a,'ENTRY',NOW)[1],'INCOMPLETE_SOURCE')
        a=report();a['models']['pilot_stock']['model']['scales'][0]='1'
        self.assertEqual(ready(a,'ENTRY',NOW)[1],'MODEL_SCHEMA')
        a=report();a['models'].pop('pilot_stock')
        a['models']['decision_stock']={'technical_challenger':valid('net_mark')}
        self.assertEqual(ready(a,'ENTRY',NOW)[1],'INSUFFICIENT_EVIDENCE')

    def test_volatile_model_is_used_by_order_gate_and_does_not_write_disk(self):
        from trading_intelligence_v6 import publish_runtime_model
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            a=report();a['auto_promotion']=False
            publish_runtime_model(root,json.dumps(a).encode())
            pilot=PaperStockPilot(root,True)
            self.assertTrue(pilot.decide('ENTRY',row(),NOW)['allowed'])
            self.assertTrue(pilot.decide('EXIT',row(1,-1),NOW)['allowed'])
            self.assertEqual(pilot.status(NOW)['model_storage'],'VOLATILE_RAM_ONLY')
            self.assertFalse((root/MODEL_FILE).exists())

    def test_explicit_legacy_paper_research_restores_existing_one_share_policy(self):
        from paper_ai_stock_pilot import stock_entry_mode, entry_admission
        from types import SimpleNamespace
        base='https://paper-api.alpaca.markets'
        with tempfile.TemporaryDirectory() as d:
            mode=stock_entry_mode('legacy_paper_research',True,True,base)
            pilot=PaperStockPilot(d,True,entry_mode=mode)
            candidate=pilot.decide('ENTRY',row(),NOW)
            self.assertEqual(candidate['state'],'LEGACY_PAPER_RESEARCH_CANDIDATE')
            self.assertEqual(pilot.status(NOW)['entry_readiness'],'LEGACY_PAPER_RESEARCH_SELECTED')
            self.assertEqual(pilot.status(NOW)['max_shares_per_new_entry'],1)
            self.assertTrue(pilot.status(NOW)['no_legacy_entry_fallback'])
            strict=SimpleNamespace(strict_allowed=True,allowed=True,entry_policy='strict')
            research=dict(strict_allowed=False,allowed=True,entry_policy='paper_stock_exploration',market='STOCK',qty=1.)
            self.assertTrue(entry_admission(candidate,True,strict,entry_mode=mode))
            self.assertTrue(entry_admission(candidate,True,SimpleNamespace(**research),entry_mode=mode))
            for changes in ({'allowed':False},{'market':'CRYPTO'},{'qty':2.},{'qty':0.},{'qty':float('nan')},{'qty':True},{'entry_policy':'unknown'},{'strict_allowed':True}):
                self.assertFalse(entry_admission(candidate,True,SimpleNamespace(**{**research,**changes}),entry_mode=mode))
            for other_mode in ('guarded','legacy_strict'):
                self.assertFalse(entry_admission(candidate,True,SimpleNamespace(**research),entry_mode=other_mode))
            self.assertFalse(entry_admission({'allowed':True,'state':'AI_ENTRY_CANDIDATE'},True,SimpleNamespace(**research),entry_mode=mode))
            self.assertFalse(entry_admission(candidate,False,SimpleNamespace(**research),entry_mode=mode))
            self.assertFalse(entry_admission(candidate,True,None,entry_mode=mode))
            self.assertFalse(pilot.decide('ENTRY',row(),NOW+21)['allowed'])
            self.assertFalse(pilot.decide('ENTRY',row(1,1),NOW)['allowed'])
            self.assertFalse(pilot.decide('ENTRY',row(0,-1),NOW)['allowed'])
            self.assertFalse(pilot.decide('EXIT',row(1,-1),NOW)['allowed'])
            a=report();(Path(d)/MODEL_FILE).write_text(json.dumps(a))
            self.assertTrue(pilot.decide('EXIT',{**row(1,-1),'quote_time':NOW+15},NOW+15)['allowed'])
        for active,paper,url in ((False,True,base),(True,False,base),(True,True,'https://api.alpaca.markets')):
            with self.assertRaises(RuntimeError):
                stock_entry_mode('legacy_paper_research',active,paper,url)
        with self.assertRaises(RuntimeError):
            PaperStockPilot('.',False,entry_mode='legacy_paper_research')
