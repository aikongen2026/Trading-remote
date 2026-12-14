import gzip
import hashlib
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import learning_offload as lo

NOW = datetime(2026, 12, 14, 3, 0, tzinfo=UTC).timestamp()


def make_db(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE decisions(id INTEGER PRIMARY KEY, ts TEXT, event_type TEXT, symbol TEXT, payload TEXT)')
        rows = []
        for day in ('2026-11-01', '2026-11-02', '2026-11-03', '2026-11-20', '2026-12-10'):
            for i in range(5):
                rows.append((f'{day}T10:0{i}:00Z', 'SNAPSHOT', 'SPY', 'x' * 50))
            rows.append((f'{day}T11:00:00Z', 'ENTRY', 'SPY', 'keep'))
        db.executemany('INSERT INTO decisions(ts,event_type,symbol,payload) VALUES(?,?,?,?)', rows)


def counts(path):
    with closing(sqlite3.connect(path)) as db, db:
        return dict(db.execute('SELECT event_type,count(*) FROM decisions GROUP BY event_type').fetchall())


class OffloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / 'state'
        self.root.mkdir()
        self.out = base / 'work'
        self.out.mkdir()
        self.db = self.root / lo.DB_NAME
        make_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def prepare(self, now=NOW):
        with patch('memory_runtime.export_memory_status', return_value={'allowed': True}):
            return lo.prepare(self.root, now, session_blocked=lambda: False, out_dir=self.out)

    def upload(self, mode, state='UPLOAD_UI_CONFIRMED'):
        pending = lo.read_state(self.root)['pending']
        sha = hashlib.sha256(b'cipher').hexdigest()
        name = f"Tradingbot_Laering_{pending['day']}_{sha[:12]}.trbk"
        size = pending['plain_bytes'] + lo.ENVELOPE_OVERHEAD
        return name, sha, lo.record_upload(self.root, name, sha, size, state, mode=mode, sleep=lambda _: None)

    def test_export_is_a_checked_multi_day_copy_of_snapshots_only(self):
        res = self.prepare()
        self.assertEqual(res['state'], 'PREPARED')
        pending = lo.read_state(self.root)['pending']
        self.assertEqual((pending['day'], pending['last_day'], pending['rows']), ('2026-11-01', '2026-11-04', 15))
        raw = gzip.decompress(Path(pending['file']).read_bytes())
        self.assertEqual(hashlib.sha256(Path(pending['file']).read_bytes()).hexdigest(), pending['plain_sha256'])
        copy = self.out / 'check.sqlite'
        copy.write_bytes(raw)
        self.assertEqual(counts(copy), {'SNAPSHOT': 15})
        self.assertEqual(counts(self.db), {'SNAPSHOT': 25, 'ENTRY': 5})  # nothing removed yet

    def test_keep_window_is_never_exported(self):
        self.assertEqual(lo._until('2026-11-28', NOW), '2026-11-30')
        self.assertIsNone(lo.oldest_day(self.db, NOW, after='2026-11-20'))

    def test_pc_verified_waits_for_matching_check_then_removes(self):
        self.prepare()
        name, sha, res = self.upload('PC_VERIFIED')
        self.assertEqual(res['state'], 'AWAITING_PC_CHECK')
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)
        self.assertIsNone(lo.next_chunk(self.root))  # no second upload while waiting
        self.assertEqual(self.prepare(NOW + 7200)['state'], 'PENDING')
        self.assertEqual(lo.confirm_verified(self.root, name, '0' * 64, mode='PC_VERIFIED')['state'], 'VERIFY_REJECTED')
        self.assertEqual(lo.confirm_verified(self.root, name, sha, mode='COPY_ONLY')['state'], 'MODE_NOT_PC_VERIFIED')
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)
        res = lo.confirm_verified(self.root, name, sha, mode='PC_VERIFIED', sleep=lambda _: None)
        self.assertEqual((res['state'], res['removed_rows']), ('MOVED', 15))
        self.assertEqual(counts(self.db), {'SNAPSHOT': 10, 'ENTRY': 5})
        state = lo.read_state(self.root)
        self.assertEqual(state['done_through'], '2026-11-04')
        self.assertEqual(state['receipts'][-1]['verified_by'], 'PC_ONEDRIVE_SHA256')
        self.assertEqual(self.prepare(NOW + 7200)['day'], '2026-11-20')

    def test_receipt_must_match_name_day_hash_and_size(self):
        self.prepare()
        pending = lo.read_state(self.root)['pending']
        sha = 'b' * 64
        good = f"Tradingbot_Laering_{pending['day']}_{sha[:12]}.trbk"
        size = pending['plain_bytes'] + lo.ENVELOPE_OVERHEAD
        bad = [
            (good.replace('11-01', '11-02'), sha, size, 'UPLOAD_UI_CONFIRMED'),
            (good, 'c' * 64, size, 'UPLOAD_UI_CONFIRMED'),
            (good, sha, size + 1, 'UPLOAD_UI_CONFIRMED'),
            (good, sha, size, 'SOMETHING_ELSE'),
        ]
        for args in bad:
            self.assertEqual(lo.record_upload(self.root, *args, mode='UPLOAD_RECEIPT')['state'], 'RECEIPT_REJECTED')
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)

    def test_uncertain_upload_is_retried_and_removes_nothing(self):
        self.prepare()
        _, _, res = self.upload('UPLOAD_RECEIPT', state='UPLOAD_UI_UNCERTAIN')
        self.assertEqual(res['state'], 'UPLOAD_UNCERTAIN')
        self.assertIsNone(lo.next_chunk(self.root))  # wait for the PC check first
        self.assertIsNotNone(lo.next_chunk(self.root, now=time.time() + lo.RETRY_UNCERTAIN_SEC + 60))
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)

    def test_pc_check_can_confirm_any_earlier_uncertain_attempt(self):
        self.prepare()
        pending = lo.read_state(self.root)['pending']
        size = pending['plain_bytes'] + lo.ENVELOPE_OVERHEAD
        sent = []
        for blob in (b'first', b'second'):
            sha = hashlib.sha256(blob).hexdigest()
            name = f"Tradingbot_Laering_{pending['day']}_{sha[:12]}.trbk"
            res = lo.record_upload(self.root, name, sha, size, 'UPLOAD_UI_UNCERTAIN', mode='PC_VERIFIED')
            self.assertEqual(res['state'], 'UPLOAD_UNCERTAIN')
            sent.append((name, sha))
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)
        self.assertEqual(lo.confirm_verified(self.root, sent[0][0], sent[1][1], mode='PC_VERIFIED')['state'],
                         'VERIFY_REJECTED')
        res = lo.confirm_verified(self.root, *sent[0], mode='PC_VERIFIED', sleep=lambda _: None)
        self.assertEqual((res['state'], res['removed_rows'], res['remote_name']), ('MOVED', 15, sent[0][0]))

    def test_copy_only_never_removes(self):
        self.prepare()
        _, _, res = self.upload('COPY_ONLY')
        self.assertEqual((res['state'], res['removed_rows']), ('COPIED', 0))
        self.assertEqual(counts(self.db)['SNAPSHOT'], 25)

    def test_rows_changed_after_export_block_removal(self):
        self.prepare()
        name, sha, _ = self.upload('PC_VERIFIED')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO decisions(ts,event_type,symbol,payload) VALUES('2026-11-02T12:00:00Z','SNAPSHOT','SPY','late')")
        res = lo.confirm_verified(self.root, name, sha, mode='PC_VERIFIED', sleep=lambda _: None)
        self.assertEqual(res['removed_rows'], 15)  # a row written later is not in the copy and stays
        self.assertEqual(counts(self.db)['SNAPSHOT'], 11)

    def test_exported_rows_missing_block_removal(self):
        self.prepare()
        name, sha, _ = self.upload('PC_VERIFIED')
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("DELETE FROM decisions WHERE id=(SELECT min(id) FROM decisions)")
        with self.assertRaisesRegex(ValueError, 'ROWS_CHANGED'):
            lo.confirm_verified(self.root, name, sha, mode='PC_VERIFIED', sleep=lambda _: None)
        self.assertEqual(counts(self.db)['SNAPSHOT'], 24)

    def test_equity_session_and_hourly_pacing(self):
        with patch('memory_runtime.export_memory_status', return_value={'allowed': True}):
            self.assertEqual(lo.prepare(self.root, NOW, session_blocked=lambda: True, out_dir=self.out)['state'],
                             'DEFERRED_EQUITY_SESSION')
        self.prepare()
        lo.write_state(self.root, {**lo.read_state(self.root), 'pending': None})
        self.assertEqual(self.prepare(NOW + 60)['state'], 'NOT_DUE')

    def test_default_mode_is_owner_choice(self):
        self.assertEqual(lo.REMOVAL_MODE, 'PC_VERIFIED')


class RelayOffloadTests(unittest.TestCase):
    def test_routes_need_identity_and_verify_needs_manual_run(self):
        from flask import Flask
        from archive_relay import register
        with tempfile.TemporaryDirectory() as d, patch.dict('os.environ', {'ALPACA_PAPER': 'true'}):
            app = Flask(__name__)
            register(app, Path(d))
            client = app.test_client()
            self.assertEqual(client.get('/api/archive-relay/offload-next').status_code, 401)
            self.assertEqual(client.post('/api/archive-relay/offload-verified', json={}).status_code, 401)
            with patch('archive_relay.authorized', return_value=True), \
                    patch('evidence_backup_jobs._backup_conflicts_with_us_stock_session', return_value=True):
                self.assertEqual(client.get('/api/archive-relay/offload-next').get_json()['deferred'], 'equity_session')
            with patch('archive_relay.authorized', return_value=True), \
                    patch('evidence_backup_jobs._backup_conflicts_with_us_stock_session', return_value=False):
                body = client.get('/api/archive-relay/offload-next').get_json()
                self.assertIsNone(body['chunk'])
                self.assertEqual(body['summary']['mode'], 'PC_VERIFIED')
                res = client.post('/api/archive-relay/offload-verified', json={'name': 'x', 'sha256': 'y'})
                self.assertEqual(res.status_code, 409)

    def test_workflow_exposes_manual_verify_input(self):
        wf = (Path(__file__).resolve().parents[1] / '.github/workflows/automatic-onedrive-archive.yml').read_text()
        self.assertIn('offload_verify:', wf)
        self.assertIn('OFFLOAD_VERIFY: ${{ github.event.inputs.offload_verify }}', wf)

    def test_manual_verify_run_only_confirms(self):
        from unittest.mock import Mock
        from scripts import automatic_onedrive_archive as runner
        sha = 'd' * 64
        resp = Mock(status_code=200)
        resp.json.return_value = {'state': 'MOVED'}
        env = {'GITHUB_EVENT_NAME': 'workflow_dispatch', 'ONEDRIVE_REQUEST_URL': 'synthetic',
               'OFFLOAD_VERIFY': f'Tradingbot_Laering_2026-11-01_{sha[:12]}.trbk:{sha}'}
        with patch.dict('os.environ', env), patch.object(runner, 'call', return_value=resp) as call, \
                patch.object(runner, 'archive_main') as archive, patch.object(runner, 'upload') as upload:
            self.assertEqual(runner.main(), 0)
            archive.assert_not_called()
            upload.assert_not_called()
            call.assert_called_once_with('POST', 'offload-verified', json={
                'name': f'Tradingbot_Laering_2026-11-01_{sha[:12]}.trbk', 'sha256': sha})


if __name__ == '__main__':
    unittest.main()
