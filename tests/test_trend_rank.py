import unittest

import trend_rank as tr


def line(n, step, start=100.0):
    return [start + i * step for i in range(n)]


class RankTests(unittest.TestCase):
    def test_strongest_first_not_alphabetical(self):
        closes = {'AAA': line(300, 0.1), 'BBB': line(300, 1.0), 'CCC': line(300, 0.5)}
        self.assertEqual(tr.rank(['AAA', 'BBB', 'CCC'], closes), ['BBB', 'CCC', 'AAA'])

    def test_order_is_independent_of_input_order(self):
        closes = {s: line(300, 0.5) for s in 'XYZ'}
        self.assertEqual(tr.rank(['Z', 'X', 'Y'], closes), ['X', 'Y', 'Z'])

    def test_short_history_goes_last(self):
        closes = {'NEW': line(40, 5.0), 'OLD': line(300, 0.1)}
        self.assertIsNone(tr.score(closes['NEW']))
        self.assertEqual(tr.rank(['NEW', 'OLD'], closes), ['OLD', 'NEW'])

    def test_missing_symbol_and_bad_prices_do_not_crash(self):
        self.assertEqual(tr.rank(['A', 'B'], {'A': [0.0] * 300}), ['A', 'B'])

    def test_crypto_windows(self):
        self.assertIsNotNone(tr.score(line(130, 1.0), tr.CRYPTO_WINDOWS))
        self.assertIsNone(tr.score(line(40, 1.0), tr.CRYPTO_WINDOWS))


if __name__ == '__main__':
    unittest.main()
