import json
import re
import tempfile
import unittest
from pathlib import Path

import feature_flags as ff

ROOT = Path(__file__).resolve().parent.parent
AFTER = ff._epoch("2026-12-27T00:00:00Z")


class FeatureFlagTests(unittest.TestCase):
    def _ctl(self, content):
        d = tempfile.mkdtemp()
        p = Path(d) / "control.json"
        if content is not None:
            p.write_text(content, encoding="utf-8")
        return p

    def test_default_on(self):
        for content in (None, "not json", "[]", "{}", json.dumps({"ai_training_enabled": "no"})):
            for name in ff.DATA_FLAGS:
                self.assertTrue(ff.enabled(self._ctl(content), name, now=AFTER), (content, name))

    def test_off_only_for_false_and_per_flag(self):
        p = self._ctl(json.dumps({"ai_training_enabled": False}))
        self.assertFalse(ff.enabled(p, "ai_training_enabled", now=AFTER))
        self.assertTrue(ff.enabled(p, "v7_shadow_enabled", now=AFTER))

    def test_timed_pause_only_three_data_parts_and_expires(self):
        p = self._ctl("{}")
        before = ff._epoch("2026-12-24T00:00:00Z")
        for name in ("ai_training_enabled", "v7_shadow_enabled", "ai_pilot_trial_enabled"):
            self.assertFalse(ff.enabled(p, name, now=before), name)
            self.assertTrue(ff.enabled(p, name, now=AFTER), name)
        self.assertTrue(ff.enabled(p, "research_worker_enabled", now=before))

    def test_trading_code_does_not_read_flags(self):
        for f in ("stock_trend_paper.py", "crypto_trend_paper.py", "crypto_experiment_paper.py",
                  "drawdown_guard.py", "trend_risk.py", "paper_aep_protection.py", "execution_guard.py"):
            src = (ROOT / f).read_text(encoding="utf-8")
            self.assertNotIn("feature_flags", src, f)
            for name in ff.DATA_FLAGS:
                self.assertNotIn(name, src, f)

    def test_flags_gate_only_data_ticks_in_cloud_app(self):
        src = (ROOT / "cloud_app.py").read_text(encoding="utf-8")
        # Trend engines, stops and guard are called without any flag check in front of them.
        for call in ("stock_trend_paper.tick(", "crypto_trend_paper.tick(", "crypto_experiment_paper.tick(",
                     "trend_shadow.tick("):
            i = src.index(call)
            self.assertNotIn("feature_flags", src[max(0, i - 400):i], call)
        # The training loop must still run the engines before it checks the training flag.
        self.assertLess(src.index("stock_trend_paper.tick("), src.index("'ai_training_enabled'"))
        self.assertLess(src.index("crypto_trend_paper.tick("), src.index("'ai_training_enabled'"))
        for name in ff.DATA_FLAGS:
            self.assertEqual(len(re.findall(f"'{name}'", src)), 1, name)

    def test_control_defaults_and_api_accept_flags(self):
        tb = (ROOT / "trading_bot.py").read_text(encoding="utf-8")
        cs = (ROOT / "control_server.py").read_text(encoding="utf-8")
        for name in ff.DATA_FLAGS:
            self.assertIn(f'"{name}": True', tb)
            self.assertEqual(cs.count(f'"{name}"') + cs.count(f"'{name}'"), 2, name)


if __name__ == "__main__":
    unittest.main()
