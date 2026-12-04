import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from datetime import datetime,timezone
from ai_half_hour_trial import tick,FILE,FIELDS,DURATION

NOW=datetime(2026,12,4,15,0,tzinfo=timezone.utc).timestamp()
def fixture(now,price=100):
    s={'paper':True,'auth_ok':True,'engine_state':'RUNNING','last_update':now,'armed':True,
       'paused':False,'kill':False,'risk_blocked':False,'stock_session':'REGULAR','entry_close_window':False,
       'order_audit':{'verified':True},'storage_budget':{'new_entries_blocked':False},
       'render_usage':{'new_entries_blocked':False}}
    d={**{k:1 for k in FIELDS},'dynamic_sl_pct':.005,'dynamic_tp_pct':.01,
       'half_hour_trial_eligible':True,'half_hour_trial_edge_allowed':False}
    s['symbols']={'AAPL':{'market':'STOCK','quote_time':now,'bid':price-.01,'ask':price+.01,'debug':d}}
    return s
MODEL={'model_id':'0123456789abcdef','models':{'decision_stock':{'model':{'means':[0.]*9,'scales':[1.]*9,'weights':[0.]*9,'bias':1.}}}}
class TrialTests(unittest.TestCase):
    def test_live_never_starts(self):
        with tempfile.TemporaryDirectory() as d,patch('ai_half_hour_trial.disk_budget',return_value={'small_research_allowed':True}):
            s=fixture(NOW);s['paper']=False
            self.assertEqual(tick(d,NOW,s,MODEL)['state'],'WAIT_SAFE_PAPER_STATUS')
            self.assertFalse((Path(d)/FILE).exists())
    def test_trial_closes_once_and_stops(self):
        with tempfile.TemporaryDirectory() as d,patch('ai_half_hour_trial.disk_budget',return_value={'small_research_allowed':True}):
            for i in range(121):
                t=NOW+i*15
                r=tick(d,t,fixture(t,101.1 if i>=3 else 100),MODEL)
            self.assertEqual(r['state'],'FINISHED')
            self.assertEqual(r['portfolios']['ai']['closed'],1)
            self.assertEqual(r['portfolios']['baseline']['entries'],0)
            self.assertGreater(r['portfolios']['ai']['net_usd_on_100_per_trade'],0)
            self.assertEqual(tick(d,NOW+DURATION+15,fixture(NOW+DURATION+15),MODEL)['state'],'ALREADY_FINISHED')
    def test_pause_stops_and_no_fake_exit(self):
        with tempfile.TemporaryDirectory() as d,patch('ai_half_hour_trial.disk_budget',return_value={'small_research_allowed':True}):
            tick(d,NOW,fixture(NOW),MODEL)
            tick(d,NOW+15,fixture(NOW+15),MODEL)
            s=fixture(NOW+30);s['paused']=True
            r=tick(d,NOW+30,s,MODEL)
            self.assertEqual(r['state'],'STOPPED_SAFETY')
            self.assertEqual(r['portfolios']['ai']['unmeasured'],1)
            self.assertEqual(r['portfolios']['ai']['closed'],0)
