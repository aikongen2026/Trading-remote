"""Traffic deferral exits 0 and names the last real upload; others still fail."""
import contextlib
import io
import unittest
from scripts import automatic_onedrive_archive as job


class Resp:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def run(body):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = job.handle_deferral(Resp(body))
    return code, out.getvalue()


class TrafficDeferralTests(unittest.TestCase):
    def test_traffic_deferral_exits_zero_with_last_upload(self):
        code, out = run({"error": "render_bandwidth_budget_low", "last_upload_utc": "2026-12-18T07:21:08Z"})
        self.assertEqual(code, 0)
        self.assertIn("last_real_upload=2026-12-18T07:21:08Z", out)

    def test_missing_or_malformed_date_is_unknown_not_injected(self):
        code, out = run({"error": "render_bandwidth_budget_low", "last_upload_utc": "x\n::error::boom"})
        self.assertEqual(code, 0)
        self.assertIn("last_real_upload=unknown", out)
        self.assertNotIn("boom", out)

    def test_other_deferrals_and_unknown_still_fail(self):
        for reason in ("heavy_work_in_progress", "manual_archive_memory_low", "paper_only_required", "weird"):
            code, _ = run({"error": reason})
            self.assertEqual(code, 1, reason)
        code, _ = job.handle_deferral(type("R", (), {"json": lambda s: (_ for _ in ()).throw(ValueError())})()), None
        self.assertEqual(code, 1)

    def test_interval_cases_unchanged(self):
        code, _ = run({"error": "archive_interval"})
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
