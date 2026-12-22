import unittest

import crypto_trend_paper as ct
import trend_risk


class CryptoTrendUniverse(unittest.TestCase):
    def test_fifteen_unique_usd_pairs(self):
        self.assertEqual(len(ct.SYMBOLS), 15)
        self.assertEqual(len(set(ct.SYMBOLS)), 15)
        for s in ct.SYMBOLS:
            self.assertTrue(s.endswith('/USD'))
        for s in ('LTC/USD', 'BCH/USD', 'DOT/USD', 'UNI/USD', 'AAVE/USD', 'SHIB/USD', 'XTZ/USD', 'BAT/USD'):
            self.assertIn(s, ct.SYMBOLS)

    def test_experiment_sleeve_stays_on_liquid_core_but_shares_cap(self):
        import crypto_experiment_paper as ce
        self.assertEqual(len(ce.SYMBOLS), 12)
        for s in ('SHIB/USD', 'XTZ/USD', 'BAT/USD'):
            self.assertNotIn(s, ce.SYMBOLS)

    def test_tiny_price_formats_exactly(self):
        from trading_bot import AlpacaRest
        self.assertEqual(AlpacaRest._order_price_str('SHIB/USD', 0.00000309), '0.00000309')
        self.assertGreater(float(f'{5000 / 0.00000309:.9f}'), 1e9)

    def test_risk_limits_unchanged(self):
        lim = trend_risk.LIMITS['crypto']
        self.assertEqual((lim['total'], lim['per_symbol'], lim['kill_loss']), (0.2, 0.07, 0.15))


if __name__ == '__main__':
    unittest.main()
