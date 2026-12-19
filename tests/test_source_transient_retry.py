"""One timeout right after a recent success shows RETRYING, not DEGRADED.

Display only: RETRYING still scores 0 in data confidence, like DEGRADED.
"""
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from intelligence_engine import IntelligenceEngine


class TransientRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch.object(IntelligenceEngine, '_start_news_stream'), \
                patch.object(IntelligenceEngine, '_start_market_streams'):
            self.engine = IntelligenceEngine(Mock(), SimpleNamespace(stock_feed='iex', data_base='https://data.example'),
                                             self.temp.name, ['XOM'], [])
        self.addCleanup(self.engine.close)

    def succeed(self, source, ago_sec=0):
        self.engine._source_success(source, [], 0)
        when = datetime.now(UTC) - timedelta(seconds=ago_sec)
        self.engine.news_source_last_success[source] = when.isoformat()

    def test_first_timeout_after_recent_success_is_retrying(self):
        self.succeed('statcan', ago_sec=600)
        self.assertTrue(self.engine._transient_retry('statcan', requests.ReadTimeout()))

    def test_second_timeout_in_a_row_is_degraded(self):
        self.succeed('statcan', ago_sec=600)
        self.engine._transient_retry('statcan', requests.ReadTimeout())
        self.assertFalse(self.engine._transient_retry('statcan', requests.ReadTimeout()))

    def test_success_resets_the_streak(self):
        self.succeed('statcan', ago_sec=600)
        self.engine._transient_retry('statcan', requests.ReadTimeout())
        self.succeed('statcan', ago_sec=0)
        self.assertTrue(self.engine._transient_retry('statcan', requests.ConnectionError()))

    def test_no_recent_success_or_other_errors_stay_degraded(self):
        self.assertFalse(self.engine._transient_retry('gdelt', requests.ReadTimeout()))
        self.succeed('statcan', ago_sec=2 * 3600)
        self.assertFalse(self.engine._transient_retry('statcan', requests.ReadTimeout()))
        self.succeed('usgs', ago_sec=60)
        self.assertFalse(self.engine._transient_retry('usgs', ValueError('USGS_FEED_UNVERIFIED')))


    def test_dashboard_counts_retrying_as_neutral_not_follow_up(self):
        import shutil
        import subprocess
        from pathlib import Path
        if not shutil.which('node'):
            self.skipTest('Node unavailable')
        script = r"""
const assert=require('node:assert/strict');
const panel=require('./static/world-intelligence.js');
const ii={source_health:{statcan:'RETRYING:ReadTimeout',gdelt:'DEGRADED:ReadTimeout:BACKOFF_30M'},
          source_diagnostics:{statcan:{state:'RETRYING',error:'ReadTimeout'},gdelt:{state:'DEGRADED',error:'ReadTimeout'}}};
const m=panel.model(ii,Date.now());
assert.deepEqual(m.issues.map(s=>s.key),['gdelt']);
assert.equal(m.sources.find(s=>s.key==='statcan').level,'neutral');
"""
        subprocess.run(['node', '-e', script], cwd=Path(__file__).resolve().parents[1],
                       check=True, capture_output=True, text=True)

    def test_dashboard_context_bars_neutral_on_weekend_only(self):
        import shutil
        import subprocess
        from pathlib import Path
        if not shutil.which('node'):
            self.skipTest('Node unavailable')
        script = r"""
const assert=require('node:assert/strict');
const panel=require('./static/world-intelligence.js');
const ii={source_health:{market_context_sip:'DEGRADED:NO_CONTEXT_BARS'},
          source_diagnostics:{market_context_sip:{state:'EMPTY',http_status:200,error:null}}};
const level=t=>panel.model(ii,t).sources[0].level;
assert.equal(level(Date.parse('2026-12-19T07:00:00Z')),'neutral');
assert.equal(level(Date.parse('2026-12-21T15:00:00Z')),'warn');
"""
        subprocess.run(['node', '-e', script], cwd=Path(__file__).resolve().parents[1],
                       check=True, capture_output=True, text=True)


if __name__ == '__main__':
    unittest.main()
