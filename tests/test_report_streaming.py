"""Report regressions against real SQLite journals, without broker writes."""
from __future__ import annotations

import io
import json
import os
import resource
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import trade_export
from export_memory_test import ReadOnlyAPI, NOW
from report_streaming import ReportStore, DiskRows, broker_evidence, runtime_evidence, journal_rows, guard_source_columns


class StreamingReportTests(unittest.TestCase):
    def test_stream_serializes_each_bounded_row_in_one_chunk(self):
        with ReportStore() as store:
            rows=store.add("json", [{"symbol":"ABC","nested":[{"api_secret":"hidden","value":1}]},
                                    {"symbol":"DEF","note":"\u00e6\u00f8\u00e5","password":"hidden"}])
            chunks=list(trade_export._json_chunks(rows))
            self.assertLessEqual(len(chunks),5)
            self.assertEqual(json.loads(''.join(chunks)),
                [{"symbol":"ABC","nested":[{"value":1}]},{"symbol":"DEF","note":"\u00e6\u00f8\u00e5"}])


    def test_index_ordered_rows_do_not_query_payload_once_per_row(self):
        with ReportStore() as store:
            rows=store.add("fast", [{"ts":1700000000+i,"symbol":"ABC","value":i,"debug":"x"*4096} for i in range(1000)])
            queries=[]
            store.db.set_trace_callback(queries.append)
            try:
                for order in ("seq", "stamp,seq"):
                    actual=list(rows.select(order=order).converted(lambda row:row["value"]))
                    self.assertEqual(actual,list(range(1000)))
                payload_reads=[q for q in queries if q.startswith("SELECT payload FROM report_rows WHERE seq=")]
                self.assertEqual(payload_reads, [], "Indexed scans must not perform a separate SQL lookup per row")
            finally:
                store.db.set_trace_callback(None)

    def test_analysis_zip_uses_fast_lossless_compression(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(trade_export, "_now", return_value=NOW), patch.object(trade_export.zipfile, "ZipFile", wraps=zipfile.ZipFile) as factory:
                output, manifest=trade_export.build_ai_analysis_export_file(7,d,"test-fast",ReadOnlyAPI())
                try:
                    self.assertEqual(factory.call_args.kwargs["compresslevel"],1)
                    self.assertEqual(manifest.get("compression"),"deflate-fast")
                finally:
                    output.close()
            with patch.object(trade_export, "_now", return_value=NOW):
                output, _=trade_export.build_ai_analysis_export_file(7,d,"test-fast",ReadOnlyAPI())
                with output, zipfile.ZipFile(output) as archive:
                    self.assertIsNone(archive.testzip())
                    data=json.loads(archive.read("AI_ANALYSE.json"))
                    self.assertEqual(data["format"],"TradingBot-AI-Audit-v3")
                    self.assertEqual(data["meta"]["days"],7)

    def test_sparse_csv_compatible_rows_preserve_all_fields_and_redaction(self):
        fixtures = [
            {"a": 1, "nested": {"price": 2, "api_secret": "synthetic-private"}, "missing": None},
            {"a": False, "other": "tekst", "nested": [{"token": "keep", "password": "synthetic-private"}]},
            {"other": 0, "nested": None},
        ]
        keys = {str(key) for row in fixtures for key in row}
        expected = [{key: str(trade_export._cell(row.get(key))) for key in keys} for row in fixtures]
        with ReportStore() as store:
            rows = store.add("sparse", fixtures)
            self.assertEqual(list(trade_export._csv_compatible_rows(rows)), expected)
        self.assertEqual(trade_export._csv_compatible_rows(fixtures), expected)
        self.assertNotIn("synthetic-private", str(expected))

    def test_narrow_sort_retains_order_and_all_payloads(self):
        with ReportStore() as store:
            rows=store.add("wide", [{"ts": 1700000000+i, "symbol":"ABC", "gross_pnl_usd":p, "debug":"x"*10000} for i,p in enumerate([4,1,9,2])])
            result=list(rows.select(order="pnl DESC,seq",limit=3))
            self.assertEqual([r["gross_pnl_usd"] for r in result],[9,4,2])
            self.assertTrue(all(r["debug"]=="x"*10000 for r in result))

    def test_disk_fifo_and_metrics_equal_reference_including_partial_fills(self):
        fills = [
            {"id": "1", "symbol": "ABC", "side": "buy", "qty": "2", "price": "100", "transaction_time": "2026-11-04T10:00:00Z", "order_id": "b1"},
            {"id": "2", "symbol": "ABC", "side": "buy", "qty": "3", "price": "101", "transaction_time": "2026-11-04T10:02:00Z", "order_id": "b2"},
            {"id": "3", "symbol": "ABC", "side": "sell", "qty": "4", "price": "102", "transaction_time": "2026-11-04T11:04:00+01:00", "order_id": "s1"},
            {"id": "4", "symbol": "ABC", "side": "sell", "qty": "2", "price": "99", "transaction_time": "2026-11-04T10:05:00Z", "order_id": "s2"},
            {"id": "5", "symbol": "DEF", "side": "buy", "qty": "1", "price": "7", "transaction_time": "2026-11-04T10:06:00Z"},
            {"id": "bad", "symbol": "ABC", "side": "buy", "qty": "NaN", "price": "100", "transaction_time": "2026-11-04T10:00:00Z"},
        ]
        fills.append(dict(fills[0]))
        expected_coverage = {}
        expected = trade_export._trade_ledger(fills, expected_coverage)
        with ReportStore() as store:
            rows = store.add("fills", reversed(fills))
            coverage = {}
            actual = trade_export._trade_ledger(rows, coverage)
            self.assertIsInstance(actual, DiskRows)
            self.assertEqual(list(actual), expected)
            self.assertEqual(coverage, expected_coverage)
            self.assertEqual(trade_export._metric_block(actual), trade_export._metric_block(expected))

    def test_indexed_decisions_keep_pre_fill_causality_and_exact_ids(self):
        before = {"ts": "2026-11-04T10:00:00Z", "symbol": "ABC", "event_type": "ENTRY", "order_id": "buy", "price": 100}
        future = {"ts": "2026-11-04T10:01:00Z", "symbol": "ABC", "event_type": "ENTRY", "order_id": "other", "price": 500}
        with ReportStore() as store:
            rows = store.add("decisions", [future, before])
            at = datetime(2026, 11, 4, 10, 0, 20, tzinfo=timezone.utc)
            nearest = trade_export._decision_window(rows, "ABC", at)
            self.assertEqual(nearest["price"], 100)
            self.assertEqual(nearest["distance_sec"], 20)
            self.assertEqual(trade_export._exact_decision(rows, "ENTRY", {"id": "buy"}), before)
            self.assertIsNone(trade_export._exact_decision(rows, "ENTRY", {"id": "missing"}))

    def test_exact_order_lookup_does_not_scan_entire_decision_history(self):
        # The cutoff and ORDER BY previously caused SQLite to choose the time
        # index instead of the order identity indexes, scanning unrelated rows.
        with ReportStore() as store:
            rows = store.rows("decisions")
            store.db.executemany(
                "INSERT INTO report_rows(collection,event_kind,order_id,client_order_id,stamp,payload) VALUES(?,?,?,?,?,?)",
                (("decisions","EXIT_REQUEST",str(i),"client-"+str(i),i,"{}") for i in range(50000)))
            store.db.commit()
            rows.append({"event_type":"EXIT_REQUEST","order_id":"target","ts":51000,"price":3})
            rows.append({"event_type":"EXIT_REQUEST","client_order_id":"target-client","ts":50500,"price":2})
            rows.append({"event_type":"EXIT_REQUEST","order_id":"target","ts":52000,"price":4})
            filtered = rows.select("stamp<=?", (51500,))
            steps = [0]
            def count_steps():
                steps[0] += 1
                return 0
            store.db.set_progress_handler(count_steps, 1000)
            try:
                actual = trade_export._exact_decision(filtered,"EXIT_REQUEST",{"id":"target","client_order_id":"target-client"})
                self.assertEqual(actual["price"], 2)
                self.assertIsNone(trade_export._exact_decision(filtered,"EXIT_REQUEST",{"id":"missing"}))
                self.assertLess(steps[0], 20, "Identity lookups scanned unrelated journal rows")
            finally:
                store.db.set_progress_handler(None, 0)



    def test_complete_hold_path_excludes_partial_entry_and_exit_bars(self):
        trade = {"entry_time": "2026-11-04T10:00:20Z", "exit_time": "2026-11-04T10:03:10Z",
                 "entry_price": 100, "exit_price": 101}
        bars = [
            {"t": "2026-11-04T10:00:00Z", "o": 100, "h": 110, "l": 90, "c": 100, "v": 10, "audit_feed": "iex"},
            {"t": "2026-11-04T10:01:00Z", "o": 100, "h": 104, "l": 99, "c": 102, "v": 10, "audit_feed": "iex"},
            {"t": "2026-11-04T10:02:00Z", "o": 102, "h": 103, "l": 98, "c": 101, "v": 10, "audit_feed": "iex"},
            {"t": "2026-11-04T10:03:00Z", "o": 101, "h": 120, "l": 80, "c": 100, "v": 10, "audit_feed": "iex"},
        ]
        with ReportStore() as store:
            path = trade_export._trade_path_stats(trade, store.add("bars", bars))
        strict = path["complete_hold_path"]
        self.assertEqual(strict["state"], "COMPLETE_INTERIOR")
        self.assertEqual(strict["feed"], "iex")
        self.assertEqual(strict["expected_minutes"], 2)
        self.assertEqual(strict["measured_minutes"], 2)
        self.assertEqual(strict["mfe_pct"], 4.0)
        self.assertEqual(strict["mae_pct"], -2.0)
        self.assertEqual(strict["positive_profit_giveback_pct"], 3.0)

    def test_complete_hold_path_missing_or_mixed_bars_are_not_zero_returns(self):
        trade = {"entry_time": "2026-11-04T10:00:00Z", "exit_time": "2026-11-04T10:02:00Z",
                 "entry_price": 100, "exit_price": 100}
        one = {"t": "2026-11-04T10:00:00Z", "o": 100, "h": 102, "l": 99, "c": 101, "v": 10, "audit_feed": "iex"}
        two = {**one, "t": "2026-11-04T10:01:00Z"}
        cases = [
            ([one], "INCOMPLETE"),
            ([one, {**two, "audit_feed": "sip"}], "MIXED_FEED"),
            ([one, {**two, "v": 0}], "INVALID_BAR"),
            ([one, two, {**two, "h": 110}], "CONFLICTING_BAR"),
            ([one, {**two, "audit_feed": None}], "UNKNOWN_FEED"),
        ]
        for bars, expected in cases:
            with self.subTest(expected=expected):
                path = trade_export._trade_path_stats(trade, bars)["complete_hold_path"]
                self.assertEqual(path["state"], expected)
                self.assertIsNone(path["mfe_pct"])
                self.assertIsNone(path["mae_pct"])
                self.assertIsNone(path["positive_profit_giveback_pct"])


    def test_export_hold_path_does_not_hide_conflicting_source_bars(self):
        # Exercise the actual export spool and its two-source merge. Each
        # minute is available from the API; an archived conflicting high
        # must not silently disappear before the strict-path validation.
        class BarAPI(ReadOnlyAPI):
            def bars(self, symbols, timeframe, limit, start, end, feed):
                self.asserted_feed = feed
                return {"ABC": [
                    {"t": "2026-11-04T10:%02d:00Z" % m, "o": 100,
                     "h": 102, "l": 98, "c": 100, "v": 10}
                    for m in range(5)
                ]}
        for conflicting_feed, high, expected in (
            ("iex", 110, "CONFLICTING_BAR"),
            ("sip", 102, "MIXED_FEED"),
            ("iex", 102, "COMPLETE_INTERIOR"),
        ):
            with self.subTest(feed=conflicting_feed, high=high):
                with tempfile.TemporaryDirectory() as state:
                    with sqlite3.connect(Path(state) / "runtime_audit.sqlite") as db:
                        db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)")
                        db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT)")
                        bar = {"t": "2026-11-04T10:01:00Z", "o": 100,
                               "h": high, "l": 98, "c": 100, "v": 10}
                        db.execute("INSERT INTO bars VALUES(?,?,?,?)",
                                   ("ABC", bar["t"], conflicting_feed, json.dumps(bar)))
                    with patch.object(trade_export, "_now", return_value=NOW):
                        output, _ = trade_export.build_ai_analysis_export_file(3, state, "test", BarAPI())
                    with output, zipfile.ZipFile(output) as archive:
                        row = json.loads(archive.read("AI_ANALYSE.json"))["completed_trades"][0]
                    strict = row["market_path"]["complete_hold_path"]
                    self.assertEqual(strict["state"], expected)
                    self.assertEqual(strict["expected_minutes"], 5)
                    self.assertEqual(strict["mfe_pct"], 2.0 if expected == "COMPLETE_INTERIOR" else None)
                    self.assertEqual(row["gross_pnl_usd"], -2)

    def _risk_exit_export(self, event, *, symbol="ABC", stamp="2026-11-04T10:04:59Z"):
        with tempfile.TemporaryDirectory() as state:
            with sqlite3.connect(Path(state) / "runtime_audit.sqlite") as db:
                db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)")
                db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT)")
                db.execute("INSERT INTO events(ts,kind,symbol,payload) VALUES(?,?,?,?)",
                           (stamp, "RISK_EXIT", symbol, json.dumps(event)))
            with patch.object(trade_export, "_now", return_value=NOW):
                output, _ = trade_export.build_ai_analysis_export_file(3, state, "test", ReadOnlyAPI())
            with output, zipfile.ZipFile(output) as archive:
                report = json.loads(archive.read("AI_ANALYSE.json"))
            return report["completed_trades"][0]

    def test_export_distinguishes_local_exit_intent_from_supervision(self):
        row = self._risk_exit_export({"order_id": "sell", "reason": "MISSING_PROTECTION",
            "exit_intent_origin": "LOCAL_INTENT", "exit_intent_adopted": False,
            "initial_exit_intent_reason": "TRAILING_STOP",
            "first_local_exit_intent_reason": "TRAILING_STOP"})
        self.assertEqual(row["exit_reason_inferred"], "TRAILING_STOP")
        self.assertEqual(row["exit_intent_evidence"]["state"], "LOCAL_INTENT")
        self.assertEqual(row["exit_intent_evidence"]["supervision_reason"], "MISSING_PROTECTION")
        self.assertEqual(row["exit_intent_evidence"]["initial_reason"], "TRAILING_STOP")
        self.assertEqual(row["gross_pnl_usd"], -2)

    def test_export_does_not_invent_intent_for_adopted_or_legacy_order(self):
        for extra, expected in (
            ({"exit_intent_origin": "ADOPTED_UNKNOWN", "exit_intent_adopted": True,
              "first_local_exit_intent_reason": "MISSING_PROTECTION"}, "ADOPTED_UNKNOWN"),
            ({}, "LEGACY_UNKNOWN"),
        ):
            with self.subTest(expected=expected):
                row = self._risk_exit_export({"order_id": "sell", "reason": "MISSING_PROTECTION", **extra})
                self.assertEqual(row["exit_reason_inferred"], "MARKET_EXIT_UNVERIFIED")
                self.assertEqual(row["exit_intent_evidence"]["state"], expected)
                self.assertIsNone(row["exit_intent_evidence"]["initial_reason"])
                self.assertEqual(row["exit_intent_evidence"]["supervision_reason"], "MISSING_PROTECTION")

    def test_export_does_not_infer_intent_from_late_or_conflicting_evidence(self):
        event = {"order_id": "sell", "reason": "MISSING_PROTECTION",
                 "exit_intent_origin": "LOCAL_INTENT", "exit_intent_adopted": False,
                 "initial_exit_intent_reason": "TRAILING_STOP",
                 "first_local_exit_intent_reason": "TRAILING_STOP"}
        late = self._risk_exit_export(event, stamp="2026-11-04T10:05:01Z")
        self.assertEqual(late["exit_reason_inferred"], "MARKET_EXIT_UNVERIFIED")
        self.assertFalse(late["exit_intent_evidence"]["observed_before_or_at_fill"])
        wrong = self._risk_exit_export(event, symbol="OTHER")
        self.assertEqual(wrong["exit_reason_inferred"], "MARKET_EXIT_UNVERIFIED")
        self.assertEqual(wrong["exit_intent_evidence"]["state"], "IDENTITY_CONFLICT")
        self.assertIsNone(wrong["exit_risk_event_exact"])

    def test_runtime_and_broker_streams_apply_time_window_without_database_writes(self):
        with tempfile.TemporaryDirectory() as state, ReportStore() as store:
            root = Path(state)
            with sqlite3.connect(root / "runtime_audit.sqlite") as db:
                db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)")
                db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT)")
                for stamp in ("2026-11-04T10:00:00Z", "2026-11-06T10:00:00Z"):
                    db.execute("INSERT INTO events(ts,kind,symbol,payload) VALUES(?,?,?,?)", (stamp, "RISK_EXIT", "ABC", json.dumps({"order_id": "sell", "reason": "STOP", "password": "hidden"})))
                    db.execute("INSERT INTO bars VALUES(?,?,?,?)", ("ABC", stamp, "iex", json.dumps({"t": stamp, "c": 101})))
            with sqlite3.connect(root / "broker_history.sqlite") as db:
                db.execute("CREATE TABLE trade_events(id TEXT,ts TEXT,payload TEXT)")
                db.execute("CREATE TABLE activities(id TEXT,payload TEXT)")
                for i, stamp in enumerate(("2026-11-04T10:00:00Z", "2026-11-06T10:00:00Z")):
                    row = {"id": str(i), "transaction_time": stamp}
                    db.execute("INSERT INTO trade_events VALUES(?,?,?)", (str(i), stamp, json.dumps(row)))
                    db.execute("INSERT INTO activities VALUES(?,?)", (str(i), json.dumps(row)))
            start, end = "2026-11-04T00:00:00Z", "2026-11-05T14:00:00Z"
            stat = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.iterdir()}
            runtime = runtime_evidence(store, root, start, end)
            broker = broker_evidence(store, root, start, end)
            self.assertEqual(len(runtime["events"]), 1)
            self.assertEqual(len(runtime["bars"]["ABC"]), 1)
            self.assertEqual(len(broker["activities"]), 1)
            self.assertEqual(len(broker["trade_updates"]), 1)
            raw = "".join(trade_export._json_chunks({"runtime": runtime, "broker": broker}))
            self.assertNotIn("hidden", raw)
            self.assertEqual(len(json.loads(raw)["runtime"]["bars"]["ABC"]), 1)
            self.assertEqual(stat, {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in root.iterdir()})

    def test_memory_pressure_and_disk_pressure_abort_and_cleanup(self):
        import memory_runtime
        with tempfile.TemporaryDirectory() as state:
            output = tempfile.TemporaryFile()
            with patch.object(memory_runtime, "export_memory_status", return_value={"allowed": False, "error": "MEMORY_HEADROOM_LOW"}), \
                 patch.object(trade_export, "_now", return_value=NOW), \
                 patch.object(trade_export.tempfile, "TemporaryFile", return_value=output):
                with self.assertRaisesRegex(RuntimeError, "REPORT_MEMORY_PRESSURE"):
                    trade_export.build_ai_analysis_export_file(3, state, "test", ReadOnlyAPI())
            self.assertTrue(output.closed)
        with ReportStore() as store:
            path = Path(store.directory.name)
            with patch("report_streaming.shutil.disk_usage", return_value=type("Space", (), {"free": 1})()):
                with self.assertRaisesRegex(RuntimeError, "REPORT_TEMPORARY_SPACE_LOW"):
                    store.check_resources()
        self.assertFalse(path.exists())

    def test_historical_bars_are_paged_with_bounded_requests(self):
        class BarsAPI:
            cfg = type("Cfg", (), {"data_base": "https://example.invalid", "stock_feed": "iex"})()
            calls = []

            def _req(self, method, url, params):
                self.calls.append((method, params))
                index = 1 if params.get("page_token") else 0
                return {"bars": {"ABC": [{"t": f"2026-11-04T10:0{index}:00Z", "c": 100+index}]}, "next_page_token": "p2" if index == 0 else None}

        with ReportStore() as store:
            api = BarsAPI()
            result, errors = trade_export._fetch_trade_bars(api, [{"symbol": "ABC"}], {"range_start_utc": "2026-11-04T00:00:00Z", "range_end_utc": "2026-11-05T00:00:00Z"}, 1, _store=store)
            self.assertFalse(errors)
            self.assertEqual(len(result["ABC"]), 2)
            self.assertTrue(all(method == "GET" and params["limit"] == 1000 for method, params in api.calls))

    def test_oversized_source_cells_are_rejected_before_json_decode(self):
        with tempfile.TemporaryDirectory() as state, ReportStore() as store:
            root = Path(state)
            oversized = "x" * (3 * 1024 * 1024)
            stamp = "2026-11-04T10:00:00Z"
            start, end = "2026-11-04T00:00:00Z", "2026-11-05T00:00:00Z"
            with sqlite3.connect(root / "runtime_audit.sqlite") as db:
                db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)")
                db.execute("INSERT INTO events VALUES(1,?,?,?,?)", (stamp, "OBSERVATION", "ABC", oversized))
            with sqlite3.connect(root / "broker_history.sqlite") as db:
                db.execute("CREATE TABLE trade_events(id TEXT,ts TEXT,payload TEXT)")
                db.execute("CREATE TABLE activities(id TEXT,payload TEXT)")
                db.execute("INSERT INTO activities VALUES('oversized',?)", (oversized,))
            with sqlite3.connect(root / "learning_v3.sqlite") as db:
                db.execute("CREATE TABLE decisions(ts TEXT,arbitrary_column TEXT)")
                db.execute("INSERT INTO decisions VALUES(?,?)", (stamp, oversized))
            # The SQL length preflight must win before decoding even one raw
            # payload; it also checks all journal columns, not just 'payload'.
            with patch("report_streaming.decoded", side_effect=AssertionError("decoded oversized source")):
                with self.assertRaisesRegex(RuntimeError, "^REPORT_ROW_TOO_LARGE$"):
                    runtime_evidence(store, root, start, end)
                with self.assertRaisesRegex(RuntimeError, "^REPORT_ROW_TOO_LARGE$"):
                    broker_evidence(store, root, start, end)
                with self.assertRaisesRegex(RuntimeError, "^REPORT_ROW_TOO_LARGE$"):
                    list(journal_rows(root, "decisions", start, end, []))
            snapshot = root / "status.json"
            snapshot.write_text(oversized)
            with patch.object(Path, "read_text", side_effect=AssertionError("read oversized snapshot")):
                with self.assertRaisesRegex(RuntimeError, "^REPORT_ROW_TOO_LARGE$"):
                    trade_export._read_json(snapshot, {})

    def test_allocation_failure_in_market_history_is_not_swallowed(self):
        api = ReadOnlyAPI()
        with ReportStore() as store, patch.object(api, "bars", side_effect=MemoryError("allocation")):
            with self.assertRaises(MemoryError):
                trade_export._fetch_trade_bars(api, [{"symbol": "ABC"}], {}, 3, _store=store)

    def test_source_length_guard_supports_sqlite_before_octet_length(self):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE evidence(payload TEXT)")
            db.execute("INSERT INTO evidence VALUES('æøå')")
            with patch("report_streaming.sqlite3.sqlite_version_info", (3, 40, 1)):
                guard_source_columns(db, "evidence", ["payload"])
                db.execute("INSERT INTO evidence VALUES(?)", ("x" * (2 * 1024 * 1024+1),))
                with self.assertRaisesRegex(RuntimeError, "^REPORT_ROW_TOO_LARGE$"):
                    guard_source_columns(db, "evidence", ["payload"])

    def test_late_local_read_error_is_reported_separately_from_broker_coverage(self):
        with tempfile.TemporaryDirectory() as state, patch.object(trade_export, "_now", return_value=NOW):
            with sqlite3.connect(Path(state) / "learning_v3.sqlite") as db:
                # A damaged/migrated shadow schema must remain visible even
                # though the broker API calls have already completed.
                db.execute("CREATE TABLE shadow_signals(id INTEGER)")
            output, manifest = trade_export.build_ai_analysis_export_file(3, state, "test", ReadOnlyAPI())
            try:
                with zipfile.ZipFile(output) as archive:
                    report = json.loads(archive.read("AI_ANALYSE.json"))
                self.assertTrue(report["diagnostics"]["api_history_complete"])
                self.assertFalse(report["diagnostics"]["evidence_read_complete"])
                self.assertTrue(any("shadow_signals" in error for error in manifest["errors"]))
            finally:
                output.close()

    def test_large_journal_is_exported_completely_with_bounded_peak_rss(self):
        # 24,000 wide rows are ~100 MiB before Python dict overhead. A report
        # must not retain that journal in memory just because its ZIP is a file.
        result = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--memory-case", "24000", "3"],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        metrics = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(metrics["decisions"], 24000)
        self.assertEqual(metrics["shadow_rows"], 24000)
        self.assertEqual(metrics["events"], 2400)
        self.assertLess(metrics["report_peak_delta_bytes"], 32 * 1024 * 1024, metrics)
        self.assertGreater(metrics["json_bytes"], 100 * 1024 * 1024, metrics)


def memory_case(count, days):
    import gc
    import time
    from memory_runtime import memory_snapshot

    started = time.monotonic()
    with tempfile.TemporaryDirectory() as state:
        root = Path(state)
        stamp = (NOW-timedelta(days=1)).isoformat()
        wide = "telemetry-é-" * 350
        with sqlite3.connect(root / "learning_v3.sqlite") as db:
            db.execute("CREATE TABLE decisions(id INTEGER PRIMARY KEY,ts TEXT,symbol TEXT,action TEXT,debug TEXT)")
            db.execute("CREATE TABLE shadow_signals(id INTEGER PRIMARY KEY,ts TEXT,symbol TEXT,model TEXT,outcome_15m REAL)")
            db.executemany("INSERT INTO decisions VALUES(?,?,?,?,?)", ((i, stamp, "ABC", "HOLD", wide) for i in range(count)))
            db.executemany("INSERT INTO shadow_signals VALUES(?,?,?,?,?)", ((i, stamp, "ABC", "candidate", .001 if i % 2 else -.001) for i in range(count)))
        with sqlite3.connect(root / "runtime_audit.sqlite") as db:
            db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY,ts TEXT,kind TEXT,symbol TEXT,payload TEXT)")
            db.execute("CREATE TABLE bars(symbol TEXT,ts TEXT,feed TEXT,payload TEXT)")
            raw = json.dumps({"note": wide, "authorization": "secret-not-in-report"})
            db.executemany("INSERT INTO events VALUES(?,?,?,?,?)", ((i, stamp, "OBSERVATION", "ABC", raw) for i in range(count//10)))
        source_bytes = sum(p.stat().st_size for p in root.iterdir())
        gc.collect()
        before = memory_snapshot()["process_rss_bytes"]
        with patch.object(trade_export, "_now", return_value=NOW):
            output, manifest = trade_export.build_ai_analysis_export_file(days, state, "stress-test", ReadOnlyAPI())
        # Linux getrusage(RUSAGE_SELF).ru_maxrss may retain the pre-exec
        # high-water mark inherited from the parent running the entire suite.
        # /proc/self/status VmHWM measures the actual new process image.
        # Preserve the same 32 MiB acceptance limit and fail if unavailable.
        peak = memory_snapshot()["process_peak_rss_bytes"]
        assert isinstance(peak, int) and peak >= before
        inherited_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        zip_bytes = output.seek(0, 2)
        output.seek(0)
        # Verify completeness in a separate process: reading a JSON document
        # in the consumer must not contaminate the producer's RSS measurement.
        with zipfile.ZipFile(output) as archive:
            info = archive.getinfo("AI_ANALYSE.json")
            with archive.open("AI_ANALYSE.json") as content:
                decisions = shadows = events = 0
                previous = b""
                seen_secret = False
                while True:
                    part = content.read(64 * 1024)
                    if not part:
                        break
                    data = previous + part
                    # Count unique fixture markers across chunk boundaries.
                    marker_counts = [(b'"action":"HOLD"', "decision"), (b'"model":"candidate"', "shadow"), (b'"kind":"OBSERVATION"', "event")]
                    boundary = max(0, len(data)-100)
                    for marker, kind in marker_counts:
                        pos = 0
                        while True:
                            pos = data.find(marker, pos, boundary+len(marker)-1)
                            if pos < 0 or pos >= boundary:
                                break
                            if kind == "decision": decisions += 1
                            elif kind == "shadow": shadows += 1
                            else: events += 1
                            pos += len(marker)
                    seen_secret |= b"secret-not-in-report" in data
                    previous = data[boundary:]
                # Last <=100 bytes contain only closing metadata in this schema.
                assert not seen_secret
        output.close()
        print(json.dumps({"days": days, "source_bytes": source_bytes, "source_decisions": count,
                          "decisions": decisions, "shadow_rows": shadows, "events": events,
                          "rss_before_bytes": before, "peak_rss_bytes": peak, "getrusage_peak_bytes": inherited_peak,
                          "report_peak_delta_bytes": max(0, peak-before), "json_bytes": info.file_size,
                          "zip_bytes": zip_bytes, "duration_sec": round(time.monotonic()-started, 3)}))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--memory-case":
        memory_case(int(sys.argv[2]), int(sys.argv[3]))
    else:
        unittest.main()
