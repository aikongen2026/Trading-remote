import unittest

import crypto_trend_paper as ct
import trend_risk


class CryptoTrendUniverse(unittest.TestCase):
    def test_twelve_unique_usd_pairs(self):
        self.assertEqual(len(ct.SYMBOLS), 12)
        self.assertEqual(len(set(ct.SYMBOLS)), 12)
        for s in ct.SYMBOLS:
            self.assertTrue(s.endswith('/USD'))
        for s in ('LTC/USD', 'BCH/USD', 'DOT/USD', 'UNI/USD', 'AAVE/USD'):
            self.assertIn(s, ct.SYMBOLS)

    def test_risk_limits_unchanged(self):
        lim = trend_risk.LIMITS['crypto']
        self.assertEqual((lim['total'], lim['per_symbol'], lim['kill_loss']), (0.2, 0.07, 0.15))


if __name__ == '__main__':
    unittest.main()
