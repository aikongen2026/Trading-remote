"""The multi-GB learning copy gets exactly one SQLite check per build.

A full integrity_check before the credential scan plus a quick_check after
the scrub ran out of the Render build budget. Synthetic SQLite only.
"""
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import local_backup_export as export


class SingleLearningCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in export.EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("CREATE TABLE evidence(x TEXT)")
                db.execute("INSERT INTO evidence VALUES('fixture')")
        env = patch.dict(os.environ, {"ALPACA_PAPER": "true"})
        env.start()
        self.addCleanup(env.stop)

    def learning(self, debug):
        with closing(sqlite3.connect(self.root / "learning_v3.sqlite")) as db, db:
            db.execute("CREATE TABLE decisions(id INTEGER PRIMARY KEY, context_json TEXT)")
            db.execute("INSERT INTO decisions(context_json) VALUES(?)", (json.dumps({"debug": debug}),))

    def build(self):
        checks = []
        real = export.sqlite3.connect

        class Spy(sqlite3.Connection):
            path = ""
            def execute(self, sql, *args):
                low = sql.lower()
                if "integrity_check" in low or "quick_check" in low:
                    checks.append((self.path, low.split()[1]))
                return super().execute(sql, *args)

        def connect(path, *a, **k):
            conn = real(path, *a, factory=Spy, **k)
            conn.path = Path(str(path).split("?")[0]).name
            return conn

        with patch.object(export.sqlite3, "connect", connect), redirect_stdout(StringIO()):
            stream, _, _ = export.make_archive(self.root)
        try:
            with zipfile.ZipFile(stream) as archive, tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "l.sqlite"
                out.write_bytes(archive.read("learning_v3.sqlite"))
                with closing(real(out)) as db:
                    self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            stream.close()
        return checks

    def learning_checks(self, checks):
        return [kind for name, kind in checks if name.startswith("learning_v3.sqlite")]

    def test_clean_learning_copy_gets_one_quick_check(self):
        self.learning({"note": "kept"})
        checks = self.build()
        self.assertEqual(self.learning_checks(checks), ["quick_check"])
        for name in export.EVIDENCE_FILES:
            if name != "learning_v3.sqlite":
                self.assertIn((name, "integrity_check"), checks)

    def test_scrubbed_learning_copy_gets_one_quick_check(self):
        self.learning({"api_key": "synthetic_test_value_1234567890"})
        self.assertEqual(self.learning_checks(self.build()), ["quick_check"])


if __name__ == "__main__":
    unittest.main()
