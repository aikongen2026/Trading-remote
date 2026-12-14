"""Bounded, read-only analysis jobs and authenticated HTTP delivery.

No broker, cloud service or real report history is accessed by these tests.
"""
import hashlib
import io
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import analysis_jobs as jobs
import control_server as cs
from trade_export import build_ai_analysis_export_file as real_file_builder


def archive_bytes():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(zipfile.ZipInfo("AI_ANALYSE.json", (2026, 12, 2, 12, 0, 0)), '{"synthetic": true}')
    return output.getvalue()


class LimitedReadFile:
    """A real temporary file that rejects whole-file reads during SHA hashing."""
    def __init__(self, data, fail=False):
        self.file = tempfile.TemporaryFile("w+b")
        self.file.write(data)
        self.file.seek(0)
        self.read_sizes = []
        self.fail = fail

    def read(self, size=-1):
        if not 0 < size <= 256 * 1024:
            raise AssertionError("Unbounded archive read")
        self.read_sizes.append(size)
        if self.fail:
            raise OSError("synthetic read error /private/path")
        return self.file.read(size)

    def __getattr__(self, name):
        return getattr(self.file, name)


class AnalysisJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = jobs.AnalysisJobs()
        self.heavy_lock = threading.Lock()
        self.handles = []
        self.release = threading.Event()
        self.patch(jobs, "HEAVY_WORK_LOCK", self.heavy_lock)
        self.memory = self.patch(jobs, "export_memory_status", Mock(return_value={"allowed": True, "error": None}))
        self.patch(jobs, "memory_snapshot", Mock(return_value={"process_rss_bytes": 40 * 1024**2}))
        self.patch(jobs.shutil, "disk_usage", Mock(return_value=SimpleNamespace(free=512 * 1024**2)))
        self.builder = self.patch("trade_export", "build_ai_analysis_export_file", Mock(side_effect=self.make_file))
        self.addCleanup(self.cleanup_jobs)

    def patch(self, target, name, value):
        p = patch(target + "." + name, value) if isinstance(target, str) else patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)
        return value

    def cleanup_jobs(self):
        self.release.set()
        deadline = time.monotonic() + 3
        while self.heavy_lock.locked() and time.monotonic() < deadline:
            time.sleep(.005)
        self.manager._discard()
        for handle in self.handles:
            handle.close()

    def make_file(self, *args):
        handle = LimitedReadFile(archive_bytes())
        self.handles.append(handle)
        return handle, {"export_schema": "synthetic-test"}

    def terminal(self, manager=None):
        manager = manager or self.manager
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            state = manager.status()
            if state["phase"] != "building" and not self.heavy_lock.locked():
                return state
            time.sleep(.005)
        self.fail("Report worker did not complete")

    def start(self, days=3):
        return self.manager.start(days, Path(self.tmp.name), "test-version")

    def test_ready_file_is_hashed_in_bounded_reads_reused_and_closed(self):
        state, code = self.start()
        self.assertEqual(code, 202)
        ready = self.terminal()
        self.assertEqual(ready["phase"], "ready")
        self.assertEqual(ready["size_bytes"], len(archive_bytes()))
        self.assertEqual(ready["sha256"], hashlib.sha256(archive_bytes()).hexdigest())
        self.assertNotIn("handle", ready)
        self.assertTrue(self.handles[0].read_sizes)
        cached, code = self.start()
        self.assertEqual((code, cached["id"]), (200, state["id"]))
        self.assertEqual(self.builder.call_count, 1)
        job, error = self.manager.begin_download(ready["id"])
        self.assertEqual(error, "")
        self.assertEqual(job["handle"].read(2), b"PK")
        self.assertEqual(self.manager.status()["phase"], "downloading")
        self.assertEqual(self.manager.begin_download(ready["id"]), (None, "report_not_ready"))
        self.manager.finish_download(ready["id"])
        self.assertFalse(self.handles[0].closed)
        self.assertEqual(self.manager.status()["phase"], "ready")
        retry,error=self.manager.begin_download(ready["id"])
        self.assertEqual(error,"")
        self.assertEqual(retry["handle"].read(),archive_bytes())
        self.manager.finish_download(ready["id"])
        self.assertEqual(self.builder.call_count,1)
        self.manager.job["finished"]-=jobs.READY_SECONDS+1
        self.assertEqual(self.manager.status()["phase"],"idle")
        self.assertTrue(self.handles[0].closed)

    def test_duplicate_click_and_concurrent_job_do_not_duplicate_build(self):
        entered = threading.Event()

        def blocking_builder(*args):
            entered.set()
            self.release.wait(3)
            return self.make_file(*args)

        self.builder.side_effect = blocking_builder
        first, code = self.start(3)
        self.assertEqual(code, 202)
        self.assertTrue(entered.wait(1))
        duplicate, duplicate_code = self.start(3)
        self.assertEqual((duplicate_code, duplicate["id"]), (202, first["id"]))
        denied, denied_code = self.start(7)
        self.assertEqual((denied_code, denied["error"]), (429, "another_report_in_progress"))
        other, other_code = jobs.AnalysisJobs().start(3, self.tmp.name, "test-version")
        self.assertEqual((other_code, other["error"]), (429, "heavy_work_in_progress"))
        self.assertEqual(self.builder.call_count, 1)
        self.release.set()
        self.assertEqual(self.terminal()["phase"], "ready")

    def test_memory_or_disk_denial_happens_before_worker_and_releases_lock(self):
        self.memory.return_value = {"allowed": False, "error": "MEMORY_HEADROOM_LOW"}
        result, code = self.start()
        self.assertEqual((code, result["error"]), (503, "MEMORY_HEADROOM_LOW"))
        self.builder.assert_not_called()
        self.assertFalse(self.heavy_lock.locked())
        self.assertEqual(self.manager.status()["phase"], "idle")
        self.memory.return_value = {"allowed": True, "error": None}
        with patch.object(jobs.shutil, "disk_usage", return_value=SimpleNamespace(free=127 * 1024**2)):
            result, code = self.start()
        self.assertEqual((code, result["error"]), (503, "report_temporary_space_low"))
        self.builder.assert_not_called()
        self.assertFalse(self.heavy_lock.locked())

    def test_unexpected_memory_diagnostic_failure_cannot_leak_global_work_lock(self):
        self.memory.side_effect = OSError("synthetic diagnostics failure")
        try:
            self.start()
        except OSError:
            pass  # Raising or an explicit blocked response is acceptable here.
        self.assertFalse(self.heavy_lock.locked(), "Optional report failure deadlocks every heavy job")
        self.builder.assert_not_called()

    def test_build_and_hash_failures_never_publish_partial_success_or_private_error(self):
        self.builder.side_effect = RuntimeError("private token must not reach API")
        self.start()
        state = self.terminal()
        self.assertEqual(state["phase"], "error")
        self.assertEqual(state["error"], "report_build_failed")
        self.assertNotIn("private", str(state))
        self.assertIsNone(state["size_bytes"])
        self.assertEqual(self.manager.begin_download(state["id"]), (None, "report_not_ready"))
        handle = LimitedReadFile(archive_bytes(), fail=True)
        self.handles.append(handle)
        self.builder.side_effect = None
        self.builder.return_value = handle, {"export_schema": "synthetic"}
        self.start()
        state = self.terminal()
        self.assertEqual(state["phase"], "error")
        self.assertTrue(handle.closed)
        self.assertFalse(self.heavy_lock.locked())

    def test_oversized_row_surfaces_specific_code_and_closes_partial_archive(self):
        handle = tempfile.TemporaryFile('w+b')
        self.handles.append(handle)

        def oversized_report(*args, output, **kwargs):
            output.write(b'PK partial archive must never be downloaded')
            raise RuntimeError('REPORT_ROW_TOO_LARGE: report was not truncated')

        self.builder.side_effect = real_file_builder
        with patch('trade_export.tempfile.TemporaryFile', return_value=handle), \
             patch('trade_export.build_ai_analysis_export', side_effect=oversized_report):
            self.start()
            state = self.terminal()
        self.assertEqual(state['phase'], 'error')
        self.assertEqual(state['error'], 'REPORT_ROW_TOO_LARGE')
        self.assertIsNone(state['size_bytes'])
        self.assertIsNone(state['sha256'])
        self.assertTrue(handle.closed)
        self.assertEqual(self.manager.begin_download(state['id']), (None, 'report_not_ready'))
        self.assertFalse(self.heavy_lock.locked())

    def test_expiry_cleans_ready_report_but_does_not_interrupt_download(self):
        self.start()
        ready = self.terminal()
        self.manager.job["finished"] -= jobs.READY_SECONDS + 1
        self.assertEqual(self.manager.status(ready["id"])["phase"], "expired")
        self.assertTrue(self.handles[0].closed)
        self.start()
        ready = self.terminal()
        self.manager.begin_download(ready["id"])
        self.manager.job["finished"] -= jobs.READY_SECONDS + 1
        self.assertEqual(self.manager.status(ready["id"])["phase"], "downloading")
        self.assertFalse(self.handles[-1].closed)

    def test_running_builder_exposes_stage_and_processed_rows(self):
        entered=threading.Event()
        def builder(*args):
            from report_streaming import ReportStore
            with ReportStore() as store:
                store.stage('DECISION_JOURNAL')
                store.add('fixture',[{'id':i} for i in range(3)])
                store.check_resources()
                entered.set()
                self.release.wait(2)
            return self.make_file(*args)
        self.builder.side_effect=builder
        self.start(7)
        self.assertTrue(entered.wait(1),'Report did not expose stage')
        status=self.manager.status()
        self.assertEqual(status.get('stage'),'DECISION_JOURNAL')
        self.assertEqual(status.get('rows_processed'),3)
        self.release.set()
        self.assertEqual(self.terminal()['phase'],'ready')

    def test_elapsed_time_is_server_authoritative_after_browser_reload(self):
        entered = threading.Event()
        def blocking_builder(*args):
            entered.set()
            self.release.wait(3)
            return self.make_file(*args)
        self.builder.side_effect = blocking_builder
        state, code = self.start()
        self.assertEqual(code, 202)
        self.assertTrue(entered.wait(1))
        with self.manager.lock:
            # The browser reloads long after the job started.
            self.manager.job["started_monotonic"] = time.monotonic() - 125
        status = self.manager.status(state["id"])
        self.assertGreaterEqual(status.get("elapsed_seconds", -1), 125)
        self.assertLess(status["elapsed_seconds"], 130)
        self.release.set()
        self.assertEqual(self.terminal()["phase"], "ready")

    def test_deadline_fails_closed_and_releases_lock_only_after_worker_unwinds(self):
        from report_streaming import ReportStore
        def overdue_builder(*args):
            with ReportStore() as store:
                store.stage("DECISION_JOURNAL")
                self.fail("Overdue report continued after its checkpoint")
        self.builder.side_effect = overdue_builder
        # Zero budget forces the first real report-stage checkpoint to expire.
        with patch.object(jobs, "MAX_BUILD_SECONDS", 0, create=True):
            self.start()
            status = self.terminal()
        self.assertEqual(status["phase"], "error")
        self.assertEqual(status["error"], "REPORT_BUILD_TIMEOUT")
        self.assertIsNone(status["size_bytes"])
        self.assertFalse(self.heavy_lock.locked())
        self.assertEqual(self.manager.begin_download(status["id"]), (None, "report_not_ready"))

    def test_period_budget_is_bounded_and_short_report_limit_is_unchanged(self):
        self.assertEqual(jobs.report_build_budget(1), 780)
        self.assertEqual(jobs.report_build_budget(7), 780)
        self.assertEqual(jobs.report_build_budget(14), 1095)
        self.assertEqual(jobs.report_build_budget(30), 1800)
        for days in (0, 31, True, "30"):
            with self.assertRaises(ValueError):
                jobs.report_build_budget(days)

    def test_long_report_exposes_and_uses_its_selected_budget(self):
        entered = threading.Event()
        observed = []
        def builder(*args):
            from report_streaming import _DEADLINE
            observed.append(_DEADLINE.get() - time.monotonic())
            entered.set()
            self.release.wait(2)
            return self.make_file(*args)
        self.builder.side_effect = builder
        state, code = self.start(30)
        self.assertEqual(code, 202)
        self.assertTrue(entered.wait(1))
        current = self.manager.status(state["id"])
        self.assertEqual(current["build_budget_seconds"], 1800)
        self.assertGreater(observed[0], 1795)
        self.assertLessEqual(observed[0], 1800)
        self.release.set()
        self.assertEqual(self.terminal()["phase"], "ready")

    def test_invalid_days_never_allocate_or_start(self):
        for value in (True, False, "3", None, 0, 31, -5, 3.0, [], {}):
            result, code = self.start(value)
            self.assertEqual((code, result["error"]), (400, "days_must_be_1_to_30"))
        self.builder.assert_not_called()
        self.memory.assert_not_called()


class AnalysisHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager = jobs.AnalysisJobs()
        self.addCleanup(self.manager._discard)
        for module, name, value in (
            (jobs, "ANALYSIS_JOBS", self.manager),
            (cs, "AUTH_REQUIRED", False), (cs, "PUBLIC_MODE", False),
            (cs, "STATE_DIR", Path(self.tmp.name)),
            (cs, "_EXPORT_LOCK", threading.Lock()),
            (cs, "export_memory_status", Mock(return_value={"allowed": True, "error": None})),
        ):
            p = patch.object(module, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.client = cs.app.test_client()
        self.addCleanup(cs.app.extensions.pop, "report_storage_status", None)

    def ready(self):
        data = archive_bytes()
        handle = tempfile.TemporaryFile("w+b")
        handle.write(data)
        handle.seek(0)
        self.manager.job = {"id": "test-download-id", "days": 3, "phase": "ready",
            "started_utc": "2026-12-02T12:00:00Z", "filename": "synthetic-report.zip",
            "handle": handle, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "schema": "synthetic-test", "finished": time.monotonic(), "error": ""}
        return handle, data

    def test_analysis_endpoints_and_legacy_download_require_authentication(self):
        with patch.object(cs, "AUTH_REQUIRED", True), patch.object(self.manager, "start") as start:
            for method, url in (("post", "/api/analysis/start"), ("get", "/api/analysis/status"),
                                ("get", "/api/export?job=test-download-id"), ("get", "/api/export?days=3"),
                                ("get", "/api/report-storage")):
                response = getattr(self.client, method)(url, json={"days": 3})
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.get_json()["error"], "login_required")
            start.assert_not_called()

    def test_start_rejects_cross_origin_invalid_json_and_invalid_days(self):
        self.assertEqual(self.client.post("/api/analysis/start", json={"days": 3},
                         headers={"Origin": "https://elsewhere.example"}).status_code, 403)
        for data in ([], "text", None):
            self.assertEqual(self.client.post("/api/analysis/start", json=data).status_code, 400)
        for days in (True, "3", 0, 31, 1.5):
            self.assertEqual(self.client.post("/api/analysis/start", json={"days": days}).status_code, 400)
        self.assertEqual(self.manager.status()["phase"], "idle")

    def test_poll_and_storage_status_are_small_truthful_and_not_cached(self):
        handle, _ = self.ready()
        response = self.client.get("/api/analysis/status?job=test-download-id")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("handle", response.get_json())
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertFalse(handle.closed)
        response = self.client.get("/api/analysis/status?job=other-id")
        self.assertEqual(response.get_json()["phase"], "expired")
        cs.app.extensions["report_storage_status"] = lambda: {"connected": True, "destination": "synthetic"}
        response = self.client.get("/api/report-storage")
        data = response.get_json()
        self.assertTrue(data["connected"])
        self.assertFalse(data["reports_uploaded_by_server"])
        self.assertEqual(data["reports_destination"], "selected_browser_folder_or_download")
        self.assertIn("synkronisering kan ikke bekreftes", data["note"])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_download_has_verified_length_digest_and_closes_job_on_response_close(self):
        handle, expected = self.ready()
        response = self.client.get("/api/export?job=test-download-id", buffered=False)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content_type, "application/zip")
        self.assertEqual(response.content_length, len(expected))
        self.assertEqual(response.headers["X-TradingBot-SHA256"], hashlib.sha256(expected).hexdigest())
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(b"".join(response.response), expected)
        response.close()
        self.assertFalse(handle.closed)
        self.assertEqual(self.manager.status()["phase"], "ready")
        retry=self.client.get("/api/export?job=test-download-id",buffered=False)
        self.assertEqual(b"".join(retry.response),expected)
        retry.close()
        self.manager.job["finished"]-=jobs.READY_SECONDS+1
        self.assertEqual(self.client.get("/api/export?job=test-download-id").status_code,409)
        self.assertTrue(handle.closed)

    def test_aborted_download_retains_bounded_ready_file_for_retry(self):
        handle, expected = self.ready()
        response = self.client.get("/api/export?job=test-download-id", buffered=False)
        response.close()
        self.assertFalse(handle.closed)
        self.assertEqual(self.manager.status()["phase"], "ready")
        retry=self.client.get("/api/export?job=test-download-id",buffered=False)
        self.assertEqual(b"".join(retry.response),expected)
        retry.close()

    def test_head_request_cannot_consume_a_ready_report(self):
        handle, _ = self.ready()
        response = self.client.head("/api/export?job=test-download-id")
        response.close()
        self.assertIn(response.status_code, (200, 204, 405))
        self.assertEqual(self.manager.status()["phase"], "ready")
        self.assertFalse(handle.closed)

    def test_send_file_failure_does_not_leave_stuck_download(self):
        handle, _ = self.ready()
        with patch.object(cs, "send_file", side_effect=OSError("synthetic send failure")):
            response = self.client.get("/api/export?job=test-download-id")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.get_json()["error"], "report_download_failed")
        self.assertFalse(handle.closed)
        self.assertEqual(self.manager.status()["phase"], "ready")

    def test_legacy_download_remains_compatible_and_memory_guarded(self):
        handle = tempfile.TemporaryFile("w+b")
        self.addCleanup(handle.close)
        expected = archive_bytes()
        handle.write(expected)
        handle.seek(0)
        with patch("trade_export.build_ai_analysis_export_file", return_value=(handle, {"export_schema": "synthetic"})) as builder:
            response = self.client.get("/api/export?days=3", buffered=False)
            self.assertEqual(response.status_code, 200)
            builder.assert_called_once_with(3, Path(self.tmp.name), cs.BOT_VERSION)
            self.assertEqual(b"".join(response.response), expected)
            response.close()
        self.assertTrue(handle.closed)
        with patch.object(cs, "export_memory_status", return_value={"allowed": False, "error": "MEMORY_HEADROOM_LOW"}), patch("trade_export.build_ai_analysis_export_file") as builder:
            response = self.client.get("/api/export?days=3")
            self.assertEqual(response.status_code, 503)
            builder.assert_not_called()
            self.assertFalse(cs._EXPORT_LOCK.locked())


if __name__ == "__main__":
    unittest.main()
