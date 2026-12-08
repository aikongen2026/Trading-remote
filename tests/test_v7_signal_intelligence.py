"""Causal signal research and forward-only shadow evidence."""
import unittest
from collections import Counter
from tests.test_v7_historical_replay import AT,minute_bars
from v7_historical_replay import _index,_slice,replay_window
from v7_signal_intelligence import signal_features,SIGNAL_FEATURES,paired_comparison

class SignalResearchTests(unittest.TestCase):
    def test_asof_features_and_explicit_missing_context(self):
        first=_index(minute_bars(AT,1),AT+3600)
        other=_index(minute_bars(AT,-1),AT+3600)
        a=signal_features(_slice(first,AT-3900,13),AT,'CRYPTO')
        b=signal_features(_slice(other,AT-3900,13),AT,'CRYPTO')
        self.assertEqual(a,b)
        self.assertEqual(len(a),len(SIGNAL_FEATURES))
        self.assertEqual(a[-3:], [0.,0.,0.])  # clock support, RS, RS support
        self.assertIsNone(signal_features(_slice(first,AT-3600,12),AT,'CRYPTO'))

    def test_same_clock_uses_only_previous_days_and_matched_benchmark(self):
        idx=_index(minute_bars(AT),AT+3600)
        past=_slice(idx,AT-3900,13)
        last=past[-1]
        refs={last['t']-d*86400:{**last,'t':last['t']-d*86400,'v':last['v']/2}
              for d in (1,2,3)}
        refs[last['t']+86400]={**last,'v':999999}
        a=signal_features(past,AT,'CRYPTO',history=refs,benchmark=past)
        self.assertEqual(a[-4:], [2.,1.,0.,1.])
        wrong=[dict(b,t=b['t']-300) for b in past]
        self.assertEqual(signal_features(past,AT,'CRYPTO',history=refs,benchmark=wrong)[-1],0.)

    def test_paired_challenger_keeps_identical_labels_and_baseline(self):
        pairs={'ENTRY':[],'EXIT':[]}
        base=replay_window(minute_bars(AT),AT,'CRYPTO',Counter(),signal_rows=pairs)
        for kind,r in base.items():
            self.assertEqual(len(pairs[kind]),1)
            row=pairs[kind][0]
            self.assertEqual((row[0],row[2],row[3]),(r[0],r[2],r[3]))
            self.assertEqual(row[1][:len(r[1])],r[1])
            self.assertEqual(len(row[1]),len(r[1])+len(SIGNAL_FEATURES))
        report=paired_comparison([base['ENTRY']],pairs['ENTRY'],('x',)*len(base['ENTRY'][1]),'plan_net')
        self.assertEqual(report['common_samples'],1)
        self.assertFalse(report['order_authority'])


class ForwardShadowTests(unittest.TestCase):
    def test_freeze_forecast_before_future_and_settle_only_after_horizon(self):
        from v7_forward_shadow import forecast, settle
        from v7_historical_replay import FEATURES,REPLAY_SCHEMA
        from trading_intelligence_v6 import VERSION,iso
        n=len(FEATURES)
        data={'version':VERSION,'asof':iso(AT-1),'mode':'PAPER_SHADOW_ONLY',
              'order_authority':False,'auto_promotion':False,'model_id':'0123456789abcdef',
              'models':{'v7_replay_entry_crypto':{'state':'TRAINED_SHADOW',
                'cohort':REPLAY_SCHEMA,'features':list(FEATURES),'order_authority':False,
                'auto_promotion':False,'model':{'means':[0.]*n,'scales':[1.]*n,
                    'weights':[0.]*n,'bias':2.}}}}
        rows=minute_bars(AT)
        obs=AT+65
        a=forecast(rows,AT,'CRYPTO','ENTRY','BTC/USD',data,obs)
        b=forecast(minute_bars(AT,-1),AT,'CRYPTO','ENTRY','BTC/USD',data,obs)
        self.assertEqual(a,b)
        self.assertEqual(a['proposal'],'BUY_REHEARSAL')
        self.assertGreater(a['forward_start'],obs)
        self.assertFalse(a['order_authority'])
        self.assertIsNone(settle(a,rows,a['due']-1))
        tail=[dict(r,t=r['t']+300) for r in rows if r['t']>=AT]
        actual=settle(a,tail,a['due']+120)
        self.assertEqual(actual['state'],'SETTLED')
        self.assertFalse(actual['order_authority'])
        self.assertEqual(settle(a,tail[:-1],a['due']+120)['state'],'MISSING_PATH')
        data['order_authority']=True
        self.assertIsNone(forecast(rows,AT,'CRYPTO','ENTRY','BTC/USD',data,obs))

    def test_exit_requires_surviving_hypothetical_position(self):
        from v7_forward_shadow import forecast
        from v7_historical_replay import EXIT_FEATURES,REPLAY_SCHEMA
        from trading_intelligence_v6 import VERSION,iso
        n=len(EXIT_FEATURES)
        data={'version':VERSION,'asof':iso(AT-1),'mode':'PAPER_SHADOW_ONLY',
              'order_authority':False,'auto_promotion':False,'model_id':'0123456789abcdef',
              'models':{'v7_replay_exit_crypto':{'state':'TRAINED_SHADOW',
                'cohort':REPLAY_SCHEMA,'features':list(EXIT_FEATURES),'order_authority':False,
                'auto_promotion':False,'model':{'means':[0.]*n,'scales':[1.]*n,
                    'weights':[0.]*n,'bias':2.}}}}
        at=AT+900
        rows=minute_bars(AT)
        a=forecast(rows,at,'CRYPTO','EXIT','BTC/USD',data,at+65)
        self.assertEqual(a['proposal'],'SELL_REHEARSAL')
        self.assertIsNotNone(a['held'])
        rows[65]['l']=98.
        self.assertIsNone(forecast(rows,at,'CRYPTO','EXIT','BTC/USD',data,at+65))

    def test_scheduler_scope_is_paper_and_storage_guarded(self):
        from v7_forward_shadow import tick
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(tick(root,now=AT,paper=False)['state'],'PAPER_REQUIRED')
            self.assertEqual(tick(root,now=AT,paper=True)['state'],'PAPER_STATUS_UNAVAILABLE')
            self.assertEqual(list(Path(root).iterdir()),[])

    def test_dst_adjusted_clock_reference_and_true_nr7(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from v7_signal_intelligence import same_clock_times
        zone=ZoneInfo('America/New_York')
        t=int(datetime(2026,11,2,11,0,tzinfo=zone).timestamp())
        dates=[datetime.fromtimestamp(x,zone) for x in same_clock_times(t,'STOCK')]
        self.assertTrue(all((x.hour,x.minute)==(11,0) for x in dates))
        self.assertEqual(t-same_clock_times(t,'STOCK')[1],49*3600)
        idx=_index(minute_bars(AT),AT+3600)
        past=_slice(idx,AT-3900,13)
        for i,b in enumerate(past):
            b.update(o=100.+i,c=100.+i,h=100.+i+.2,l=100.+i-.2)
        past[-1].update(h=past[-1]['c']+.1,l=past[-1]['c']-.1)
        self.assertEqual(signal_features(past,AT,'CRYPTO')[2],1.)

    def test_forward_rehearsal_recovers_cache_under_existing_reserves(self):
        import json,sqlite3,tempfile
        from pathlib import Path
        from unittest.mock import patch
        from memory_runtime import HEAVY_WORK_LOCK,MIB
        from trading_intelligence_v6 import iso
        from v7_forward_shadow import tick
        now=AT+65
        low={'allowed':True,'available':True,'cgroup_raw_headroom_bytes':4*MIB,
             'cgroup_inactive_file_bytes':316*MIB}
        healthy={**low,'cgroup_raw_headroom_bytes':160*MIB,
                 'cgroup_inactive_file_bytes':160*MIB}
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':iso(now)}))
            with sqlite3.connect(root/'runtime_audit.sqlite') as db:
                db.execute('CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT,PRIMARY KEY(symbol,ts,feed))')
            with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                 patch('render_usage_guard.read_usage',return_value={'policy':'NORMAL'}), \
                 patch('ai_training_worker.export_memory_status',side_effect=[low]+[healthy]*100) as measure, \
                 patch('ai_training_worker.release_history_cache',side_effect=lambda root: int(HEAVY_WORK_LOCK.locked())) as advice, \
                 patch('stock_learning_universe.universe',return_value=((),{})):
                r=tick(root,now=now,paper=True)
                self.assertEqual(r['state'],'REHEARSAL_ONLY')
                advice.assert_called_once_with(root)
                self.assertTrue(all(c.kwargs['reserve_mb']==192 for c in measure.call_args_list))
                self.assertFalse(r['order_authority'])
                self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_forward_rehearsal_never_evicts_cache_while_report_owns_lock(self):
        import json,tempfile
        from pathlib import Path
        from unittest.mock import patch
        from memory_runtime import HEAVY_WORK_LOCK
        from trading_intelligence_v6 import iso
        from v7_forward_shadow import tick
        now=AT+65
        with tempfile.TemporaryDirectory() as root:
            root=Path(root)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':iso(now)}))
            with patch('resource_policy.disk_budget',return_value={'telemetry_allowed':True}), \
                 patch('render_usage_guard.read_usage',return_value={'policy':'NORMAL'}), \
                 patch('ai_training_worker.release_history_cache') as advice:
                self.assertTrue(HEAVY_WORK_LOCK.acquire(False))
                try:
                    r=tick(root,now=now,paper=True)
                    self.assertEqual(r.get('reason'),'HEAVY_WORK_IN_PROGRESS')
                    advice.assert_not_called()
                finally:
                    HEAVY_WORK_LOCK.release()
