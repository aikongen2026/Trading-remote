import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import control_server as cs
from source_status import build_source_status

STATUS = {
    "day_pnl_usd": 123.45, "orders": [{"id": "secret-order"}], "symbols": {"AEP": {"pos_qty": 2}},
    "intelligence": {
        "source_health": {"fed": "OK", "sec": "ERROR:HTTP:403", "crypto_analysis": "DEGRADED:QUOTE_COVERAGE:5/6"},
        "source_diagnostics": {
            "fed": {"kind": "NEWS", "last_success_at": "2026-12-17T19:50:00Z", "fetched_items": 10, "token": "SECRET"},
            "sec": {"http_status": 403, "error": "https://x.example/?key=SECRET"},
        },
        "world": {"asof": "2026-12-17T19:55:00Z"},
    },
}


class SourceStatusTests(unittest.TestCase):
    def test_single_timeout_retry_is_neutral_and_repeated_timeout_is_warn(self):
        status = {"intelligence": {
            "source_health": {"statcan": "RETRYING:ReadTimeout", "usgs": "DEGRADED:ReadTimeout"},
            "source_diagnostics": {"statcan": {"state": "RETRYING", "error": "ReadTimeout"},
                                   "usgs": {"state": "DEGRADED", "error": "ReadTimeout"}}}}
        out = build_source_status(status, datetime(2026, 12, 20, 7, 0, tzinfo=timezone.utc))
        by = {s["key"]: s["level"] for s in out["sources"]}
        self.assertEqual(by, {"statcan": "neutral", "usgs": "warn"})
        self.assertEqual(out["needs_attention"], 1)

    def test_empty_context_bars_are_neutral_only_on_a_us_weekend(self):
        status = {"intelligence": {
            "source_health": {"market_context_sip": "DEGRADED:NO_CONTEXT_BARS"},
            "source_diagnostics": {"market_context_sip": {"state": "EMPTY", "http_status": 200, "error": None}}}}
        saturday = datetime(2026, 12, 19, 7, 0, tzinfo=timezone.utc)
        monday = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
        self.assertEqual(build_source_status(status, saturday)["sources"][0]["level"], "neutral")
        self.assertEqual(build_source_status(status, saturday)["needs_attention"], 0)
        self.assertEqual(build_source_status(status, monday)["sources"][0]["level"], "warn")
        status["intelligence"]["source_diagnostics"]["market_context_sip"]["error"] = "ReadTimeout"
        self.assertEqual(build_source_status(status, saturday)["sources"][0]["level"], "warn")

    def test_builds_ages_levels_and_whitelists(self):
        now = datetime(2026, 12, 17, 20, 0, tzinfo=timezone.utc)
        out = build_source_status(STATUS, now)
        by = {s["key"]: s for s in out["sources"]}
        self.assertEqual(by["fed"]["level"], "ok")
        self.assertEqual(by["fed"]["last_success_age_sec"], 600)
        self.assertEqual(by["sec"]["level"], "warn")
        self.assertEqual(by["crypto_analysis"]["level"], "warn")
        self.assertEqual(out["needs_attention"], 2)
        self.assertEqual(out["analysis_age_sec"], 300)
        self.assertNotIn("SECRET", str(out))
        self.assertNotIn("secret-order", str(out))

    def test_ok_variants_are_ok(self):
        health = {"a": "OK:50", "b": "OK_METADATA:6", "c": "CONNECTED:7/7", "d": "OK_CONTEXT_DATE_ONLY:4"}
        out = build_source_status({"intelligence": {"source_health": health}})
        self.assertEqual({s["level"] for s in out["sources"]}, {"ok"})

    def test_empty_status(self):
        self.assertEqual(build_source_status({})["sources"], [])

    def test_endpoint_public_without_login(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        for name, value in [("STATUS_PATH", Path(tmp.name) / "status.json"), ("AUTH_REQUIRED", True)]:
            p = patch.object(cs, name, value); p.start(); self.addCleanup(p.stop)
        cs.safe_write_json(cs.STATUS_PATH, STATUS)
        c = cs.app.test_client()
        self.assertEqual(c.get("/api/status").status_code, 401)
        r = c.get("/api/kildestatus")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.get_json()["sources"]), 3)
        self.assertNotIn("SECRET", r.get_data(as_text=True))
        self.assertEqual(c.post("/api/kildestatus").status_code, 405)


if __name__ == "__main__":
    unittest.main()
