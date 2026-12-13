"""Archive work area placement: large expanded snapshots must not depend on a
bounded container /tmp. Offline, synthetic SQLite only; no broker or network."""
import io
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing, ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import local_backup_export as export


class ArchiveWorkAreaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.mount = Path(self.temp.name)
        self.root = self.mount / "tradingbot"
        self.root.mkdir()
        for name in export.EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("CREATE TABLE evidence(x BLOB)")
                db.execute("INSERT INTO evidence VALUES(?)", (b"fixture",))
        self.area = self.mount / export.WORK_AREA_NAME

    @contextmanager
    def profile(self, name="EXPANDED_VERIFIED"):
        with ExitStack() as stack:
            stack.enter_context(patch.dict("os.environ", {"ALPACA_PAPER": "true"}))
            stack.enter_context(patch("resource_policy.disk_budget",
                                      return_value={"capacity_profile": name}))
            yield

    def build(self):
        seen = []
        def progress(stage, name, done, total):
            if stage == "snapshot" and name == "learning_v3.sqlite":
                seen.append(sorted(p.name for p in self.area.glob(export.WORK_PREFIX + "*"))
                            if self.area.exists() else None)
        out = io.StringIO()
        with redirect_stdout(out):
            stream, digest, manifest = export.make_archive(self.root, extended=True,
                                                           on_progress=progress)
        stream.close()
        return seen, out.getvalue()

    def test_expanded_profile_builds_in_persistent_area_beside_state_and_cleans_up(self):
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        with self.profile():
            seen, log = self.build()
        self.assertTrue(seen and seen[0], "snapshot must be built in the persistent work area")
        self.assertTrue(self.area.is_dir())
        self.assertEqual(list(self.area.iterdir()), [])
        # Source state files untouched and nothing added to the state inventory.
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)
        self.assertIn('"location": "persistent_work_area"', log)

    def test_legacy_or_unverified_profile_keeps_system_temp(self):
        with self.profile("LEGACY"):
            seen, log = self.build()
        self.assertFalse(self.area.exists())
        self.assertIn('"location": "system_temp"', log)

    def test_work_space_log_is_numeric_and_contains_no_paths(self):
        with self.profile():
            _, log = self.build()
        line = next(l for l in log.splitlines() if l.startswith("EVIDENCE_WORK_SPACE "))
        self.assertNotIn(str(self.mount), line)
        self.assertNotIn("/", line.split(" ", 1)[1])
        self.assertIn("system_temp_free_bytes", line)
        self.assertIn("work_free_bytes", line)

    def test_stale_cleanup_removes_only_abandoned_prefixed_work_folders(self):
        self.area.mkdir()
        old = self.area / (export.WORK_PREFIX + "old")
        fresh = self.area / (export.WORK_PREFIX + "fresh")
        other = self.area / "keep-me"
        for d in (old, fresh, other):
            d.mkdir()
            (d / "learning_v3.sqlite").write_bytes(b"x")
        stale = time.time() - export.STALE_WORK_SECONDS - 60
        os.utime(old, (stale, stale))
        os.utime(other, (stale, stale))
        self.assertEqual(export.remove_stale_work(self.area), 1)
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(other.exists())

    def test_persistent_area_keeps_physical_reserve_free(self):
        real = export.shutil.disk_usage
        def tight(path):
            usage = real(path)
            # Free space is just below what a snapshot plus the reserve needs.
            return SimpleNamespace(total=usage.total, used=usage.used,
                                   free=export.WORK_RESERVE_BYTES + 64 * 1024**2 + 1024)
        with self.profile(), patch.object(export.shutil, "disk_usage", side_effect=tight):
            with redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(export.EvidenceArchiveError,
                                            "EVIDENCE_SNAPSHOT_DISK_LOW"):
                    export.make_archive(self.root, extended=True)

    def test_non_expanded_limit_never_uses_persistent_area(self):
        with patch.object(export, "MAX_EXPANDED_DB_BYTES", 1):
            self.assertIsNone(export.archive_work_parent(self.root, 2))
        self.assertIsNone(export.archive_work_parent(self.root, export.MAX_EVIDENCE_DB_BYTES))


if __name__ == "__main__":
    unittest.main()
