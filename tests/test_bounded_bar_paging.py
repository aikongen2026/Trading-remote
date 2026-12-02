"""Historical bar paging keeps its result/requests with bounded retained rows."""
import gc
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from trade_health import canonical_bars
from trading_bot import AlpacaRest


BASE = datetime(2026, 1, 1, tzinfo=UTC)


def bar(minute, revision=0, timestamp=False):
    return {"timestamp" if timestamp else "t": (BASE + timedelta(minutes=minute)).isoformat(),
            "o": 100, "h": 103, "l": 99, "c": 100 + revision, "v": minute + 1}


def baseline(pages, symbols, limit):
    """The prior append-all/final-sort behavior, retained only as a test oracle."""
    wanted = [symbol.upper() for symbol in symbols]
    accumulated = {symbol: [] for symbol in wanted}
    used = 0
    for page in pages[:30]:
        used += 1
        page_bars = page.get("bars") or {}
        if isinstance(page_bars, dict):
            for symbol, rows in page_bars.items():
                key = str(symbol).upper()
                if key in accumulated and isinstance(rows, list):
                    accumulated[key].extend(rows)
        if all(len(accumulated.get(symbol, [])) >= int(limit) for symbol in wanted):
            break
        if not page.get("next_page_token"):
            break
    for symbol in wanted:
        rows = sorted(accumulated[symbol], key=lambda row: str(row.get("t") or row.get("timestamp") or ""))
        accumulated[symbol] = rows[-int(limit):] if limit > 0 and len(rows) > limit else rows
    return accumulated, used


class BoundedBarPagingTests(unittest.TestCase):
    def api(self, request):
        api = AlpacaRest.__new__(AlpacaRest)
        api.cfg = SimpleNamespace(data_base="https://data.alpaca.markets", stock_feed="iex")
        api._req = request
        return api

    def test_same_paging_results_and_canonical_revisions_across_out_of_order_pages(self):
        for crypto in (False, True):
            with self.subTest(crypto=crypto):
                symbols = ["BTC/USD", "ETH/USD"] if crypto else ["AAPL", "MSFT"]
                first, second = symbols
                pages = [
                    {"bars": {first.lower(): [bar(i) for i in (10, 2, 9, 1, 8, 3)], second: [bar(1)]}, "next_page_token": "one"},
                    {"bars": {first: [bar(10, revision=1), bar(4), bar(12), bar(11, timestamp=True)], second: [bar(3), bar(2)]}, "next_page_token": "two"},
                    {"bars": {first: [bar(11, revision=2, timestamp=True), bar(0), bar(12, revision=1)], second: [bar(5), bar(4)]}, "next_page_token": "unused"},
                    {"bars": {first: [bar(99)]}},
                ]
                expected, used = baseline(pages, symbols, 5)
                calls = []
                def request(method, url, *, params):
                    self.assertEqual(method, "GET")
                    calls.append((url, dict(params)))
                    return pages[len(calls) - 1]
                api = self.api(request)
                actual = api.crypto_bars(symbols, "1Min", 5, "start", "end") if crypto else api.bars(symbols, "1Min", 5, "start", "end", "iex")
                self.assertEqual(actual, expected)
                self.assertEqual(len(calls), used)
                self.assertEqual([row[1].get("page_token") for row in calls], [None, "one", "two"])
                for url, params in calls:
                    self.assertTrue(url.endswith("/v1beta3/crypto/us/bars" if crypto else "/v2/stocks/bars"))
                    expected_params = {"symbols": ",".join(symbols), "timeframe": "1Min", "limit": 1000,
                                       "start": "start", "end": "end", "sort": "desc"}
                    if not crypto:
                        expected_params.update(feed="iex", adjustment="raw")
                    self.assertEqual({key: value for key, value in params.items() if key != "page_token"}, expected_params)
                for symbol in symbols:
                    self.assertEqual(canonical_bars(actual[symbol], 5), canonical_bars(expected[symbol], 5))

    def test_many_lazy_pages_release_old_bar_objects_before_next_download(self):
        # Missing/illiquid symbols keep pagination running after the liquid
        # symbol already has enough rows. Count actual live Python row objects,
        # not just a length check against an implementation-specific cache.
        class TrackedBar(dict):
            alive = 0
            peak = 0
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                TrackedBar.alive += 1
                TrackedBar.peak = max(TrackedBar.peak, TrackedBar.alive)
            def __del__(self):
                TrackedBar.alive -= 1
        for crypto in (False, True):
            with self.subTest(crypto=crypto):
                gc.collect()
                self.assertEqual(TrackedBar.alive, 0)
                TrackedBar.peak = 0
                calls, page_size, pages, limit = [], 10000, 12, 160
                primary = "BTC/USD" if crypto else "AAPL"
                symbols = [primary] + [chr(65 + i // 26) + chr(65 + i % 26) + ("/USD" if crypto else "") for i in range(74)]
                def request(method, url, *, params):
                    page = len(calls)
                    calls.append(dict(params))
                    high = pages * page_size - page * page_size
                    rows = [TrackedBar(bar(minute)) for minute in range(high, high - page_size, -1)]
                    return {"bars": {primary: rows}, "next_page_token": str(page + 1) if page + 1 < pages else None}
                api = self.api(request)
                actual = api.crypto_bars(symbols, "1Min", limit, "start", "end") if crypto else api.bars(symbols, "1Min", limit, "start", "end")
                self.assertEqual(len(calls), pages)
                self.assertTrue(all(call["limit"] == page_size for call in calls))
                self.assertEqual(actual[primary], [bar(minute) for minute in range(pages * page_size - limit + 1, pages * page_size + 1)])
                self.assertTrue(all(not rows for symbol, rows in actual.items() if symbol != primary))
                # One response may coexist with the next response while the
                # transport returns. Historical accumulation cannot grow with
                # the number of pages (120,000 synthetic bars in this test).
                self.assertLessEqual(TrackedBar.peak, page_size * 2 + limit * 2)
                self.assertEqual(TrackedBar.alive, limit)
                del actual
                gc.collect()
                self.assertEqual(TrackedBar.alive, 0)

    def test_thirty_page_ceiling_and_legacy_unbounded_single_page_contract(self):
        for crypto in (False, True):
            symbols = ["BTC/USD", "ETH/USD"] if crypto else ["AAPL", "MSFT"]
            for limit in (0, -1, 3):
                with self.subTest(crypto=crypto, limit=limit):
                    pages = [{"bars": {symbols[0]: [bar(i), bar(i + 100)]}, "next_page_token": str(i)} for i in range(40)]
                    expected, used = baseline(pages, symbols, limit)
                    calls = []
                    def request(method, url, *, params):
                        calls.append(params)
                        return pages[len(calls) - 1]
                    api = self.api(request)
                    actual = api.crypto_bars(symbols, "1Min", limit, "start", "end") if crypto else api.bars(symbols, "1Min", limit, "start", "end")
                    self.assertEqual(actual, expected)
                    self.assertEqual(len(calls), used)
                    self.assertEqual(used, 30 if limit > 0 else 1)


if __name__ == "__main__":
    unittest.main()
