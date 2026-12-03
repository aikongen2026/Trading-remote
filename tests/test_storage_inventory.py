import sqlite3
import tempfile
import unittest
from pathlib import Path
from storage_inventory import state_file_inventory, learning_sqlite_pages


class StorageInventoryTests(unittest.TestCase):
    def test_read_only_learning_db_pages_never_inspects_rows(self):
        with tempfile.TemporaryDirectory() as root:
            dbfile = Path(root) / "learning_v3.sqlite"
            with sqlite3.connect(dbfile) as db:
                db.execute("CREATE TABLE decisions(data TEXT)")
                db.execute("INSERT INTO decisions VALUES('private_test_value')")
            before = dbfile.read_bytes()
            result = learning_sqlite_pages(root)
            self.assertTrue(result["available"])
            self.assertTrue(result["read_only"])
            self.assertGreater(result["page_count"], 0)
            self.assertNotIn("private_test_value", str(result))
            self.assertEqual(before, dbfile.read_bytes())

    def test_read_only_inventory_excludes_secrets_and_caps_walk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "record.sqlite").write_bytes(b"x" * 16384)
            (root / "onedrive_tokens.json").write_text("secret-contents")
            archive = root / "edge_snapshot_archives"
            archive.mkdir()
            (archive / "snapshots-synthetic.jsonl.gz").write_bytes(b"z" * 512)
            nested = root / "nested"
            nested.mkdir()
            (nested / "more.sqlite").write_bytes(b"a" * 1024)
            before = sorted((p.relative_to(root).as_posix(), p.stat().st_size)
                            for p in root.rglob("*") if p.is_file())
            result = state_file_inventory(root)
            after = sorted((p.relative_to(root).as_posix(), p.stat().st_size)
                           for p in root.rglob("*") if p.is_file())
            self.assertEqual(before, after)
            self.assertTrue(result["read_only"])
            self.assertGreater(result["category_mb"]["databases"], 0)
            self.assertNotIn("token", str(result).lower())
            self.assertIn("record.sqlite", str(result))
            self.assertGreaterEqual(result["files_inspected"], 4)


if __name__ == "__main__":
    unittest.main()
