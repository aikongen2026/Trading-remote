import time
import unittest
from datetime import datetime, timezone

from watch_kontroll import problems


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class WatchKontrollTest(unittest.TestCase):
    def good(self, now):
        return {'alpaca_ok': True, 'generated_at': iso(now), 'dashboard_avvik': [],
                'drawdown_guard': {'halted': False, 'buys_blocked': False, 'last_check_iso': iso(now - 60)}}

    def test_ok(self):
        now = time.time()
        self.assertEqual(problems(self.good(now), now), [])

    def test_each_problem(self):
        now = time.time()
        d = self.good(now); d['alpaca_ok'] = False
        self.assertTrue(problems(d, now))
        d = self.good(now); d['drawdown_guard']['halted'] = True
        self.assertTrue(any('5 %' in p for p in problems(d, now)))
        d = self.good(now); d['drawdown_guard']['last_check_iso'] = iso(now - 3600)
        self.assertTrue(any('stoppet' in p for p in problems(d, now)))
        d = self.good(now); d['dashboard_avvik'] = ['Handel er PAUSET (paused=true).']
        self.assertIn('Handel er PAUSET (paused=true).', problems(d, now))
        self.assertTrue(problems({}, now))


if __name__ == '__main__':
    unittest.main()
