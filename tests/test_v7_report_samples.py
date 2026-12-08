import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.fit_v7_report_samples import COHORTS, load_bundle, fit_bundle


class PrivateReportFitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "private.json"
        self.data = {
            "schema": "v7_private_historical_development_v1",
            "source_revision": "1" * 40,
            "source_files": [{"name": "TradingBot_AI_ANALYSE_7d_20261208_205637UTC.zip",
                              "sha256": "2" * 64}],
            "order_authority": False,
            "auto_promotion": False,
            "records": {key: [] for key in COHORTS},
        }

    def write(self, data):
        raw = json.dumps(data).encode()
        self.path.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def test_reuses_existing_fits_with_exact_feature_schema(self):
        key = "v7_entry_stock"
        self.data["records"][key] = [[1796140800, [1.0] * len(COHORTS[key][0]), -3.0, "STOP"]]
        digest = self.write(self.data)
        data = load_bundle(self.path, digest)
        with patch("scripts.fit_v7_report_samples.fit",
                   side_effect=lambda rows, features, target: {
                       "state": "INSUFFICIENT_EVIDENCE", "model": None,
                       "samples": len(rows), "features": list(features), "target": target,
                   }) as fit:
            result = fit_bundle(data, digest)
        self.assertEqual(fit.call_count, len(COHORTS))
        self.assertEqual(result["models"][key]["samples"], 1)
        self.assertEqual(result["models"][key]["features"], list(COHORTS[key][0]))
        self.assertFalse(result["order_authority"])
        self.assertFalse(result["activation_ready"])
        self.assertTrue(all(not m["auto_promotion"] for m in result["models"].values()))

    def test_checksum_and_authority_fail_closed(self):
        digest = self.write(self.data)
        with self.assertRaisesRegex(ValueError, "checksum"):
            load_bundle(self.path, "f" * 64)
        for key in ("auto_promotion", "order_authority"):
            bad = copy.deepcopy(self.data)
            bad[key] = True
            with self.assertRaisesRegex(ValueError, "schema"):
                load_bundle(self.path, self.write(bad))

    def test_bad_features_or_duplicate_sources_rejected(self):
        bad = copy.deepcopy(self.data)
        bad["records"]["v7_entry_stock"] = [[1796140800, [1.0], 2.0, "TARGET"]]
        with self.assertRaisesRegex(ValueError, "sample"):
            load_bundle(self.path, self.write(bad))
        bad = copy.deepcopy(self.data)
        bad["source_files"].append(bad["source_files"][0])
        with self.assertRaisesRegex(ValueError, "source_identity"):
            load_bundle(self.path, self.write(bad))

    def test_real_existing_fit_is_called_on_empty_cohorts(self):
        digest = self.write(self.data)
        result = fit_bundle(load_bundle(self.path, digest), digest)
        self.assertEqual(result["trained_models"], 0)
        self.assertTrue(all(m["state"] == "INSUFFICIENT_EVIDENCE"
                            for m in result["models"].values()))


if __name__ == "__main__":
    unittest.main()
