"""Regression fixtures: no broker, no network, no actual secret payloads."""
import json
import os
import random
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask
from archive_safety import PATTERN, _PREFIXES, candidate_match, verify_no_credentials, credential_location, CredentialPatternBlocked
from resource_policy import disk_budget, small_research_allowed
from research_routes import register_research
from symbol_pnl import build_realized_report


class RecoveryTests(unittest.TestCase):
    def test_report_only_keeps_existing_entry_and_physical_reserves(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'TRADINGBOT_STATE_BUDGET_MB':'64'}):
            p = Path(root) / 'learning_v3.sqlite'
            with p.open('wb') as stream:
                stream.truncate(39*1024*1024)
            b = disk_budget(root, refresh=True)
            self.assertFalse(b['telemetry_allowed'])
            self.assertTrue(small_research_allowed(b))
            self.assertFalse(b['new_entries_blocked'])
            self.assertEqual(b['remaining_mb'],25)
            self.assertIn('physical_free_mb', b)
            with p.open('wb') as stream:
                stream.truncate(45*1024*1024)
            self.assertFalse(small_research_allowed(disk_budget(root, refresh=True)))
            self.assertTrue(p.exists())

    def test_bounded_report_uses_existing_candles_without_growing_history(self):
        class InlineThread:
            def __init__(self, *, target, **kwargs): self.target = target
            def start(self): self.target()
        budget = {'remaining_mb':25, 'small_research_allowed':True, 'telemetry_allowed':False}
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'ALPACA_PAPER':'true'}):
            app=Flask(__name__)
            app.extensions['paper_research_backfill']=Mock()
            def read_json(path, default):
                try:
                    return json.loads(Path(path).read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    return default
            register_research(app, root, read_json, lambda: True)
            with patch('research_routes.threading.Thread', InlineThread), \
                 patch('research_routes.disk_budget', return_value=budget), \
                 patch('memory_runtime.export_memory_status', return_value={'allowed':True}), \
                 patch('research_routes.load_candles', return_value={}), \
                 patch('research_routes.load_long_history', return_value={}), \
                 patch('research_routes.save_long_history') as save, \
                 patch('research_routes.comparison', return_value={'bars':0,'selection':{'state':'NO_VALIDATED_CANDIDATE'}}), \
                 patch('research_routes.edge_diagnostics', return_value={}), \
                 patch('research_routes.calibration_review', return_value={}), \
                 patch('research_routes.realized_review', return_value={}):
                client=app.test_client()
                self.assertEqual(client.post('/api/research/run',json={}).status_code,202)
                result=client.get('/api/research').get_json()['results']
                self.assertEqual(result['storage_mode'],'bounded_existing_history')
                self.assertFalse(result['history_persisted'])
                save.assert_not_called()
                app.extensions['paper_research_backfill'].assert_not_called()

    def test_prefilter_equivalent_to_original_guard(self):
        rng=random.Random(2026)
        for _ in range(3000):
            prefix=rng.choice(_PREFIXES)
            prefix=bytes(c-32 if 97<=c<=122 and rng.randrange(2) else c for c in prefix)
            data=(rng.randbytes(rng.randrange(40))+rng.choice([b'',b'"',b"'",b' ',b'x'])+
                  prefix+rng.choice([b' ',b'\t',b'" : "',b'=',b''])+
                  rng.choice([b'12345678901234567890',b'notasecret',b'null',b'  abcdefghijkLMNOP',b'false',b''])+
                  rng.randbytes(rng.randrange(40)))
            self.assertEqual(bool(PATTERN.search(data)),bool(candidate_match(data)))
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'learning_v3.sqlite'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE decisions(context_json TEXT)')
                db.execute('INSERT INTO decisions VALUES(?)', ('authorization=syntheticfixture123456789',))
            with self.assertRaises(CredentialPatternBlocked) as err:
                verify_no_credentials(path)
            diagnostic=credential_location(path,err.exception)
            self.assertEqual(diagnostic['pattern_class'],'authorization')
            self.assertNotIn('syntheticfixture',str(diagnostic))
            self.assertEqual(str(err.exception),'ARCHIVE_CREDENTIAL_PATTERN_BLOCKED')

    def test_cash_receipt_documented_by_alpaca_unknown_activity_remains_fail_closed(self):
        now=datetime(2026,12,4,tzinfo=UTC)
        def report(row):
            return build_realized_report([row],[],asof=now,history_since=now-timedelta(days=35))
        cash=report({'activity_type':'CSR','net_amount':'-1','date':'2026-12-03'})
        self.assertEqual(cash['state'],'OK')
        unknown=report({'activity_type':'PRIVATE_SYNTHETIC_UNKNOWN','date':'2026-12-03'})
        self.assertEqual(unknown['state'],'UNAVAILABLE')
        self.assertEqual(unknown['unscoped_activity_counts'],{'unknown_activity_code':1})

if __name__=='__main__':
    unittest.main()
