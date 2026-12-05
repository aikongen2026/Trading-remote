"""Synthetic PAPER evidence: no broker credentials, orders or network."""
import copy
import json
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from market_learning import MarketLearning,VERSION,UNIVERSE,PERIOD
from research_archive import NAME,append,archive_json,archive_bars,inventory,restore_windows
from tests.test_market_learning import BASE,bars,states


class PersistentResearchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)

    def test_frozen_and_settled_survive_restart_without_refreezing(self):
        a=MarketLearning(BASE,self.root)
        frozen=copy.deepcopy(a.tick(BASE,states(BASE),lambda _:bars(BASE),
                                    paper=True,enabled=True)[0]['window'])
        b=MarketLearning(BASE+5,self.root)
        self.assertEqual(b.tick(BASE+5,states(BASE+5,200),lambda _:bars(BASE),
                                paper=True,enabled=True),[])
        self.assertEqual(b.pending,frozen)
        ev=b.tick(BASE+PERIOD,states(BASE+PERIOD,110),lambda _:bars(BASE+PERIOD),
                  paper=True,enabled=True)
        self.assertEqual(ev[0]['event'],'SETTLED')
        c=MarketLearning(BASE+PERIOD+5,self.root)
        c.tick(BASE+PERIOD+5,states(BASE+PERIOD+5),lambda _:bars(BASE+PERIOD),
               paper=True,enabled=True)
        self.assertEqual(c.report()['storage'],'PERSISTENT_SQLITE')
        self.assertEqual(c.report()['completed_windows'],1)
        self.assertEqual(c.report()['archived_completed_windows'],1)
        self.assertEqual(c.windows[0],b.windows[0])
        self.assertEqual(inventory(self.root)['records']['window_settled'],1)

    def test_partial_exit_survives_restart_and_late_missing_is_not_zero(self):
        a=MarketLearning(BASE,self.root)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True)
        s=states(BASE+PERIOD,110)
        del s[UNIVERSE[-1]]
        a.tick(BASE+PERIOD,s,lambda _:[],paper=True,enabled=True)
        b=MarketLearning(BASE+PERIOD+91,self.root)
        b.tick(BASE+PERIOD+91,states(BASE+PERIOD+91,999),lambda _:[],
               paper=True,enabled=True)
        self.assertIsNone(b.windows[0]['rows'][-1]['net'])
        self.assertEqual(b.windows[0]['rows'][0]['net'],a.pending['rows'][0]['net'])
        self.assertEqual(inventory(self.root)['records']['window_progress'],1)

    def test_failed_write_preserves_pending(self):
        a=MarketLearning(BASE,self.root)
        with patch('research_archive.save_window',side_effect=sqlite3.OperationalError):
            self.assertEqual(a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True),[])
            self.assertIsNone(a.pending)
        a.tick(BASE+5,states(BASE+5),lambda _:bars(BASE),paper=True,enabled=True)
        self.assertIsNotNone(a.pending)
        with patch('research_archive.save_window',side_effect=sqlite3.OperationalError):
            a.tick(BASE+PERIOD,states(BASE+PERIOD,110),lambda _:[],
                   paper=True,enabled=True)
            self.assertIsNotNone(a.pending)
            self.assertEqual(len(a.windows),0)
        a.tick(BASE+PERIOD+5,states(BASE+PERIOD+5,999),lambda _:[],
               paper=True,enabled=True)
        self.assertEqual(len(a.windows),1)
        self.assertLess(a.windows[0]['rows'][0]['net'],2000)

    def test_storage_guard_and_no_live_writes(self):
        a=MarketLearning(BASE,self.root)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=False,enabled=True)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True,storage_allowed=False)
        self.assertFalse((self.root/NAME).exists())

    def test_models_versions_bar_revisions_and_idempotence(self):
        name='trading_ai_models_v6.json'
        old={'model_id':'old','order_authority':False}
        new={'model_id':'new','order_authority':False}
        (self.root/name).write_text(json.dumps(old))
        archive_json(self.root,'model',name,new)
        archive_json(self.root,'model',name,new)
        self.assertEqual(inventory(self.root)['records']['model'],2)
        self.assertEqual(json.loads((self.root/name).read_text()),old)
        data={'BTC/USD':bars(BASE,3)}
        self.assertEqual(archive_bars(self.root,data,'crypto_research_cache',now=BASE),3)
        self.assertEqual(archive_bars(self.root,data,'crypto_research_cache',now=BASE+60),0)
        changed=copy.deepcopy(data)
        changed['BTC/USD'][0]['v']=2
        self.assertEqual(archive_bars(self.root,changed,'crypto_research_cache',now=BASE+60),1)
        self.assertEqual(inventory(self.root)['bar_revisions'],4)
        self.assertTrue(append(self.root,'window_frozen','test',{'a':1},immutable=True))
        self.assertFalse(append(self.root,'window_frozen','test',{'a':1},immutable=True))
        with self.assertRaisesRegex(ValueError,'conflict'):
            append(self.root,'window_frozen','test',{'a':2},immutable=True)

    def test_extended_backup_roundtrip(self):
        from local_backup_export import make_archive,EVIDENCE_FILES
        a=MarketLearning(BASE,self.root)
        a.tick(BASE,states(BASE),lambda _:bars(BASE),paper=True,enabled=True)
        a.tick(BASE+PERIOD+91,{},lambda _:[],paper=True,enabled=True)
        for n in EVIDENCE_FILES:
            with sqlite3.connect(self.root/n) as db:
                db.execute('CREATE TABLE fixture(value INTEGER)')
        for extended in (False,True):
            stream,_,manifest=make_archive(self.root,extended=extended)
            try:
                with zipfile.ZipFile(stream) as z:
                    self.assertEqual(NAME in z.namelist(),extended)
                    if extended:
                        restored=self.root/'restored'
                        restored.mkdir()
                        (restored/NAME).write_bytes(z.read(NAME))
                        completed,pending,count=restore_windows(restored,VERSION,1,BASE+PERIOD+91)
                        self.assertEqual(count,1)
                        self.assertEqual(completed[0],a.windows[0])
                        self.assertIsNone(pending)
            finally:
                stream.close()

    def test_audit_and_edge_retain_old_records_and_bar_revisions(self):
        from runtime_audit import RuntimeAudit,read_evidence
        from alpaca_v49 import EventRecorder
        audit=RuntimeAudit(self.root)
        old='2020-01-01T00:00:00+00:00'
        with sqlite3.connect(audit.path) as db:
            db.execute('INSERT INTO events(ts,kind,symbol,payload) VALUES(?,?,?,?)',
                       (old,'fixture','AAPL','{"old":true}'))
        with patch('resource_policy.telemetry_allowed',return_value=True):
            audit.capture_bars({'AAPL':[{'t':old,'c':100}]},'iex')
            audit.last_capture=0
            audit.capture_bars({'AAPL':[{'t':old,'c':101}]},'iex')
        with sqlite3.connect(audit.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],1)
            self.assertEqual(json.loads(db.execute('SELECT payload FROM bars').fetchone()[0])['c'],101)
            self.assertEqual(json.loads(db.execute('SELECT payload FROM bar_revisions').fetchone()[0])['c'],100)
        report=read_evidence(self.root,old,'2020-01-02T00:00:00+00:00')
        self.assertEqual(len(report['events']),1)
        self.assertEqual(report['bars']['AAPL'][0]['c'],101)
        edge=EventRecorder(str(self.root))
        with sqlite3.connect(edge.path) as db:
            db.execute('INSERT INTO events(ts,kind,symbol,payload) VALUES(?,?,?,?)',
                       (old,'old','AAPL','{}'))
        edge.event('EDGE_START')
        with sqlite3.connect(edge.path) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],2)
        self.assertNotIn('old',edge.summary()['event_counts'])

    def test_extended_limit_requires_verified_expanded_mount(self):
        from local_backup_export import evidence_db_limit,MAX_EVIDENCE_DB_BYTES,MAX_EXPANDED_DB_BYTES
        with patch('resource_policy.disk_budget',return_value={'capacity_profile':'EXPANDED_VERIFIED'}):
            self.assertEqual(evidence_db_limit(self.root,True),MAX_EXPANDED_DB_BYTES)
            self.assertEqual(evidence_db_limit(self.root,False),MAX_EVIDENCE_DB_BYTES)
        with patch('resource_policy.disk_budget',return_value={'capacity_profile':'LEGACY'}):
            self.assertEqual(evidence_db_limit(self.root,True),MAX_EVIDENCE_DB_BYTES)
