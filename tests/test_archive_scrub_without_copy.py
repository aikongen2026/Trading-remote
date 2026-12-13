"""A scrubbed learning snapshot that rescans clean needs no second full copy.

Synthetic SQLite only; no broker, network or production data. The raw
credential scan stays the authority: remnants still force compaction.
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
from archive_safety import PATTERN
from history_archive_safety import MARKER

TOKEN = '{"api_key":"synthetic_test_value_1234567890"}'


class ScrubWithoutCopyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in export.EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("CREATE TABLE evidence(x TEXT)")
                db.execute("INSERT INTO evidence VALUES('fixture')")
        self.learning = self.root / "learning_v3.sqlite"
        with closing(sqlite3.connect(self.learning)) as db, db:
            db.execute("CREATE TABLE decisions(id INTEGER PRIMARY KEY, context_json TEXT)")
            db.execute("INSERT INTO decisions(context_json) VALUES(?)",
                       (json.dumps({"debug": {"note": "kept"}}),))
            db.execute("INSERT INTO decisions(context_json) VALUES(?)",
                       (json.dumps({"debug": json.loads(TOKEN)}),))
        env = patch.dict(os.environ, {"ALPACA_PAPER": "true"})
        env.start()
        self.addCleanup(env.stop)

    def build(self):
        stages = []
        with redirect_stdout(StringIO()):
            stream, _, manifest = export.make_archive(
                self.root, on_progress=lambda stage, name, *_: stages.append((stage, name)))
        try:
            with zipfile.ZipFile(stream) as archive:
                member = archive.read("learning_v3.sqlite")
        finally:
            stream.close()
        return stages, manifest, member

    def rows(self, member):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "restored.sqlite"
            path.write_bytes(member)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                return [json.loads(r[0]) for r in db.execute(
                    "SELECT context_json FROM decisions ORDER BY id")]

    def test_live_field_scrub_that_rescans_clean_skips_full_compaction_copy(self):
        before = self.learning.read_bytes()
        stages, manifest, member = self.build()
        self.assertNotIn(("compact", "learning_v3.sqlite"), stages)
        self.assertIsNone(PATTERN.search(member))
        rows = self.rows(member)
        self.assertEqual(rows[0], {"debug": {"note": "kept"}})
        self.assertEqual(rows[1]["debug"]["api_key"], MARKER)
        self.assertIn("learning_v3.sqlite", manifest["credential_redactions"])
        self.assertFalse(manifest["exact_logical_restore"])
        self.assertEqual(before, self.learning.read_bytes())

    def test_remaining_deleted_remnants_still_force_compaction(self):
        with closing(sqlite3.connect(self.learning)) as db, db:
            db.execute("PRAGMA secure_delete=OFF")
            db.execute("CREATE TABLE disposable(value TEXT)")
            db.execute("INSERT INTO disposable VALUES(?)", (TOKEN * 800,))
            db.execute("DELETE FROM disposable")
        self.assertIsNotNone(PATTERN.search(self.learning.read_bytes()))
        stages, _, member = self.build()
        self.assertIn(("compact", "learning_v3.sqlite"), stages)
        self.assertIsNone(PATTERN.search(member))
        self.assertEqual(self.rows(member)[0], {"debug": {"note": "kept"}})

    def test_exporter_and_offline_verifier_share_learning_member_limit(self):
        import archive_restore_verify as restore
        self.assertEqual(export.MAX_EXPANDED_LEARNING_DB_BYTES, restore.MAX_EXTENDED_LEARNING_DB_BYTES)
        # The compressed envelope limit is unchanged.
        self.assertEqual(export.MAX_EXTENDED_ZIP_BYTES, 2 * 1024**3 - 454)


if __name__ == "__main__":
    unittest.main()
