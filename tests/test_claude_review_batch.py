"""Offline contract tests for bounded, revision-labelled Claude review packets."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "claude_review_batch.py"


class ClaudeReviewBatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        files = {
            "symbol_pnl.py": "x = 1\n" * 400,
            "trading_bot.py": "y = 2\n" * 610,
            "tests/test_symbol_pnl.py": "assert True\n" * 50,
            "static/app.js": "const x = 1;\n" * 30,
            "Dockerfile": "FROM python:3.12\n",
            ".github/workflows/check.yml": "name: check\n",
            "static/vendor/bundle.js": "vendor();\n",
            "knowledge/example.json": "{}\n",
            ".env": "not_for_review\n",
            "private.key": "not_for_review\n",
            "docs/explanation.md": "# context\n",
        }
        for name, value in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")
        self.write_git("add", ".")
        self.write_git("-c", "user.name=Fixture", "-c",
                       "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def write_git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def invoke(self, command):
        return subprocess.run(
            [sys.executable, str(SCRIPT), command, "--root", str(self.root)],
            capture_output=True, text=True,
        )

    def test_packets_cover_every_in_scope_line_once_and_are_bounded(self):
        first = self.invoke("@claude review-v7")
        self.assertEqual(first.returncode, 0, first.stderr)
        manifest = json.loads(first.stdout)
        self.assertEqual(manifest["batch"], 1)
        self.assertEqual(manifest["files"], 6)
        self.assertGreater(manifest["total_batches"], 1)
        expected = {"symbol_pnl.py": 400, "trading_bot.py": 610,
                    "tests/test_symbol_pnl.py": 50, "static/app.js": 30,
                    "Dockerfile": 1, ".github/workflows/check.yml": 1}
        actual = {k: [] for k in expected}
        for index in range(1, manifest["total_batches"] + 1):
            result = self.invoke("@claude review-v7 batch-" + str(index))
            self.assertEqual(result.returncode, 0, result.stderr)
            packet = json.loads(result.stdout)
            self.assertEqual(packet["revision"], manifest["revision"])
            self.assertEqual(packet["batch"], index)
            self.assertLessEqual(len(packet["ranges"]), 6)
            for row in packet["ranges"]:
                self.assertIn(row["path"], expected)
                self.assertLessEqual(row["end"] - row["start"] + 1, 180)
                actual[row["path"]].extend(range(row["start"], row["end"] + 1))
        for path, length in expected.items():
            self.assertEqual(actual[path], list(range(1, length + 1)), path)
        self.assertEqual(manifest["ranges"][0]["path"], "symbol_pnl.py")

    def test_only_exact_owner_command_grammar_and_valid_batches_accepted(self):
        for command in ("@claude review-v7 batch-0", "@claude review-v7 batch-9999",
                        "@claude review-v7 batch-01", "@claude review-v7 batch-1; echo bad",
                        "@claude review-v7 batch-1\nextra", "@claude review-v7 anything",
                        "@CLAUDE review-v7", "@claude review-v7 "):
            with self.subTest(command=command):
                result = self.invoke(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_oversized_line_is_explicit_unassigned_gap_not_a_budget_bypass(self):
        (self.root / "oversized.js").write_text("x" * 60000 + "\nsmall();\n", encoding="utf-8")
        self.write_git("add", "oversized.js")
        self.write_git("-c", "user.name=Fixture", "-c",
                       "user.email=fixture@example.invalid", "commit", "-qm", "oversized")
        result = self.invoke("@claude review-v7")
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads(result.stdout)
        self.assertIn("unassigned_ranges", manifest)
        self.assertEqual(manifest["unassigned_ranges"],
                         [{"path": "oversized.js", "start": 1, "end": 1,
                           "reason": "oversized_line"}])
        seen = []
        for index in range(1, manifest["total_batches"] + 1):
            result = self.invoke("@claude review-v7 batch-" + str(index))
            self.assertEqual(result.returncode, 0, result.stderr)
            packet = json.loads(result.stdout)
            self.assertLessEqual(sum(r["bytes"] for r in packet["ranges"]), 40000)
            for row in packet["ranges"]:
                self.assertLessEqual(row["bytes"], 20000)
                if row["path"] == "oversized.js":
                    seen.extend(range(row["start"], row["end"] + 1))
        self.assertEqual(seen, [2])

    def test_dirty_source_does_not_change_immutable_packet_inventory(self):
        before = self.invoke("@claude review-v7")
        self.assertEqual(before.returncode, 0, before.stderr)
        (self.root / "symbol_pnl.py").write_text("changed\n", encoding="utf-8")
        after = self.invoke("@claude review-v7")
        self.assertNotEqual(after.returncode, 0)
        self.assertEqual(after.stdout, "")


if __name__ == "__main__":
    unittest.main()
