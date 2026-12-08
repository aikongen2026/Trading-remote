"""Private historical intake must run through the existing guarded V7 worker."""
import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from ai_training_worker import tick
from memory_runtime import HEAVY_WORK_LOCK
from scripts.fit_v7_report_samples import COHORTS
from trading_intelligence_v6 import MODEL_FILE, VERSION

NOW = 1796700000
BUDGET = {"small_research_allowed": True, "telemetry_allowed": True,
          "remaining_bytes": 128 * 1048576, "new_entries_blocked": False}
NAME = "V7_report_training_samples_20261208.json"
RESULT = "private_report_fit_v1.json"


class RuntimePrivateReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parent = self.root / "private_v7_research"
        self.parent.mkdir(mode=0o700)
        self.package = self.parent / ("a" * 16)
        self.package.mkdir(mode=0o700)
        self.status()
        self.old = {"version": VERSION, "mode": "PAPER_SHADOW_ONLY",
                    "asof": self.iso(NOW), "order_authority": False,
                    "auto_promotion": False, "trained_models": 1,
                    "model_id": "0123456789abcdef", "models": {"pilot_stock": {}}}
        (self.root / MODEL_FILE).write_text(json.dumps(self.old))
        self.before = (self.root / MODEL_FILE).read_bytes()
        self.data = {"schema": "v7_private_historical_development_v1",
                     "source_revision": "1" * 40,
                     "source_files": [{"name": "TradingBot_AI_ANALYSE_7d_20261208_205637UTC.zip",
                                       "sha256": "2" * 64}],
                     "order_authority": False, "auto_promotion": False,
                     "records": {key: [] for key in COHORTS}}
        key = "v7_replay_entry_stock"
        # Eight chronological days, alternating positive/negative labels, fixed
        # synthetic features. Enough samples for the actual repository fitter.
        self.data["records"][key] = [
            [NOW - 9*86400 + day*86400 + i*120,
             [float(i % 2)] * len(COHORTS[key][0]),
             30.0 if i % 2 else -30.0, "TARGET" if i % 2 else "STOP"]
            for day in range(8) for i in range(30)
        ]
        self.write_package()
        for target, value in (("ai_training_worker.disk_budget", BUDGET),
                              ("ai_training_worker.admission", True)):
            p = patch(target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def iso(t):
        return datetime.fromtimestamp(t, timezone.utc).isoformat()

    def status(self, paper=True, auth=True, timestamp=NOW):
        (self.root / "status.json").write_text(json.dumps(
            {"paper": paper, "auth_ok": auth, "last_update": self.iso(timestamp)}))

    def private_write(self, name, data):
        p = self.package / name
        p.write_bytes(data)
        p.chmod(0o600)
        return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def write_package(self):
        spec = self.private_write(NAME, json.dumps(self.data).encode())
        research_name = "V7_report_research_20261208.json"
        research = {k: self.data[k] for k in ("schema", "source_revision", "source_files",
                                               "order_authority", "auto_promotion")}
        research["activation_ready"] = False
        research_spec = self.private_write(research_name, json.dumps(research).encode())
        meta = {"format": "private_v7_learning_package_v1",
                "source_revision": self.data["source_revision"],
                "source_files": self.data["source_files"],
                "sample_count": sum(map(len, self.data["records"].values())),
                "created_from_report_cutoff_utc": self.iso(NOW - 3600),
                "order_authority": False, "auto_promotion": False,
                "activation_ready": False, "files": {NAME: spec, research_name: research_spec}}
        self.private_write("manifest.json", json.dumps(meta).encode())

    def test_existing_worker_fits_staged_package_once_without_replacing_active_model(self):
        result = tick(self.root, NOW)
        self.assertEqual(result["state"], "PRIVATE_REPORT_FITTED")
        path = self.package / RESULT
        saved = json.loads(path.read_text())
        self.assertEqual(saved["trained_models"], 1)
        self.assertEqual(saved["models"]["v7_replay_entry_stock"]["samples"], 240)
        self.assertEqual(saved["models"]["v7_replay_entry_stock"]["state"], "TRAINED_SHADOW")
        self.assertFalse(saved["order_authority"])
        self.assertFalse(saved["auto_promotion"])
        self.assertFalse(saved["activation_ready"])
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        before = path.read_bytes()
        self.assertEqual(tick(self.root, NOW+1)["state"], "CURRENT")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual((self.root / MODEL_FILE).read_bytes(), self.before)
        self.assertFalse(HEAVY_WORK_LOCK.locked())

    def test_invalid_or_ambiguous_source_preserves_active_model(self):
        p = self.package / NAME
        p.write_bytes(p.read_bytes() + b" ")
        result = tick(self.root, NOW)
        self.assertEqual(result["private_report_learning"]["state"], "REJECTED")
        self.assertFalse((self.package / RESULT).exists())
        self.write_package()
        (self.parent / ("b" * 16)).mkdir(mode=0o700)
        result = tick(self.root, NOW)
        self.assertEqual(result["private_report_learning"]["state"], "AMBIGUOUS")
        self.assertEqual((self.root / MODEL_FILE).read_bytes(), self.before)

    def test_existing_guards_defer_private_fit(self):
        for paper, auth, stamp in ((False, True, NOW), (True, False, NOW), (True, True, NOW-100)):
            self.status(paper, auth, stamp)
            self.assertEqual(tick(self.root, NOW)["state"], "PAPER_STATUS_UNAVAILABLE")
        self.status()
        with patch("ai_training_worker.disk_budget", return_value={"small_research_allowed": False}):
            self.assertEqual(tick(self.root, NOW)["private_report_learning"]["state"], "STORAGE_DEFERRED")
        with patch("ai_training_worker.admission", return_value=False):
            self.assertEqual(tick(self.root, NOW)["private_report_learning"]["state"], "MEMORY_DEFERRED")
        with HEAVY_WORK_LOCK:
            self.assertEqual(tick(self.root, NOW)["private_report_learning"]["state"], "HEAVY_WORK_DEFERRED")
        self.assertFalse((self.package / RESULT).exists())
        self.assertEqual((self.root / MODEL_FILE).read_bytes(), self.before)

    def test_mature_cutoff_and_private_permissions_required(self):
        key = "v7_replay_entry_stock"
        self.data["records"][key][-1][0] = NOW + 600
        self.write_package()
        self.assertEqual(tick(self.root, NOW)["private_report_learning"]["state"], "REJECTED")
        self.data["records"][key][-1][0] = NOW - 86400
        self.write_package()
        (self.package / NAME).chmod(0o644)
        self.assertEqual(tick(self.root, NOW)["private_report_learning"]["state"], "REJECTED")
        self.assertFalse((self.package / RESULT).exists())


if __name__ == "__main__":
    unittest.main()
