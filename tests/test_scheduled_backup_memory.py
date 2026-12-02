import tempfile
import unittest
from unittest.mock import Mock, patch

from google_drive_rclone import GoogleDriveBackup
from memory_runtime import HEAVY_WORK_LOCK
from onedrive_backup import OneDriveBackup
from onedrive_rclone import RcloneBackup
from state_storage import StateBackup


class ScheduledBackupMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def workers(self):
        state = StateBackup(self.tmp.name)
        state.checkpoint = Mock()
        state.local_snapshot = Mock()
        rclone = RcloneBackup(self.tmp.name)
        graph = OneDriveBackup(self.tmp.name)
        google = GoogleDriveBackup(self.tmp.name)
        graph.configured = Mock(return_value=True)
        for worker in (rclone, graph, google):
            worker.connected = Mock(return_value=True)
            worker.backup_once = Mock(return_value=True)
        for worker in (state, rclone, graph, google):
            worker._save_health = Mock()
        return ((state, state.status, 192, state.checkpoint),
                (rclone, rclone.health, 128, rclone.backup_once),
                (graph, graph.health_data, 192, graph.backup_once),
                (google, google.health, 192, google.backup_once))

    def test_contending_optional_job_defers_without_copying_or_memory_probe(self):
        self.assertTrue(HEAVY_WORK_LOCK.acquire(blocking=False))
        try:
            for worker, status, _, copy in self.workers():
                with self.subTest(worker=type(worker).__name__):
                    status['last_error'] = 'previous_failure'
                    with patch('memory_runtime.export_memory_status') as guard:
                        self.assertFalse(worker._scheduled_attempt())
                    guard.assert_not_called()
                    copy.assert_not_called()
                    self.assertEqual(status['deferred_reason'], 'HEAVY_WORK_IN_PROGRESS')
                    self.assertEqual(status['last_error'], 'previous_failure')
        finally:
            HEAVY_WORK_LOCK.release()

    def test_memory_denial_releases_lock_and_preserves_backup_error(self):
        for worker, status, reserve, copy in self.workers():
            with self.subTest(worker=type(worker).__name__):
                with patch('memory_runtime.export_memory_status', return_value={
                    'allowed': False, 'error': 'MEMORY_HEADROOM_LOW'}) as guard:
                    self.assertFalse(worker._scheduled_attempt())
                guard.assert_called_once_with(reserve_mb=reserve)
                copy.assert_not_called()
                self.assertEqual(status['deferred_reason'], 'MEMORY_HEADROOM_LOW')
                self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_admitted_copy_holds_shared_lock_and_releases_on_success(self):
        for worker, status, reserve, copy in self.workers():
            with self.subTest(worker=type(worker).__name__):
                status['deferred_reason'] = 'old'
                copy.side_effect = lambda: self.assertTrue(HEAVY_WORK_LOCK.locked())
                with patch('memory_runtime.export_memory_status', return_value={
                    'allowed': True, 'error': None}) as guard:
                    self.assertTrue(worker._scheduled_attempt())
                guard.assert_called_once_with(reserve_mb=reserve)
                copy.assert_called_once()
                self.assertEqual(status['deferred_reason'], '')
                self.assertFalse(HEAVY_WORK_LOCK.locked())
                if isinstance(worker, StateBackup):
                    worker.local_snapshot.assert_called_once()

    def test_copy_exception_never_leaks_shared_lock(self):
        for worker, _, _, copy in self.workers():
            with self.subTest(worker=type(worker).__name__):
                copy.side_effect = RuntimeError('unexpected failure')
                with patch('memory_runtime.export_memory_status', return_value={'allowed': True}):
                    with self.assertRaises(RuntimeError):
                        worker._scheduled_attempt()
                self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_disconnected_backup_does_not_take_lock_or_attempt_work(self):
        for worker, _, _, copy in self.workers()[1:]:
            with self.subTest(worker=type(worker).__name__):
                worker.connected.return_value = False
                with patch('memory_runtime.export_memory_status') as guard:
                    self.assertFalse(worker._scheduled_attempt())
                copy.assert_not_called()
                guard.assert_not_called()
                self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_rclone_deferral_does_not_consume_retry_interval(self):
        worker = RcloneBackup(self.tmp.name)
        worker.connected = Mock(return_value=True)
        worker._scheduled_attempt = Mock(side_effect=[False, True])
        # Three iterations at the same time: deferred, admitted, then cooldown.
        worker.stop = Mock()
        worker.stop.is_set.side_effect = [False, False, False, True]
        worker.wake = Mock()

        class InlineThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

        with patch('onedrive_rclone.threading.Thread', InlineThread), patch(
                'onedrive_rclone.time.time', return_value=100000):
            worker.start()
        self.assertEqual(worker._scheduled_attempt.call_count, 2)
        self.assertEqual(worker.wake.wait.call_count, 3)


if __name__ == '__main__':
    unittest.main()
