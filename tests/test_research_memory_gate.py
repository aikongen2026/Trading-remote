"""Optional research must recover from a failed memory probe without work."""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask

from memory_runtime import HEAVY_WORK_LOCK
from research_routes import register_research


class ResearchMemoryGateTests(unittest.TestCase):
    def test_failed_memory_probe_clears_busy_releases_shared_lock_and_allows_retry(self):
        class InlineThread:
            def __init__(self, *, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        self.assertFalse(HEAVY_WORK_LOCK.locked())
        with tempfile.TemporaryDirectory() as state:
            app = Flask(__name__)
            backfill = Mock()
            app.extensions['paper_research_backfill'] = backfill
            register_research(app, state, lambda _path, default: default, lambda: True)
            with patch.dict(os.environ, {'ALPACA_PAPER': 'true'}), \
                 patch('research_routes.threading.Thread', InlineThread), \
                 patch('research_routes.disk_budget', return_value={'telemetry_allowed': True}), \
                 patch('research_routes.realized_review', return_value={}), \
                 patch('research_routes.load_candles') as candles, \
                 patch('research_routes.load_long_history') as history, \
                 patch('research_routes.save_long_history') as save, \
                 patch('research_routes.comparison') as compare, \
                 patch('memory_runtime.export_memory_status', side_effect=OSError('synthetic probe failure')) as guard:
                client = app.test_client()
                # A second immediate request must reach the probe again, not
                # get stuck behind busy, a leaked lock or the 15-minute cooldown.
                for expected_probes in (1, 2):
                    response = client.post('/api/research/run', json={})
                    self.assertEqual(response.status_code, 202)
                    status = client.get('/api/research').get_json()
                    self.assertFalse(status['busy'])
                    self.assertEqual(status['error'], 'MEMORY_STATUS_UNAVAILABLE')
                    self.assertFalse(HEAVY_WORK_LOCK.locked())
                    self.assertEqual(guard.call_count, expected_probes)
                    self.assertEqual(guard.call_args.kwargs, {'reserve_mb': 128})
                for heavy_work in (candles, history, save, compare, backfill):
                    heavy_work.assert_not_called()


if __name__ == '__main__':
    unittest.main()
