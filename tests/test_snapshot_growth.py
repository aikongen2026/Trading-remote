import unittest
from pathlib import Path

import trading_bot


class SnapshotGrowthTests(unittest.TestCase):
    def test_periodic_snapshots_are_at_most_every_five_minutes(self):
        self.assertEqual(trading_bot.SNAPSHOT_MIN_INTERVAL_SEC, 300)
        self.assertEqual(trading_bot.DEFAULT_CONTROL['decision_log_interval_sec'], 300)
        src = Path(trading_bot.__file__).read_text(encoding='utf-8')
        self.assertIn('decision_log_interval_sec = max(SNAPSHOT_MIN_INTERVAL_SEC,', src)

    def test_trend_owned_rows_are_not_journaled_by_old_engine(self):
        src = Path(trading_bot.__file__).read_text(encoding='utf-8')
        self.assertIn('if _action == "TREND_ENGINE_OWNED":', src)


if __name__ == '__main__':
    unittest.main()
