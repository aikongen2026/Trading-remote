"""Bounded discovery with actual SQLite, streamed JSON and synthetic IEX data."""
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import market_discovery as discovery

NOW = datetime(2026, 12, 2, 18, 30, tzinfo=UTC).timestamp()


def symbol(index):
    return "Z" + "".join(chr(65 + index // (26 ** power) % 26) for power in (3, 2, 1, 0))


def asset(name):
    return {"symbol": name, "name": name + " Corporation", "class": "us_equity", "exchange": "NASDAQ",
            "status": "active", "tradable": True, "attributes": []}


def snapshot(now=NOW, price=100, *, quote_age=0, spread=.02, volume=100000):
    return {"latestQuote": {"bp": price - spread / 2, "ap": price + spread / 2, "t": discovery.iso(now - quote_age)},
            "latestTrade": {"p": price, "t": discovery.iso(now)},
            "dailyBar": {"t": discovery.iso(now - 3600), "v": volume, "vw": price, "c": price},
            "prevDailyBar": {"t": discovery.iso(now - 86400), "c": price / 1.02}}


class StreamResponse:
    def __init__(self, rows=(), *, raw=None, status=200, headers=None):
        self.raw = io.BytesIO(raw if raw is not None else json.dumps(list(rows)).encode())
        self.status_code = status
        self.headers = headers or {}
        self.closed = False

    def json(self):
        raise AssertionError("The unpaginated catalog must never be materialized as a JSON list")

    def close(self):
        self.closed = True


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = NOW
        self.clock = patch.object(discovery.time, "time", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.status = {"paper": True, "last_update": discovery.iso(NOW), "stock_session": "REGULAR"}
        self.used = 0
        self.disk = {"remaining_mb": 30.2}
        self.memory = {"allowed": True}
        self.enabled = True
        self.core = ["AAPL", "SPY"]
        self.api = SimpleNamespace(cfg=SimpleNamespace(paper=True, trading_base="https://paper-api.alpaca.markets"),
                                   s=SimpleNamespace(get=Mock(return_value=StreamResponse([asset("AAPL"), asset("KO")]))))
        self.api._req = Mock(side_effect=lambda method, url, **kwargs: {
            name: snapshot(self.now) for name in kwargs["params"]["symbols"].split(",")})
        self.factory = Mock(return_value=self.api)
        self.reserve = Mock(return_value=True)
        self.service = discovery.MarketDiscovery(
            self.root, self.factory, budget_provider=lambda: {"calls_last_60s": self.used, "soft_limit_per_min": 175},
            budget_reserver=self.reserve, status_provider=lambda: self.status,
            core_symbols_provider=lambda: self.core, enabled_provider=lambda: self.enabled,
            memory_provider=lambda: self.memory, disk_provider=lambda: self.disk)

    def advance(self, seconds):
        self.now += seconds
        self.status["last_update"] = discovery.iso(self.now)

    def seed(self, symbols):
        names = list(symbols)
        for offset in range(0, len(names), 100):
            self.service._catalog_batch([("fixture", name, name + " Corporation", "NASDAQ") for name in names[offset:offset + 100]])
        with closing(self.service._db(True)) as db, db:
            self.service._set_meta(db, "generation", "fixture")
            self.service._set_meta(db, "catalog_at", self.now)
            self.service._set_meta(db, "catalog_qualified", len(names))

    def count(self, table):
        with closing(self.service._db()) as db:
            return db.execute("SELECT count(*) FROM " + table).fetchone()[0]

    def test_streamed_paper_assets_use_one_atomic_request_and_stagger_snapshot_fetch(self):
        self.assertTrue(self.service.tick())
        self.assertEqual(self.service.status()["catalog_count"], 2)
        self.reserve.assert_called_once_with(discovery.ASSETS_URL, reserve=20)
        kwargs = self.api.s.get.call_args.kwargs
        self.assertTrue(kwargs["stream"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(self.api._chart_budget_reserve, 20)
        self.api._req.assert_not_called()
        self.advance(29)
        self.assertFalse(self.service.tick())
        self.advance(1)
        self.assertTrue(self.service.tick())
        self.api._req.assert_called_once()
        self.assertEqual(self.api._req.call_args.kwargs["params"]["feed"], "iex")
        self.assertEqual(self.service.status()["scanned_24h"], 2)
        self.assertEqual(self.service.selected_symbols(), ["KO"])

    def test_fail_closed_admission_never_uses_network_or_relabels_live_account(self):
        cases = [("used", 155, "api_budget"), ("disk", {"remaining_mb": 23.9}, "storage_capacity"),
                 ("memory", {"allowed": False}, "memory_pressure"), ("enabled", False, "disabled")]
        for field, value, error in cases:
            original = getattr(self, field)
            setattr(self, field, value)
            self.service._next_request = 0
            self.assertFalse(self.service.tick())
            self.assertEqual(self.service.status()["last_error"], error)
            setattr(self, field, original)
        self.status["paper"] = False
        self.service._next_request = 0
        self.assertFalse(self.service.tick())
        self.status["paper"] = True
        self.status["last_update"] = discovery.iso(NOW - 181)
        self.service._next_request = 0
        self.assertFalse(self.service.tick())
        self.assertEqual(self.service.status()["last_error"], "engine_status_stale")
        self.factory.assert_not_called()

    def test_assets_still_load_when_market_closed_but_snapshots_wait(self):
        self.status["stock_session"] = "CLOSED"
        self.assertTrue(self.service.tick())
        self.advance(30)
        self.assertTrue(self.service.tick())
        self.assertEqual(self.service.status()["state"], "MARKET_CLOSED")
        self.assertEqual(self.service.status()["catalog_count"], 2)
        self.api._req.assert_not_called()

    def test_existing_render_egress_policy_blocks_optional_network_work(self):
        self.status["render_usage"] = {"policy": "HARD"}
        self.assertFalse(self.service.tick())
        self.assertEqual(self.service.status()["last_error"], "render_resource_budget")
        self.status["render_usage"] = {"policy": "NORMAL"}
        (self.root / "render_usage.json").write_text(json.dumps({"policy": "OVER"}))
        self.service._next_request = 0
        self.assertFalse(self.service.tick())
        self.factory.assert_not_called()

    def test_catalog_failures_preserve_complete_previous_generation(self):
        self.seed(["KO"])
        raw = json.dumps([asset(symbol(index)) for index in range(101)]).encode()[:-1] + b',{"broken":'
        response = StreamResponse(raw=raw)
        self.api.s.get.return_value = response
        with self.assertRaises(Exception):
            self.service.refresh_catalog(self.now + 1)
        self.assertEqual(self.service.query()["total"], 1)
        self.assertEqual(self.service.query()["rows"][0]["symbol"], "KO")
        self.assertEqual(self.count("assets"), 1)
        self.assertTrue(response.closed)

    def test_cleanup_failure_after_activation_never_deletes_new_active_catalog(self):
        self.seed(["KO"])
        self.api.s.get.return_value = StreamResponse([asset("MSFT")])
        prune = self.service._prune_generations
        calls = []
        def fail_after_activation(keep):
            calls.append(keep)
            if len(calls) == 2:
                raise sqlite3.OperationalError("synthetic cleanup failure")
            prune(keep)
        with patch.object(self.service, "_prune_generations", side_effect=fail_after_activation):
            with self.assertRaises(sqlite3.OperationalError):
                self.service.refresh_catalog(self.now + 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.service.query()["rows"][0]["symbol"], "MSFT")

    def test_storage_symbol_cap_is_disclosed_after_complete_stream(self):
        self.api.s.get.return_value = StreamResponse([asset(symbol(index)) for index in range(5)])
        with patch.object(discovery, "MAX_ASSETS", 2):
            self.assertEqual(self.service.refresh_catalog(self.now), 2)
        summary = self.service.status()
        self.assertEqual(summary["catalog_count"], 2)
        self.assertEqual(summary["catalog_qualified"], 5)
        self.assertTrue(summary["catalog_truncated"])

    def test_asset_filter_uses_provider_flags_and_no_invented_etf_or_sector(self):
        good = asset("MSFT")
        self.assertIsNotNone(discovery.asset_record(good))
        self.assertIsNotNone(discovery.asset_record({**good, "name": "Synthetic ETF"}))
        for change in ({"tradable": False}, {"status": "inactive"}, {"exchange": "OTC"}, {"class": "crypto"},
                       {"attributes": ["ipo"]}, {"attributes": ["ptp_no_exception"]}, {"name": "Synthetic Warrants"},
                       {"name": "Synthetic Preferred Stock"}, {"symbol": "../../private"}):
            self.assertIsNone(discovery.asset_record({**good, **change}))

    def test_json_reader_enforces_decoded_size_and_time_limits(self):
        with self.assertRaises(discovery.DiscoveryDeferred):
            discovery.LimitedReader(io.BytesIO(b"123456"), maximum=5).read()
        reader = discovery.LimitedReader(io.BytesIO(b"[]"))
        reader.deadline = -1
        with self.assertRaises(discovery.DiscoveryDeferred):
            reader.read()

    def test_database_cap_applies_to_every_writer_and_only_own_files_exist(self):
        for _ in range(3):
            with closing(self.service._db(True)) as db:
                self.assertEqual(db.execute("PRAGMA max_page_count").fetchone()[0], 1536)
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(db.execute("PRAGMA mmap_size").fetchone()[0], 0)
        self.assertLess(self.service._files_bytes(), discovery.DB_SOFT_BYTES)
        self.assertEqual({path.name for path in self.root.iterdir()}, {"market_discovery.sqlite"})

    def test_snapshot_validation_uses_real_time_and_iex_volume_basis(self):
        valid = discovery.snapshot_record("MSFT", snapshot(), NOW)
        self.assertEqual(valid[3], 100)
        self.assertEqual(valid[4], "IEX_QUOTE_MID")
        self.assertAlmostEqual(valid[5], 2)
        self.assertEqual(valid[7], 10000000)
        self.assertEqual(valid[10], 1)
        for data in (snapshot(quote_age=61), snapshot(spread=5), snapshot(price=2), snapshot(volume=10),
                     {**snapshot(), "prevDailyBar": {}}, {**snapshot(), "dailyBar": {}},
                     {**snapshot(), "latestQuote": {"bp": "nan", "ap": 101, "t": discovery.iso(NOW)}}):
            self.assertEqual(discovery.snapshot_record("MSFT", data, NOW)[10], 0)
        huge = snapshot(price=1e308, volume=1e308)
        self.assertIsNone(discovery.snapshot_record("MSFT", huge, NOW)[7])

    def test_invalid_quote_does_not_make_old_trade_or_future_price_look_fresh(self):
        raw = snapshot()
        raw["latestQuote"].update(bp=102, ap=101)
        raw["latestTrade"] = {"p": 80, "t": discovery.iso(NOW - 86400)}
        record = discovery.snapshot_record("MSFT", raw, NOW)
        self.assertIsNone(record[3])
        self.assertEqual(record[4], "IEX_QUOTE_UNAVAILABLE")
        future = discovery.snapshot_record("MSFT", snapshot(NOW + 60), NOW)
        self.assertIsNone(future[2])
        self.assertIsNone(future[3])
        self.assertFalse(future[10])

    def test_network_latency_does_not_reject_valid_new_quote_or_accept_old_quote(self):
        self.seed(["KO", "MSFT"])
        def fetch(*args, **kwargs):
            self.advance(20)
            return {"KO": snapshot(self.now), "MSFT": snapshot(NOW, quote_age=50)}
        self.api._req.side_effect = fetch
        self.service.scan(NOW)
        rows = {row["symbol"]: row for row in self.service.query()["rows"]}
        self.assertTrue(rows["KO"]["eligible"])
        self.assertFalse(rows["MSFT"]["eligible"])
        self.assertEqual(rows["KO"]["observed_at"], discovery.iso(NOW + 20))

    def test_batches_are_bounded_cursor_rotates_and_roster_introduction_is_stable(self):
        self.seed(["AAPL", "SPY"] + [symbol(index) for index in range(220)])
        self.assertTrue(self.service.tick())
        first = self.service.selected_symbols()
        self.assertEqual(len(first), 5)
        self.assertNotIn("AAPL", first)
        self.assertNotIn("SPY", first)
        self.advance(30)
        self.assertTrue(self.service.tick())
        self.assertEqual(self.service.selected_symbols(), first)
        second_batch = self.api._req.call_args.kwargs["params"]["symbols"].split(",")
        self.assertLessEqual(len(second_batch), 100)
        self.assertTrue(set(first).issubset(second_batch))
        self.assertGreater(self.service.status()["scanned_24h"], 100)
        self.advance(900)
        self.assertTrue(self.service.tick())
        next_roster = self.service.selected_symbols()
        self.assertLessEqual(len(set(next_roster) - set(first)), 5)
        self.assertEqual(len(next_roster), 10)
        self.assertTrue(set(first).issubset(next_roster))

    def test_full_roster_rotates_five_fresh_names_without_new_requests(self):
        names = [symbol(index) for index in range(96)]
        self.seed(names)
        self.service.scan(self.now)
        previous = self.service.selected_symbols()
        self.assertEqual(len(previous), 5)
        for index in range(5):
            self.advance(900)
            self.service.scan(self.now)
            current = self.service.selected_symbols()
            self.assertLessEqual(len(set(current) - set(previous)), discovery.MAX_NEW_SELECTED)
            self.assertLessEqual(len(current), discovery.MAX_SELECTED)
            if index == 3:
                self.assertEqual(len(current), discovery.MAX_SELECTED)
            previous = current
        # After filling all slots, keep a stable core but force new variety.
        self.assertEqual(len(previous), discovery.MAX_SELECTED)
        self.assertEqual(len(set(previous)), discovery.MAX_SELECTED)
        self.assertEqual(self.service.status()["last_new_candidates"], discovery.MAX_NEW_SELECTED)
        self.assertEqual(self.service.status()["last_retained_candidates"], 20)
        self.assertEqual(self.service.status()["candidate_rotation"],
                         "quality_upward_pullback_liquidity_spread_broad")
        self.assertEqual(self.api._req.call_count, 6)

    def test_diverse_lanes_include_pullback_research_without_entry_permission(self):
        names = [symbol(index) for index in range(80)]
        self.seed(names)
        def diversified(*args, **kwargs):
            result = {}
            for index, name in enumerate(kwargs["params"]["symbols"].split(",")):
                value = snapshot(self.now, price=100, volume=30000 + 1000 * index)
                if index % 4 == 0:
                    value["prevDailyBar"]["c"] = 104
                elif index % 4 == 1:
                    value["prevDailyBar"]["c"] = 97
                result[name] = value
            return result
        self.api._req.side_effect = diversified
        self.service.scan(self.now)
        current = self.service.selected_symbols()
        self.assertEqual(len(current), 5)
        self.assertTrue(any(names.index(name) % 4 == 0 for name in current))
        self.assertIn("pullback", self.service.status()["last_candidate_lanes"])
        self.assertEqual(self.status["paper"], True)
        # No entry/order operation is reachable from discovery.
        self.assertEqual(self.api._req.call_count, 1)

    def test_selected_symbols_expire_or_disable_but_proven_caller_pins_are_retained(self):
        self.seed([symbol(index) for index in range(10)])
        self.service.scan(NOW)
        selected = self.service.selected_symbols()
        self.assertEqual(len(selected), 5)
        self.advance(3601)
        self.assertEqual(self.service.selected_symbols(), [])
        self.assertEqual(self.service.status()["selected_count"], 0)
        self.assertEqual(self.service.status()["roster_count"], 5)
        self.assertFalse(any(row["candidate"] for row in self.service.query()["rows"]))
        self.assertEqual(self.service.selected_symbols(pinned_symbols=[selected[0]]), [selected[0]])
        self.enabled = False
        self.assertEqual(self.service.selected_symbols(pinned_symbols=[selected[0]], excluded_symbols=[selected[0]]), [])

    def test_shadow_measures_only_source_timestamp_within_window_and_marks_misses(self):
        self.seed(["KO"])
        with closing(self.service._db(True)) as db, db:
            db.execute("INSERT INTO pending(symbol,opened_at,price,horizon,due_at) VALUES('KO',?,?,900,?)", (NOW - 900, 100, NOW))
            db.execute("INSERT INTO pending(symbol,opened_at,price,horizon,due_at) VALUES('KO',?,?,3600,?)", (NOW - 4000, 100, NOW - 400))
            self.service._process_shadow(db, [discovery.snapshot_record("KO", snapshot(NOW, price=102), NOW)], NOW)
        summary = self.service.status()["shadow"]
        self.assertEqual(summary["measured_15m"], 1)
        self.assertAlmostEqual(summary["mean_return_15m_pct"], 2)
        self.assertEqual(summary["measured_60m"], 0)
        self.assertEqual(summary["missed"], 1)
        self.assertEqual(summary["basis"], "observed_iex_midpoint_gross_return")

    def test_old_shadow_aggregates_preserved_outside_reporting_window(self):
        self.seed(["KO"])
        with closing(self.service._db(True)) as db,db:
            db.execute("INSERT INTO shadow VALUES('2000-01-01',900,5,0,10,0,5)")
            self.service._process_shadow(db,[],NOW)
            self.assertEqual(db.execute("SELECT measured FROM shadow WHERE day='2000-01-01'").fetchone()[0],5)
        self.assertEqual(self.service.status()["shadow"]["measured_15m"],0)

    def test_shadow_pending_is_bounded_and_never_treats_old_or_future_quote_as_outcome(self):
        self.seed(["KO"])
        with closing(self.service._db(True)) as db, db:
            for index in range(discovery.MAX_PENDING):
                db.execute("INSERT INTO pending(symbol,opened_at,price,horizon,due_at) VALUES(?,?,?,900,?)", (symbol(index), NOW, 100, NOW + 900))
            self.service._process_shadow(db, [discovery.snapshot_record("KO", snapshot(), NOW)], NOW)
        self.assertEqual(self.count("pending"), discovery.MAX_PENDING)
        self.assertEqual(self.count("shadow"), 0)

    def test_query_filters_pagination_unknown_values_and_no_network_side_effects(self):
        self.seed(["KO", "MSFT", "TSLA"])
        self.api._req.side_effect = None
        self.api._req.return_value = {"KO": snapshot(price=20), "MSFT": snapshot(price=100)}
        self.service.scan(NOW)
        calls = self.api._req.call_count
        filtered = self.service.query({"min_price": "50", "max_spread_bps": "10", "sort": "price", "order": "asc"})
        self.assertEqual([row["symbol"] for row in filtered["rows"]], ["MSFT"])
        whole = self.service.query({"limit": "2", "sort": "symbol", "order": "asc"})
        self.assertEqual(whole["total"], 3)
        self.assertTrue(whole["has_more"])
        last = self.service.query({"limit": "2", "offset": "2", "sort": "symbol", "order": "asc"})
        self.assertEqual(last["rows"][0]["symbol"], "TSLA")
        self.assertIsNone(last["rows"][0]["price"])
        self.assertFalse(last["rows"][0]["fresh"])
        self.assertEqual(self.service.query({"q": "%' OR 1=1 --"})["total"], 0)
        for invalid in ({"sort": "price;DROP TABLE assets"}, {"limit": "101"}, {"offset": "-1"},
                        {"min_price": "nan"}, {"exchange": "OTC"}, {"max_age_sec": "999999"}):
            with self.assertRaises(ValueError):
                self.service.query(invalid)
        self.assertEqual(self.api._req.call_count, calls)
        self.assertEqual(self.count("assets"), 3)

    def test_provider_rate_limit_backoff_never_retries_in_same_tick(self):
        self.api.s.get.return_value = StreamResponse(status=429, headers={"Retry-After": "300"})
        self.assertFalse(self.service.tick())
        self.assertEqual(self.service.status()["last_error"], "provider_rate_limited")
        self.advance(299)
        self.assertFalse(self.service.tick())
        self.assertEqual(self.api.s.get.call_count, 1)
        self.assertEqual(self.service.status()["catalog_count"], 0)


if __name__ == "__main__":
    unittest.main()
