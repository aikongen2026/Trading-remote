"""Credential-shaped news URL slugs ("sk-hynix-...") no longer block the archive.

They are redacted in the disposable copy only. A credential-shaped value in
any other table still blocks. Synthetic SQLite only.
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

SLUG = "https://example.test/news/sk-hynix-fail-to-get-dram-price-fixing-lawsuit-dismissed"


class NewsScrubTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in export.EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("CREATE TABLE evidence(x TEXT)")
                db.execute("INSERT INTO evidence VALUES('fixture')")
        self.edge = self.root / "alpaca_edge_v49.sqlite"
        with closing(sqlite3.connect(self.edge)) as db, db:
            db.execute("CREATE TABLE news(article_id TEXT PRIMARY KEY, headline TEXT, payload TEXT)")
            db.execute("INSERT INTO news VALUES('1', 'SK hynix loses bid', ?)",
                       (json.dumps({"url": SLUG, "headline": "SK hynix"}),))
            db.execute("INSERT INTO news VALUES('2', 'Plain story', '{}')")
        env = patch.dict(os.environ, {"ALPACA_PAPER": "true"})
        env.start()
        self.addCleanup(env.stop)

    def build(self):
        with redirect_stdout(StringIO()):
            stream, _, manifest = export.make_archive(self.root)
        try:
            with zipfile.ZipFile(stream) as archive:
                member = archive.read("alpaca_edge_v49.sqlite")
        finally:
            stream.close()
        return manifest, member

    def test_news_slug_is_redacted_in_copy_and_archive_succeeds(self):
        if "alpaca_edge_v49.sqlite" not in export.EVIDENCE_FILES + export.OPTIONAL_EVIDENCE_FILES:
            self.skipTest("edge database not archived")
        before = self.edge.read_bytes()
        manifest, member = self.build()
        self.assertIsNone(PATTERN.search(member))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "edge.sqlite"
            out.write_bytes(member)
            with closing(sqlite3.connect(out)) as db:
                payload = json.loads(db.execute("SELECT payload FROM news WHERE article_id='1'").fetchone()[0])
                self.assertIn(MARKER, payload["url"])
                self.assertEqual(db.execute("SELECT count(*) FROM news").fetchone()[0], 2)
        self.assertIn("alpaca_edge_v49.sqlite", manifest["credential_redactions"])
        self.assertFalse(manifest["exact_logical_restore"])
        self.assertEqual(before, self.edge.read_bytes())

    def test_credential_shape_outside_news_still_blocks(self):
        with closing(sqlite3.connect(self.edge)) as db, db:
            db.execute("CREATE TABLE other(v TEXT)")
            db.execute("INSERT INTO other VALUES('token sk-abcdefghijklmnopqrstuvwxyz123456')")
        with self.assertRaisesRegex(export.EvidenceArchiveError, "CREDENTIAL_PATTERN_BLOCKED"), \
                redirect_stdout(StringIO()):
            export.make_archive(self.root)


if __name__ == "__main__":
    unittest.main()
