import unittest
from datetime import datetime, timezone
from v7_plan_learning import SCHEMA, STOCK_FEATURES, CRYPTO_FEATURES, PLAN_FEATURES, EXIT_FEATURES
from v7_decision_adapter import assess, summarize

NOW=1796666400
CONTROL={'max_spread_bps':8.,'max_spread_usd':.08,'crypto_max_spread_bps':25.}

def candidate(market='STOCK',kind='ENTRY'):
    d={'technical_score':65.,'mtf_score':61.,'relative_strength':52.,
       'spread_bps':2.,'estimated_rt_cost_bps':12.,'quote_age_sec':1.,
       'research_quote_feed':'iex' if market=='STOCK' else 'alpaca_crypto_us',
       'research_bar_feed':'iex' if market=='STOCK' else 'crypto',
       'research_bar_timeframe':'1Min','configured_hold_limit_sec':1800,
       'research_trail_activate_pct':.005,'research_trail_stop_pct':.002,
       'research_plan_source':'planned_entry','dynamic_tp_pct':.01,'dynamic_sl_pct':.005}
    row={'market':market,'pos_qty':0.,'signal':1,'price':100.,'quote_time':NOW-1,'debug':d}
    if kind=='EXIT':
        row.update(pos_qty=1.,avg_entry=100.,signal=-1)
        d.update(held_sec=60,peak_price=101.,active_tp_pct=.01,active_sl_pct=.005,
                 research_plan_source='saved_entry')
    return row

def model(market,kind):
    base=STOCK_FEATURES if market=='STOCK' else CRYPTO_FEATURES
    fs=base+PLAN_FEATURES+(EXIT_FEATURES if kind=='EXIT' else ())
    n=len(fs)
    return {'state':'TRAINED_SHADOW','target':'plan_net' if kind=='ENTRY' else 'exit_advantage',
            'features':list(fs),'cohort':SCHEMA,'activation_ready':False,
            'order_authority':False,'auto_promotion':False,
            'model':{'means':[0.]*n,'scales':[1000.]*n,'weights':[0.]*n,'bias':3.},
            'brier':.1,'baseline_brier':.25,
            'payoff_validation':{'development_policy':{'probability_threshold':.8,'gain_bps':100.,'loss_bps':50.},
             'policies':{'payoff_supported':{'selected':30,'days':5,'mean_net_mark_bps':50.,'mean_per_opportunity_extra_25bp':10.}}}}

def report():
    from trading_intelligence_v6 import VERSION
    return {'version':VERSION,'mode':'PAPER_SHADOW_ONLY','order_authority':False,
            'auto_promotion':False,'model_id':'0123456789abcdef',
            'asof':datetime.fromtimestamp(NOW,timezone.utc).isoformat(),
            'sources':{'v7_plan_learning':{'schema':SCHEMA,'state':'SAMPLED','partial':False,
                       'order_authority':False,'auto_promotion':False,'policy':dict(CONTROL)}},
            'models':{'v7_'+k.lower()+'_'+m.lower():model(m,k)
                      for m in ('STOCK','CRYPTO') for k in ('ENTRY','EXIT')}}

class V7DecisionAdapterTests(unittest.TestCase):
    def test_four_actual_model_routes_remain_non_authoritative(self):
        for market in ('STOCK','CRYPTO'):
            for kind in ('ENTRY','EXIT'):
                result=assess(report(),candidate(market,kind),NOW,CONTROL)
                self.assertEqual(result['kind'],kind)
                self.assertEqual(result['market'],market)
                self.assertEqual(result['state'],'VALIDATION_REQUIRED')
                self.assertGreater(result['probability_positive'],.8)
                self.assertFalse(result['order_authority'])

    def test_empty_model_and_legacy_do_not_become_v7(self):
        a=report()
        a['models']['v7_entry_stock']={'state':'INSUFFICIENT_EVIDENCE','samples':0}
        a['models']['pilot_stock']=model('STOCK','ENTRY')
        result=assess(a,candidate(),NOW,CONTROL)
        self.assertEqual(result['state'],'INSUFFICIENT_EVIDENCE')
        self.assertFalse(result['order_authority'])

    def test_exact_inputs_and_policy(self):
        for key,value in [('research_bar_feed','sip'),('configured_hold_limit_sec',0),
                          ('research_trail_stop_pct',None),('research_bar_timeframe','5Min')]:
            row=candidate();row['debug'][key]=value
            self.assertEqual(assess(report(),row,NOW,CONTROL)['state'],'INCOMPATIBLE_GEOMETRY')
        row=candidate();row['debug']['spread_bps']=9.
        self.assertEqual(assess(report(),row,NOW,CONTROL)['state'],'SPREAD_BLOCKED')
        self.assertEqual(assess(report(),candidate(),NOW,{**CONTROL,'max_spread_bps':7.})['state'],'POLICY_CHANGED')

    def test_stale_missing_invalid_and_manual_position_never_approve(self):
        row=candidate();row['quote_time']=NOW-21
        self.assertEqual(assess(report(),row,NOW,CONTROL)['state'],'STALE_QUOTE')
        row=candidate('STOCK','EXIT');row['debug']['research_plan_source']='unverified_plan'
        self.assertEqual(assess(report(),row,NOW,CONTROL)['state'],'INCOMPATIBLE_GEOMETRY')
        a=report();a['models']['v7_entry_stock']['model']['scales'][0]=0
        self.assertEqual(assess(a,candidate(),NOW,CONTROL)['state'],'INVALID_MODEL')
        a=report();a['sources']['v7_plan_learning']['partial']=True
        self.assertEqual(assess(a,candidate(),NOW,CONTROL)['state'],'INCOMPLETE_SOURCE')
        self.assertFalse(assess(report(),candidate(),NOW,CONTROL,paper=False)['order_authority'])

    def test_codex_session_path_is_same_as_training(self):
        from zoneinfo import ZoneInfo
        zone=ZoneInfo('America/New_York')
        for hour,minute,kind,expected in ((9,29,'ENTRY','OUTSIDE_SESSION'),
                                         (15,50,'ENTRY','OUTSIDE_SESSION'),
                                         (15,50,'EXIT','OUTSIDE_SESSION'),
                                         (10,0,'ENTRY','VALIDATION_REQUIRED')):
            now=datetime(2026,12,7,hour,minute,tzinfo=zone).timestamp()
            a=report();a['asof']=datetime.fromtimestamp(now,timezone.utc).isoformat()
            row=candidate('STOCK',kind);row['quote_time']=now-1
            self.assertEqual(assess(a,row,now,CONTROL)['state'],expected)

    def test_codex_loads_existing_slot_without_pilot_opt_in(self):
        import tempfile,json
        from pathlib import Path
        from trading_intelligence_v6 import MODEL_FILE
        from v7_decision_adapter import read_live_decisions
        with tempfile.TemporaryDirectory() as root:
            (Path(root)/MODEL_FILE).write_text(json.dumps(report()))
            result=read_live_decisions(root,{'SPY':candidate()},NOW,CONTROL,paper=True)
            self.assertEqual(result['decisions']['STOCK_ENTRY']['VALIDATION_REQUIRED'],1)
            self.assertFalse(result['order_authority'])

    def test_aggregate_keeps_authority_and_model_readiness_separate(self):
        a=report();a['models']['v7_exit_crypto']={'state':'INSUFFICIENT_EVIDENCE','samples':0}
        result=summarize(a,{'SPY':candidate(),'BTC/USD':candidate('CRYPTO','EXIT')},NOW,CONTROL,paper=True)
        self.assertFalse(result['order_authority'])
        self.assertFalse(result['activation_ready'])
        self.assertEqual(result['decisions']['STOCK_ENTRY']['VALIDATION_REQUIRED'],1)
        self.assertEqual(result['decisions']['CRYPTO_EXIT']['INSUFFICIENT_EVIDENCE'],1)
        self.assertEqual(result['models']['CRYPTO_EXIT'],'INSUFFICIENT_EVIDENCE')
