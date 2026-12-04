import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from memory_maintenance import MemoryMaintenance, scheduled_slot, STATUS_FILE
from memory_runtime import HEAVY_WORK_LOCK, MIB

UTC = timezone.utc


class MaintenanceTests(unittest.TestCase):
    def test_oslo_schedule_winter_summer_and_windows(self):
        for day, hour in ((datetime(2026, 1, 15, tzinfo=UTC), 2),
                          (datetime(2026, 7, 15, tzinfo=UTC), 1)):
            self.assertTrue(scheduled_slot(day.replace(hour=hour)).endswith('T03:00'))
            self.assertTrue(scheduled_slot(day.replace(hour=hour+10)).endswith('T13:00'))
            self.assertIsNone(scheduled_slot(day.replace(hour=hour, minute=30)))
            self.assertIsNone(scheduled_slot(day.replace(hour=hour-1, minute=59)))
        self.assertIsNone(scheduled_slot(datetime(2026, 1, 15, 3)))
        # DST changes occur before the unambiguous local 03:00 slot.
        self.assertTrue(scheduled_slot(datetime(2026, 3, 29, 1, tzinfo=UTC)).endswith('T03:00'))
        self.assertTrue(scheduled_slot(datetime(2026, 10, 25, 2, tzinfo=UTC)).endswith('T03:00'))

    def test_two_attempts_no_duplicate_and_persisted_status(self):
        a = datetime(2026, 1, 15, 2, tzinfo=UTC)
        b = a.replace(hour=12)
        before = {'process_rss_bytes': 150*MIB, 'cgroup_working_set_bytes': 160*MIB}
        after = {'process_rss_bytes': 120*MIB, 'cgroup_working_set_bytes': 130*MIB,
                 'cgroup_working_set_headroom_bytes': 382*MIB}
        with tempfile.TemporaryDirectory() as folder, \
             patch('memory_maintenance.memory_snapshot', side_effect=[before, after, before, after]), \
             patch('memory_maintenance.gc.collect', return_value=5) as gc_call, \
             patch('memory_maintenance.trim_unused_allocator_pages', return_value=True):
            m = MemoryMaintenance(folder)
            first = m.tick(a)
            self.assertEqual(first['state'], 'completed')
            self.assertEqual(first['rss_released_bytes'], 30*MIB)
            self.assertEqual(first['working_set_released_bytes'], 30*MIB)
            self.assertTrue(first['status_persisted'])
            self.assertIsNone(m.tick(a.replace(minute=1)))
            restarted = MemoryMaintenance(folder)
            self.assertIsNone(restarted.tick(a.replace(minute=2)))
            self.assertEqual(restarted.tick(b)['state'], 'completed')
            self.assertEqual(gc_call.call_count, 2)
            gc_call.assert_called_with(0)
            saved = json.loads((Path(folder)/STATUS_FILE).read_text())
            self.assertEqual(saved['slot'], '2026-01-15T13:00')
            self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_busy_defers_without_gc_then_retries_inside_window(self):
        a = datetime(2026, 1, 15, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as folder, \
             patch('memory_maintenance.memory_snapshot', return_value={}), \
             patch('memory_maintenance.gc.collect', return_value=0) as gc_call, \
             patch('memory_maintenance.trim_unused_allocator_pages', return_value=None):
            m = MemoryMaintenance(folder)
            self.assertTrue(HEAVY_WORK_LOCK.acquire(blocking=False))
            try:
                self.assertEqual(m.tick(a)['state'], 'deferred')
                self.assertIsNone(m.tick(a.replace(minute=1)))
                gc_call.assert_not_called()
            finally:
                HEAVY_WORK_LOCK.release()
            result = m.tick(a.replace(minute=2))
            self.assertEqual(result['state'], 'completed')
            self.assertIsNone(result['rss_released_bytes'])
            self.assertEqual(result['headroom_state'], 'unknown')
            self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_error_releases_lock_and_does_not_retry_same_slot(self):
        a = datetime(2026, 1, 15, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as folder, \
             patch('memory_maintenance.memory_snapshot', side_effect=OSError('fixture')):
            m = MemoryMaintenance(folder)
            self.assertEqual(m.tick(a)['state'], 'error')
            self.assertFalse(HEAVY_WORK_LOCK.locked())
            self.assertIsNone(m.tick(a.replace(minute=1)))

    def test_memory_growth_is_reported_not_clamped(self):
        a = datetime(2026, 1, 15, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as folder, \
             patch('memory_maintenance.memory_snapshot', side_effect=[
                 {'process_rss_bytes':100*MIB}, {'process_rss_bytes':105*MIB,
                  'cgroup_working_set_headroom_bytes':32*MIB}]), \
             patch('memory_maintenance.gc.collect', return_value=0), \
             patch('memory_maintenance.trim_unused_allocator_pages', return_value=False):
            r = MemoryMaintenance(folder).tick(a)
            self.assertEqual(r['rss_released_bytes'], -5*MIB)
            self.assertEqual(r['headroom_state'], 'low')

    def test_never_replays_expired_window_and_failed_status_write_is_safe(self):
        a = datetime(2026, 1, 15, 2, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as folder, \
             patch('memory_maintenance.memory_snapshot', return_value={}), \
             patch('memory_maintenance.gc.collect', return_value=0) as gc_call, \
             patch('memory_maintenance.trim_unused_allocator_pages', return_value=None):
            m = MemoryMaintenance(Path(folder)/'missing')
            self.assertIsNone(m.tick(a.replace(minute=30)))
            gc_call.assert_not_called()
            self.assertFalse(m.tick(a.replace(hour=12))['status_persisted'])
            self.assertFalse(HEAVY_WORK_LOCK.locked())


if __name__ == '__main__':
    unittest.main()
