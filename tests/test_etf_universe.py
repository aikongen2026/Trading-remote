import unittest

import rejected_tracker
import stock_trend_paper
import trend_shadow


class EtfUniverseTest(unittest.TestCase):
    def test_new_etfs_present_and_lists_agree(self):
        for s in ('EWT', 'EWY', 'QQQ', 'XLK'):
            self.assertIn(s, trend_shadow.ETFS)
        self.assertEqual(trend_shadow.ETFS, stock_trend_paper.ETFS)
        self.assertEqual(trend_shadow.ETFS, rejected_tracker.ETFS)
        self.assertEqual(len(set(trend_shadow.ETFS)), len(trend_shadow.ETFS))

    def test_caps_unchanged(self):
        self.assertEqual(trend_shadow.PAPER_TOTAL, 0.20)
        self.assertEqual(trend_shadow.PAPER_PER_NAME, 0.02)


if __name__ == '__main__':
    unittest.main()
