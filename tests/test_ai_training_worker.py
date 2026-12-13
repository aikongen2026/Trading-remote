import json
import tempfile
import unittest
from pathlib import Path
from datetime import datetime,timezone
from unittest.mock import patch
from ai_training_worker import tick
from trading_intelligence_v6 import MODEL_FILE,VERSION
from memory_runtime import HEAVY_WORK_LOCK

NOW=1780000000
BUDGET={'small_research_allowed':True,'telemetry_allowed':False}
class TrainingWorkerTests(unittest.TestCase):
    def test_fresh_paper_only_and_no_order_or_storage_override(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            def status(paper):
                (root/'status.json').write_text(json.dumps({'paper':paper,'auth_ok':True,'last_update':datetime.fromtimestamp(NOW,timezone.utc).isoformat()}))
            status(False)
            self.assertEqual(tick(root,NOW)['state'],'PAPER_STATUS_UNAVAILABLE')
            status(True)
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':False}):
                self.assertEqual(tick(root,NOW)['state'],'STORAGE_DEFERRED')
            with patch('ai_training_worker.disk_budget',return_value=BUDGET),patch('ai_training_worker.admission',return_value=False):
                self.assertEqual(tick(root,NOW)['stage'],'before_history')
            with patch('ai_training_worker.disk_budget',return_value=BUDGET),patch('ai_training_worker.admission',return_value=True):
                r=tick(root,NOW)
                self.assertEqual(r['state'],'COMPLETED')
                model=json.loads((root/MODEL_FILE).read_text())
                self.assertFalse(model['order_authority'])
                self.assertEqual(model['trained_models'],0)
                self.assertEqual(model['version'],VERSION)
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
            self.assertFalse(HEAVY_WORK_LOCK.locked())


    def test_low_disk_read_only_training_publishes_one_volatile_model(self):
        from trading_intelligence_v6 import read_current_model
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':datetime.fromtimestamp(NOW,timezone.utc).isoformat()}))
            before={p.name:p.read_bytes() for p in root.iterdir()}
            budget={'small_research_allowed':False,'telemetry_allowed':False,'new_entries_blocked':False,'remaining_bytes':23*1048576}
            model={'version':VERSION,'asof':datetime.fromtimestamp(NOW,timezone.utc).isoformat(),
                   'mode':'PAPER_SHADOW_ONLY','order_authority':False,'auto_promotion':False,
                   'model_id':'0123456789abcdef','trained_models':1,'models':{'pilot_stock':{'state':'TRAINED_SHADOW'}}}
            with patch('ai_training_worker.disk_budget',return_value=budget),patch('ai_training_worker.admission',return_value=True),patch('ai_training_worker.train',return_value=model):
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED_RAM_ONLY')
                got=read_current_model(root)
                self.assertEqual(got['storage_mode'],'VOLATILE_RAM_ONLY')
                self.assertEqual(got['model_id'],model['model_id'])
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})
            self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_existing_model_and_new_fit_are_archived_before_replacement(self):
        from research_archive import inventory
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            iso=lambda t: datetime.fromtimestamp(t,timezone.utc).isoformat()
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':iso(NOW)}))
            old={'version':VERSION,'asof':iso(NOW-21601),'mode':'PAPER_SHADOW_ONLY',
                 'order_authority':False,'auto_promotion':False,'model_id':'0123456789abcdef',
                 'trained_models':1,'models':{'pilot_stock':{'state':'TRAINED_SHADOW'}}}
            new={**old,'model_id':'1123456789abcdef','asof':iso(NOW)}
            (root/MODEL_FILE).write_text(json.dumps(old))
            budget={'telemetry_allowed':True,'small_research_allowed':True}
            with patch('ai_training_worker.disk_budget',return_value=budget),patch('ai_training_worker.admission',return_value=True),patch('ai_training_worker.train',return_value=new):
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED')
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
            self.assertEqual(json.loads((root/MODEL_FILE).read_text()),new)
            self.assertEqual(inventory(root)['records']['model'],2)

    def test_v7_sampling_revision_refreshes_once_with_existing_guards(self):
        from v7_plan_learning import SCHEMA,PATH_READER,SAMPLING_PLAN
        from v7_historical_replay import REPLAY_SCHEMA,REPLAY_COVERAGE_PLAN
        from v7_signal_intelligence import SIGNAL_SCHEMA
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            iso=lambda t: datetime.fromtimestamp(t,timezone.utc).isoformat()
            (root/'status.json').write_text(json.dumps(
                {'paper':True,'auth_ok':True,'last_update':iso(NOW)}))
            old={'version':VERSION,'asof':iso(NOW-1),'mode':'PAPER_SHADOW_ONLY',
                 'order_authority':False,'auto_promotion':False,
                 'model_id':'0123456789abcdef','trained_models':1,
                 'models':{'pilot_stock':{'state':'TRAINED_SHADOW'}},
                 'sources':{'v7_plan_learning':{'schema':SCHEMA,'path_reader':PATH_READER},
                            'v7_replay':{'schema':REPLAY_SCHEMA,'coverage_plan':REPLAY_COVERAGE_PLAN,'signal_research':{'schema':SIGNAL_SCHEMA}}}}
            from v7_multistrategy import SCHEMA as MULTISTRATEGY_SCHEMA
            new={**old,'model_id':'1123456789abcdef','asof':iso(NOW),
                 'sources':{'v7_plan_learning':{**old['sources']['v7_plan_learning'],
                                               'sampling_plan':SAMPLING_PLAN},'v7_replay':{'schema':REPLAY_SCHEMA,'coverage_plan':REPLAY_COVERAGE_PLAN,'signal_research':{'schema':SIGNAL_SCHEMA}}}}
            new['sources']['v7_multistrategy']={'schema':MULTISTRATEGY_SCHEMA}
            (root/MODEL_FILE).write_text(json.dumps(old))
            budget={'telemetry_allowed':True,'small_research_allowed':True}
            with patch('ai_training_worker.disk_budget',return_value=budget), \
                 patch('ai_training_worker.admission',return_value=False), \
                 patch('ai_training_worker.train',return_value=new) as fit:
                result=tick(root,NOW)
                self.assertEqual(result['state'],'MEMORY_DEFERRED')
                self.assertTrue(result['v7_sampling_changed'])
                fit.assert_not_called()
            with patch('ai_training_worker.disk_budget',return_value=budget), \
                 patch('ai_training_worker.admission',return_value=True), \
                 patch('ai_training_worker.train',return_value=new) as fit:
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED')
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
                fit.assert_called_once()
            self.assertEqual(json.loads((root/MODEL_FILE).read_text()),new)
            self.assertFalse(HEAVY_WORK_LOCK.locked())



    def test_multistrategy_schema_refits_once_and_preserves_admission(self):
        from v7_plan_learning import SCHEMA,PATH_READER,SAMPLING_PLAN
        from v7_historical_replay import REPLAY_SCHEMA,REPLAY_COVERAGE_PLAN
        from v7_signal_intelligence import SIGNAL_SCHEMA
        from v7_multistrategy import SCHEMA as MULTISTRATEGY_SCHEMA
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            iso=lambda t: datetime.fromtimestamp(t,timezone.utc).isoformat()
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':iso(NOW)}))
            old={'version':VERSION,'asof':iso(NOW-1),'mode':'PAPER_SHADOW_ONLY',
                 'order_authority':False,'auto_promotion':False,'model_id':'0123456789abcdef',
                 'trained_models':1,'models':{'pilot_stock':{'state':'TRAINED_SHADOW'}},
                 'sources':{'v7_plan_learning':{'schema':SCHEMA,'path_reader':PATH_READER,'sampling_plan':SAMPLING_PLAN},
                     'v7_replay':{'schema':REPLAY_SCHEMA,'coverage_plan':REPLAY_COVERAGE_PLAN,
                                  'signal_research':{'schema':SIGNAL_SCHEMA}}}}
            new={**old,'asof':iso(NOW),'sources':{**old['sources'],
                'v7_multistrategy':{'schema':MULTISTRATEGY_SCHEMA,'order_authority':False}}}
            (root/MODEL_FILE).write_text(json.dumps(old))
            budget={'telemetry_allowed':True,'small_research_allowed':True}
            with patch('ai_training_worker.disk_budget',return_value=budget), \
                 patch('ai_training_worker.admission',return_value=False), \
                 patch('ai_training_worker.train',return_value=new) as fit:
                r=tick(root,NOW)
                self.assertEqual(r['state'],'MEMORY_DEFERRED')
                self.assertTrue(r['v7_multistrategy_changed'])
                fit.assert_not_called()
            with patch('ai_training_worker.disk_budget',return_value=budget), \
                 patch('ai_training_worker.admission',return_value=True), \
                 patch('ai_training_worker.train',return_value=new) as fit:
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED')
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
                fit.assert_called_once()

    def test_crypto_sampler_revision_refreshes_once_under_existing_guards(self):
        from v7_plan_learning import SCHEMA, PATH_READER, SAMPLING_PLAN
        from v7_historical_replay import REPLAY_SCHEMA, REPLAY_COVERAGE_PLAN
        from v7_signal_intelligence import SIGNAL_SCHEMA
        from v7_multistrategy import SCHEMA as MULTISTRATEGY_SCHEMA
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
            (root/'status.json').write_text(json.dumps(
                {'paper': True, 'auth_ok': True, 'last_update': iso(NOW)}))
            old = {'version': VERSION, 'asof': iso(NOW-1), 'mode': 'PAPER_SHADOW_ONLY',
                   'order_authority': False, 'auto_promotion': False,
                   'model_id': '0123456789abcdef', 'trained_models': 1,
                   'models': {'decision_crypto': {'state': 'TRAINED_SHADOW'}},
                   'sources': {'v7_plan_learning': {'schema': SCHEMA,
                                                   'path_reader': PATH_READER,
                                                   'sampling_plan': SAMPLING_PLAN},
                               'v7_replay': {'schema': REPLAY_SCHEMA,
                                             'coverage_plan': REPLAY_COVERAGE_PLAN,
                                             'signal_research': {'schema': SIGNAL_SCHEMA}},
                               'v7_multistrategy': {'schema': MULTISTRATEGY_SCHEMA},
                               'decisions': {'crypto_coverage': {'plan': 'CRYPTO_FIXED_TIME_BUCKETS_V1',
                                                                  'state': 'PARTIAL', 'partial': True}}}}
            new = json.loads(json.dumps(old))
            new.update(asof=iso(NOW), model_id='1123456789abcdef')
            # Partial coverage remains partial: this marks which reader was
            # attempted, not validation, promotion, or proof of full coverage.
            new['sources']['decisions']['crypto_coverage']['traversal'] = 'symbol_round_robin_v1'
            (root/MODEL_FILE).write_text(json.dumps(old))
            budget = {'telemetry_allowed': True, 'small_research_allowed': True}
            with patch('ai_training_worker.disk_budget', return_value=budget), \
                 patch('ai_training_worker.admission', return_value=False), \
                 patch('ai_training_worker.train', return_value=new) as fit:
                result = tick(root, NOW)
                self.assertEqual(result['state'], 'MEMORY_DEFERRED')
                self.assertTrue(result['crypto_sampler_changed'])
                fit.assert_not_called()
                self.assertEqual(json.loads((root/MODEL_FILE).read_text()), old)
            with patch('ai_training_worker.disk_budget', return_value=budget), \
                 patch('ai_training_worker.admission', return_value=True), \
                 patch('ai_training_worker.train', return_value=new) as fit:
                self.assertEqual(tick(root, NOW)['state'], 'COMPLETED')
                self.assertEqual(tick(root, NOW+1)['state'], 'CURRENT')
                fit.assert_called_once()
            self.assertEqual(json.loads((root/MODEL_FILE).read_text()), new)
            self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_runtime_never_uses_blocked_budget_or_other_state_root(self):
        from ai_training_worker import runtime_training_allowed
        from trading_intelligence_v6 import read_current_model
        self.assertFalse(runtime_training_allowed({'new_entries_blocked':True,'remaining_bytes':23*1048576}))
        self.assertFalse(runtime_training_allowed({'new_entries_blocked':False,'remaining_bytes':15*1048576}))
        self.assertFalse(runtime_training_allowed({'new_entries_blocked':False}))
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(read_current_model(Path(d)),{})


    def expanded_model(self, now, records=900):
        # Representative bounded structured research diagnostics, not raw
        # market records or credentials. Retain every cohort and diagnostic.
        return {'version':VERSION,'asof':datetime.fromtimestamp(now,timezone.utc).isoformat(),
                'mode':'PAPER_SHADOW_ONLY','order_authority':False,'auto_promotion':False,
                'model_id':'1123456789abcdef','trained_models':1,
                'models':{'pilot_stock':{'state':'TRAINED_SHADOW'},
                          **{'v7_'+kind+'_'+market:{'state':'INSUFFICIENT_EVIDENCE',
                              'order_authority':False,'auto_promotion':False,'activation_ready':False}
                              for kind in ('entry','exit') for market in ('stock','crypto')}},
                'sources':{'v7_replay':{'diagnostics':[
                    {'observations':i,'matched':i//2,'missing':i-i//2,
                     'net_mark_bps':-12.25,'coverage_state':'PARTIAL'}
                    for i in range(records)]}}}

    def test_expanded_v7_model_is_archived_and_read_without_truncation(self):
        from research_archive import inventory
        from trading_intelligence_v6 import read_current_model
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            stamp=lambda t:datetime.fromtimestamp(t,timezone.utc).isoformat()
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,'last_update':stamp(NOW)}))
            old={**self.expanded_model(NOW-21601,1),'model_id':'0123456789abcdef'}
            (root/MODEL_FILE).write_text(json.dumps(old))
            new=self.expanded_model(NOW)
            self.assertGreater(len(json.dumps(new,separators=(',',':')).encode()),65536)
            self.assertLess(len(json.dumps(new,separators=(',',':')).encode()),262144)
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':True,'telemetry_allowed':True}),patch('ai_training_worker.admission',return_value=True),patch('ai_training_worker.train',return_value=new):
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED')
                self.assertEqual(read_current_model(root),{**new,'storage_mode':'PERSISTENT_FILE'})
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
                self.assertEqual(inventory(root)['records']['model'],2)
            self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_expanded_v7_model_in_ram_only_preserves_disk_and_authority(self):
        from trading_intelligence_v6 import read_current_model
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,
                'last_update':datetime.fromtimestamp(NOW,timezone.utc).isoformat()}))
            old=self.expanded_model(NOW-21601,1)
            (root/MODEL_FILE).write_text(json.dumps(old))
            before={p.name:p.read_bytes() for p in root.iterdir()}
            new=self.expanded_model(NOW)
            budget={'small_research_allowed':False,'telemetry_allowed':False,
                    'new_entries_blocked':False,'remaining_bytes':23*1048576}
            with patch('ai_training_worker.disk_budget',return_value=budget),patch('ai_training_worker.admission',return_value=True),patch('ai_training_worker.train',return_value=new):
                self.assertEqual(tick(root,NOW)['state'],'COMPLETED_RAM_ONLY')
                self.assertEqual(read_current_model(root),{**new,'storage_mode':'VOLATILE_RAM_ONLY'})
                self.assertEqual(tick(root,NOW+1)['state'],'CURRENT')
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})

    def test_model_over_archive_budget_remains_deferred_with_size_evidence(self):
        from trading_intelligence_v6 import read_current_model,publish_runtime_model
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'status.json').write_text(json.dumps({'paper':True,'auth_ok':True,
                'last_update':datetime.fromtimestamp(NOW,timezone.utc).isoformat()}))
            old=self.expanded_model(NOW-21601,1)
            (root/MODEL_FILE).write_text(json.dumps(old))
            before={p.name:p.read_bytes() for p in root.iterdir()}
            new=self.expanded_model(NOW,4000)
            raw=json.dumps(new,sort_keys=True,allow_nan=False,separators=(',',':')).encode()
            self.assertGreater(len(raw),262144)
            with patch('ai_training_worker.disk_budget',return_value={'small_research_allowed':True,'telemetry_allowed':True}),patch('ai_training_worker.admission',return_value=True),patch('ai_training_worker.train',return_value=new):
                result=tick(root,NOW)
            self.assertEqual(result,{'state':'SIZE_DEFERRED','model_bytes':len(raw),'limit_bytes':262144})
            self.assertEqual(before,{p.name:p.read_bytes() for p in root.iterdir()})
            self.assertEqual(read_current_model(root),{**old,'storage_mode':'PERSISTENT_FILE'})
            with self.assertRaisesRegex(ValueError,'runtime_model_size'):
                publish_runtime_model(root,raw)
            (root/MODEL_FILE).write_bytes(raw)
            self.assertEqual(read_current_model(root),{})
            self.assertFalse(HEAVY_WORK_LOCK.locked())



class TrainingCacheRecoveryTests(unittest.TestCase):
    def guard(self, raw, *, allowed=True, inactive=340):
        return {'allowed':allowed,'available':True,
                'cgroup_raw_headroom_bytes':raw*1048576,
                'cgroup_inactive_file_bytes':inactive*1048576,
                'cgroup_working_set_headroom_bytes':(raw+inactive)*1048576,
                'oom_kills':0}

    def test_cache_pressure_remeasured_before_admission(self):
        from ai_training_worker import TrainingAdmission
        before=self.guard(4)
        after=self.guard(160,inactive=184)
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status',side_effect=[before,after]) as status, \
             patch('ai_training_worker.release_history_cache',return_value=1) as release:
            self.assertTrue(TrainingAdmission(root)())
            release.assert_called_once_with(Path(root))
            self.assertEqual(status.call_count,2)
            for call in status.call_args_list:
                self.assertEqual(call.kwargs['reserve_mb'],192)

    def test_unsuccessful_advice_never_waives_raw_reserve(self):
        from ai_training_worker import TrainingAdmission
        low=self.guard(4)
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status',return_value=low), \
             patch('ai_training_worker.release_history_cache',return_value=1) as release:
            check=TrainingAdmission(root)
            for _ in range(10):
                self.assertFalse(check())
            self.assertEqual(release.call_count,2)


    def test_refilled_cache_allows_bounded_additional_measured_recoveries(self):
        from ai_training_worker import TrainingAdmission
        low = self.guard(32, inactive=280)
        recovered = self.guard(224, inactive=88)
        clock = [100.]
        snapshots = iter([low, recovered] * 8 + [low])
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status', side_effect=lambda **kw: next(snapshots)), \
             patch('ai_training_worker.release_history_cache', return_value=3) as release, \
             patch('ai_training_worker.time.monotonic', side_effect=lambda: clock[0]):
            check = TrainingAdmission(root)
            for _ in range(8):
                self.assertTrue(check())
                clock[0] += 10.
            self.assertFalse(check())
            self.assertEqual(release.call_count, 8)

    def test_weak_recovery_does_not_extend_original_advice_budget(self):
        from ai_training_worker import TrainingAdmission
        low = self.guard(120, inactive=192)
        weak = self.guard(129, inactive=183)
        clock = [100.]
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status', side_effect=[low, weak, low, weak, low]), \
             patch('ai_training_worker.release_history_cache', return_value=3) as release, \
             patch('ai_training_worker.time.monotonic', side_effect=lambda: clock[0]):
            check = TrainingAdmission(root)
            self.assertTrue(check())
            clock[0] += 10.
            self.assertTrue(check())
            clock[0] += 10.
            self.assertFalse(check())
            self.assertEqual(release.call_count, 2)

    def test_additional_recovery_is_rate_limited_and_rechecks_actual_reserves(self):
        from ai_training_worker import TrainingAdmission
        low = self.guard(32, inactive=280)
        recovered = self.guard(224, inactive=88)
        unsafe = self.guard(32, allowed=False, inactive=20)
        clock = [100.]
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status', side_effect=[
                 low, recovered, low, recovered, low, low, unsafe, low]), \
             patch('ai_training_worker.release_history_cache', return_value=3) as release, \
             patch('ai_training_worker.time.monotonic', side_effect=lambda: clock[0]):
            check = TrainingAdmission(root)
            self.assertTrue(check())
            clock[0] += 10.
            self.assertTrue(check())
            clock[0] += 1.
            self.assertFalse(check())  # no new advice in the extension cooldown
            clock[0] += 10.
            self.assertFalse(check())  # actual remeasurement after advice is unsafe
            clock[0] += 10.
            self.assertFalse(check())  # failed recovery cannot extend the budget
            self.assertEqual(release.call_count, 3)

    def test_true_working_set_pressure_and_unknown_state_do_not_reclaim(self):
        from ai_training_worker import TrainingAdmission
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.release_history_cache') as release:
            for low in (self.guard(4,allowed=False,inactive=20),
                        {'allowed':False,'available':False},
                        self.guard(4,inactive=20)):
                with patch('ai_training_worker.export_memory_status',return_value=low):
                    self.assertFalse(TrainingAdmission(root)())
            release.assert_not_called()

    def test_already_healthy_does_not_evict_history(self):
        from ai_training_worker import TrainingAdmission
        with tempfile.TemporaryDirectory() as root, \
             patch('ai_training_worker.export_memory_status',return_value=self.guard(128,inactive=80)), \
             patch('ai_training_worker.release_history_cache') as release:
            self.assertTrue(TrainingAdmission(root)())
            release.assert_not_called()

    def test_advice_only_on_known_regular_history_file_not_wal_or_symlink(self):
        import os
        from ai_training_worker import release_history_cache
        if not all(hasattr(os,k) for k in ('posix_fadvise','POSIX_FADV_DONTNEED','O_NOFOLLOW')):
            self.skipTest('Linux file advice unavailable')
        mib=1048576
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            db=root/'learning_v3.sqlite'
            with db.open('wb') as f:
                f.write(b'header')
                f.truncate(48*mib)
            wal=root/'learning_v3.sqlite-wal'
            wal.write_bytes(b'preserve WAL')
            unrelated=root/'unrelated'
            unrelated.write_bytes(b'preserve unrelated')
            (root/'runtime_audit.sqlite').symlink_to(unrelated)
            (root/'research_archive.sqlite').mkdir()
            before=db.stat().st_size
            observed=[]
            def advice(fd,offset,length,flag):
                self.assertEqual(os.fstat(fd).st_ino,db.stat().st_ino)
                observed.append((offset,length,flag))
            with patch('ai_training_worker.os.posix_fadvise',side_effect=advice):
                self.assertEqual(release_history_cache(root),1)
            self.assertEqual(observed,[(16*mib,16*mib,os.POSIX_FADV_DONTNEED)])
            self.assertEqual(db.stat().st_size,before)
            with db.open('rb') as f:
                self.assertEqual(f.read(6),b'header')
            self.assertEqual(wal.read_bytes(),b'preserve WAL')
            self.assertEqual(unrelated.read_bytes(),b'preserve unrelated')

    def test_failed_file_advice_is_best_effort(self):
        import os
        from ai_training_worker import release_history_cache
        if not all(hasattr(os,k) for k in ('posix_fadvise','POSIX_FADV_DONTNEED','O_NOFOLLOW')):
            self.skipTest('Linux file advice unavailable')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with (root/'learning_v3.sqlite').open('wb') as f:
                f.truncate(48*1048576)
            with patch('ai_training_worker.os.posix_fadvise',side_effect=OSError('fixture')):
                self.assertEqual(release_history_cache(root),0)
