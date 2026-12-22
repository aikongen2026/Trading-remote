"""Async PAPER backup job guard tests (no network or Render activity)."""
import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from evidence_backup_jobs import BackupJobManager
from local_backup_export import EVIDENCE_FILES


class BackupJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.mockenv = patch.dict(os.environ, {"ALPACA_PAPER": "true"})
        self.mockenv.start()
        self.addCleanup(self.mockenv.stop)
        for name in EVIDENCE_FILES:
            with sqlite3.connect(self.root / name) as db:
                db.execute("create table evidence (x integer)")
                db.execute("insert into evidence values (1)")
        self.manager = BackupJobManager()
        self.addCleanup(self.manager._discard)
        self.meter(2.97)

    def ready_http_download(self):
        """Exercise the real Flask/Werkzeug close lifecycle, with a tiny file."""
        import control_server as cs
        import evidence_backup_jobs as jobs
        for module, name, value in (
            (cs, "AUTH_REQUIRED", False),
            (cs, "STATE_DIR", self.root),
            (jobs, "BACKUP_JOBS", self.manager),
        ):
            mocked = patch.object(module, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)
        data = b"PK" + b"synthetic-evidence" * 2048
        handle = tempfile.TemporaryFile("w+b")
        handle.write(data)
        handle.seek(0)
        self.addCleanup(handle.close)
        self.manager.job = {
            "id": "synthetic-http-backup", "phase": "ready", "handle": handle,
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "completed_monotonic": time.monotonic(), "size_bytes": len(data),
            "zip_sha256": hashlib.sha256(data).hexdigest(), "error": "",
        }
        return cs.app.test_client(), handle, data

    def meter(self, used, source="render_api"):
        (self.root / "render_usage.json").write_text(json.dumps({
            "source": source, "used_gb": used, "cap_gb": 5,
            "checked_at": datetime.now(timezone.utc).isoformat()
        }))

    def test_large_export_yields_to_us_equity_market_without_affecting_trading(self):
        from evidence_backup_jobs import _backup_conflicts_with_us_stock_session
        busy = datetime(2026, 12, 3, 18, 30, tzinfo=timezone.utc)
        quiet = datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc)
        weekend = datetime(2026, 12, 5, 18, 30, tzinfo=timezone.utc)
        with patch.dict(os.environ, {"RENDER": "true"}):
            self.assertTrue(_backup_conflicts_with_us_stock_session(busy))
            self.assertFalse(_backup_conflicts_with_us_stock_session(quiet))
            self.assertFalse(_backup_conflicts_with_us_stock_session(weekend))
            with patch("evidence_backup_jobs.datetime") as clock:
                clock.now.return_value = busy
                result, code = self.manager.start(self.root)
            self.assertEqual(code, 429)
            self.assertEqual(result["error"], "backup_deferred_equity_session")
            self.assertEqual(self.manager.status()["phase"], "idle")
        with patch.dict(os.environ, {"RENDER": "false"}):
            self.assertFalse(_backup_conflicts_with_us_stock_session(busy))

    def test_owner_exception_only_encrypted_afterhours_and_budget_health(self):
        from evidence_backup_jobs import owner_afterhours_window
        after = datetime(2026,12,4,22,0,tzinfo=timezone.utc)
        regular = datetime(2026,12,4,18,0,tzinfo=timezone.utc)
        later = datetime(2026,12,7,22,0,tzinfo=timezone.utc)
        with patch.dict(os.environ, {"RENDER":"true"}):
            self.assertTrue(owner_afterhours_window(after))
            self.assertFalse(owner_afterhours_window(regular))
            self.assertFalse(owner_afterhours_window(later))
            with patch('evidence_backup_jobs._backup_conflicts_with_us_stock_session',return_value=True),patch('evidence_backup_jobs.owner_afterhours_window',return_value=True),patch('evidence_backup_jobs.manual_archive_health',return_value='manual_archive_engine_busy') as health:
                self.assertEqual(self.manager.start(self.root,profile='legacy',owner_afterhours=True)[1],429)
                self.assertEqual(self.manager.start(self.root,profile='encrypted')[0]['error'],'backup_deferred_equity_session')
                health.assert_not_called()
                self.assertEqual(self.manager.start(self.root,profile='encrypted',owner_afterhours=True)[0]['error'],'manual_archive_engine_busy')
                self.meter(4.99)
                self.assertEqual(self.manager.start(self.root,profile='encrypted',owner_afterhours=True)[0]['error'],'render_bandwidth_budget_low')
                self.meter(1)
                health.return_value=''
                with patch('evidence_backup_jobs.threading.Thread') as worker:
                    state,code=self.manager.start(self.root,profile='encrypted',owner_afterhours=True)
                self.assertEqual(code,202)
                self.assertTrue(state['owner_afterhours_override'])
                worker.return_value.start.assert_called_once()
                self.manager.job.update(phase='ready',size_bytes=2,handle=__import__('io').BytesIO(b'PK'),zip_sha256='x')
                health.return_value='manual_archive_engine_busy'
                self.assertEqual(self.manager.begin_download(self.root,profile='encrypted')[1],'manual_archive_engine_busy')
                health.return_value=''
                download,error=self.manager.begin_download(self.root,profile='encrypted')
                self.assertEqual(error,'')
                self.assertTrue(download['owner_afterhours_override'])
    def test_manual_health_fails_closed(self):
        from evidence_backup_jobs import manual_archive_health
        report={'paper':True,'auth_ok':True,'engine_state':'RUNNING','stock_session':'AFTERHOURS','kill':False,
                'last_update':datetime.now(timezone.utc).isoformat(),'cycle_duration_sec':1.,
                'order_audit':{'verified':True,'partially_filled_open':0}}
        with patch('memory_runtime.export_memory_status',return_value={'allowed':True}) as memory:
            self.assertEqual(manual_archive_health(self.root),'manual_archive_status_unavailable')
            (self.root/'status.json').write_text(json.dumps(report))
            self.assertEqual(manual_archive_health(self.root),'')
            (self.root/'status.json').write_text(json.dumps({**report,'stock_session':'REGULAR'}))
            self.assertEqual(manual_archive_health(self.root),'manual_archive_engine_busy')
            (self.root/'status.json').write_text(json.dumps({**report,'cycle_duration_sec':4}))
            self.assertEqual(manual_archive_health(self.root),'manual_archive_engine_busy')
            memory.return_value={'allowed':False}
            self.assertEqual(manual_archive_health(self.root),'manual_archive_memory_low')

    def test_async_build_ready_download_and_cleanup(self):
        result, code = self.manager.start(self.root)
        self.assertEqual(code, 202)
        self.assertEqual(result["phase"], "building")
        for _ in range(100):
            status = self.manager.status()
            if status["phase"] != "building":
                break
            time.sleep(0.02)
        self.assertEqual(status["phase"], "ready")
        self.assertTrue(status["zip_sha256"])
        with self.manager.lock:
            job, err = self.manager.begin_download(self.root)
        self.assertFalse(err)
        self.assertEqual(job["job_id"], status["id"])
        self.assertEqual(job["handle"].read(2), b"PK")
        self.manager.finish_download(job["job_id"])
        self.assertEqual(self.manager.status()["phase"], "idle")

    def test_live_progress_fields_and_stalled_build_has_no_fake_ready_state(self):
        result, code = self.manager.start(self.root)
        self.assertEqual(code, 202)
        self.assertIn("elapsed_seconds", result)
        for _ in range(150):
            state = self.manager.status()
            if state["phase"] != "building":
                break
            time.sleep(0.015)
        self.assertEqual(state["phase"], "ready")
        self.assertEqual(state["stage"], "ready")
        self.assertGreaterEqual(state["elapsed_seconds"], 0)
        self.assertIsInstance(state["database_pages_percent"], (type(None), int))

    def test_budget_low_blocks_before_any_archiving(self):
        self.meter(4.96)
        result, code = self.manager.start(self.root)
        self.assertEqual(code, 429)
        self.assertEqual(result["error"], "render_bandwidth_budget_low")
        self.assertEqual(self.manager.status()["phase"], "idle")

    def test_optional_databases_and_wal_count_toward_bandwidth_guard(self):
        from local_backup_export import EXTENDED_EVIDENCE_FILES
        self.meter(1)
        base,_=self.manager._size_and_budget(self.root,'encrypted')
        (self.root/'market_discovery.sqlite').write_bytes(b'x'*101)
        (self.root/EXTENDED_EVIDENCE_FILES[0]).write_bytes(b'x'*203)
        (self.root/(EXTENDED_EVIDENCE_FILES[0]+'-wal')).write_bytes(b'x'*307)
        extended,error=self.manager._size_and_budget(self.root,'encrypted')
        self.assertEqual(error,'')
        self.assertEqual(extended-base,611)
        legacy,error=self.manager._size_and_budget(self.root,'legacy')
        self.assertEqual(error,'')
        self.assertEqual(legacy-base,101)

    def _cap10(self):
        d = json.loads((self.root / "render_usage.json").read_text())
        d["cap_gb"] = 10
        (self.root / "render_usage.json").write_text(json.dumps(d))

    def test_large_raw_size_uses_compressed_estimate_not_raw(self):
        # 2.8 GB raw (sparse) with 3.5 GB free: raw+reserve (3.55) was refused
        # every night; the compressed estimate (35 %) + reserve fits.
        with open(self.root / EVIDENCE_FILES[0], "r+b") as f:
            f.truncate(2_800_000_000)
        self.meter(6.5); self._cap10()
        raw, error = self.manager._size_and_budget(self.root)
        self.assertEqual(error, "")
        self.assertGreaterEqual(raw, 2_800_000_000)
        # Exact built size is still enforced against the same reserve.
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=2_100_000_000)
        self.assertEqual(error, "render_bandwidth_budget_low")
        self.meter(6.9); self._cap10()
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000)
        self.assertEqual(error, "")
        # 7.22 + 0.45 = 76.7 % of a 10 GB cap: would cross HARD (75 %).
        self.meter(7.22); self._cap10()
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000)
        self.assertEqual(error, "render_bandwidth_budget_low")
        # Early in the month the same backup is admitted.
        self.meter(3.0); self._cap10()
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000)
        self.assertEqual(error, "")

    def test_traffic_override_once_only_lifts_the_75_percent_band(self):
        self.meter(7.22); self._cap10()
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000)
        self.assertEqual(error, "render_bandwidth_budget_low")
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000, allow_hard=True)
        self.assertEqual(error, "")
        # The 10 GB cap and the 750 MB reserve are never overridden.
        self.meter(9.0); self._cap10()
        _, error = self.manager._size_and_budget(self.root, transfer_bytes=450_000_000, allow_hard=True)
        self.assertEqual(error, "render_bandwidth_budget_low")

    def test_metering_stale_or_unverified_fails_closed(self):
        self.meter(2, source="render_api_stale")
        result, code = self.manager.start(self.root)
        self.assertEqual(code, 503)
        self.assertEqual(result["error"], "render_metering_not_verified")

    def test_paper_only(self):
        with patch.dict(os.environ, {"ALPACA_PAPER": "false"}):
            result, code = self.manager.start(self.root)
        self.assertEqual(code, 403)
        self.assertEqual(result["error"], "paper_only_required")

    def test_missing_database_fails_closed(self):
        (self.root / EVIDENCE_FILES[0]).unlink()
        result, code = self.manager.start(self.root)
        self.assertEqual(code, 503)
        self.assertEqual(result["error"], "evidence_database_missing")

    def test_same_ready_backup_reused_without_repeating_large_export(self):
        _, _ = self.manager.start(self.root)
        for _ in range(100):
            if self.manager.status()["phase"] != "building":
                break
            time.sleep(0.02)
        status, code = self.manager.start(self.root)
        self.assertEqual(code, 200)
        self.assertEqual(status["phase"], "ready")
        self.manager._discard()

    def test_http_completed_download_releases_job(self):
        client, handle, data = self.ready_http_download()
        response = client.get("/api/evidence-backup", buffered=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content_length, len(data))
        self.assertEqual(response.headers["X-TradingBot-SHA256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(response.get_data(), data)
        self.assertEqual(self.manager.status()["phase"], "downloading")
        response.close()
        self.assertTrue(handle.closed)
        self.assertEqual(self.manager.status()["phase"], "idle")

    def test_http_aborted_download_releases_job(self):
        client, handle, _data = self.ready_http_download()
        response = client.get("/api/evidence-backup", buffered=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.manager.status()["phase"], "downloading")
        response.close()  # Disconnect before consuming the full response.
        self.assertTrue(handle.closed)
        self.assertEqual(self.manager.status()["phase"], "idle")

    def test_http_head_does_not_consume_archive_or_reserve_bandwidth(self):
        client, handle, _data = self.ready_http_download()
        response = client.head("/api/evidence-backup")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers["Allow"], "GET")
        response.close()
        self.assertEqual(self.manager.status()["phase"], "ready")
        self.assertFalse(handle.closed)
        self.assertEqual(self.manager.sent_reserved_bytes, 0)


if __name__ == "__main__":
    unittest.main()
