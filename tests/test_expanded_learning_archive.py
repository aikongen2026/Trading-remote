"""Bounded encrypted archive capacity regression, no live broker or network."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing, ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import archive_restore_verify as restore
import local_backup_export as export


class ExpandedLearningArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in export.EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("CREATE TABLE evidence(x BLOB)")
                db.execute("INSERT INTO evidence VALUES(?)", (b"fixture",))

    def enlarge(self, name):
        with closing(sqlite3.connect(self.root / name)) as db, db:
            db.execute("INSERT INTO evidence VALUES(zeroblob(65536))")
        size = (self.root / name).stat().st_size
        self.assertGreater(size, 32768)
        self.assertLess(size, 131072)
        return size

    @contextmanager
    def bounds(self, profile="EXPANDED_VERIFIED"):
        # Scale the raw-size boundaries down for real SQLite/ZIP regression.
        # The compressed envelope and existing runtime guards are unchanged.
        with ExitStack() as stack:
            stack.enter_context(patch.dict("os.environ", {"ALPACA_PAPER": "true"}))
            stack.enter_context(patch("resource_policy.disk_budget",
                                      return_value={"capacity_profile": profile}))
            stack.enter_context(patch.object(export, "MAX_EVIDENCE_DB_BYTES", 16384))
            stack.enter_context(patch.object(export, "MAX_EXPANDED_DB_BYTES", 32768))
            stack.enter_context(patch.object(export, "MAX_EXPANDED_LEARNING_DB_BYTES",
                                             131072, create=True))
            stack.enter_context(patch.object(restore, "MAX_DB", 32768))
            stack.enter_context(patch.object(restore, "MAX_EXTENDED_LEARNING_DB_BYTES",
                                             131072, create=True))
            yield

    def test_larger_learning_snapshot_round_trips_with_expanded_encrypted_profile(self):
        size = self.enlarge("learning_v3.sqlite")
        before = hashlib.sha256((self.root / "learning_v3.sqlite").read_bytes()).hexdigest()
        with self.bounds():
            stream, digest, manifest = export.make_archive(self.root, extended=True)
            try:
                body = stream.read()
            finally:
                stream.close()
            self.assertEqual(hashlib.sha256(body).hexdigest(), digest)
            self.assertEqual(manifest["format"], "tradingbot-paper-evidence-v2")
            self.assertFalse(manifest["retention_deletion_authorized"])
            self.assertEqual(next(r["bytes"] for r in manifest["files"]
                                  if r["name"] == "learning_v3.sqlite"), size)
            target = self.root / "restored.zip"
            target.write_bytes(body)
            result = restore.verify_evidence_zip(target)
            self.assertEqual(result["state"], "EVIDENCE_ZIP_VERIFIED")
            self.assertFalse(result["retention_deletion_authorized"])
            self.assertFalse(result["live_restore_performed"])
        self.assertEqual(hashlib.sha256((self.root / "learning_v3.sqlite").read_bytes()).hexdigest(), before)

    def test_larger_learning_snapshot_does_not_bypass_legacy_or_unverified_capacity(self):
        self.enlarge("learning_v3.sqlite")
        for profile, extended in (("EXPANDED_VERIFIED", False), ("LEGACY", True)):
            with self.subTest(profile=profile, extended=extended), self.bounds(profile):
                with self.assertRaisesRegex(export.EvidenceArchiveError, "EVIDENCE_DATABASE_TOO_LARGE"):
                    export.make_archive(self.root, extended=extended)

    def test_other_databases_keep_existing_raw_size_boundary(self):
        self.enlarge("runtime_audit.sqlite")
        with self.bounds():
            with self.assertRaisesRegex(export.EvidenceArchiveError, "EVIDENCE_DATABASE_TOO_LARGE"):
                export.make_archive(self.root, extended=True)

    def test_large_snapshot_reserves_space_for_disposable_compaction_copy(self):
        size = self.enlarge("learning_v3.sqlite")
        # One snapshot fits, but snapshot plus possible compaction does not.
        free = 64 * 1024**2 + size + 4096
        with self.bounds(), patch("local_backup_export.shutil.disk_usage",
                                  return_value=SimpleNamespace(free=free)):
            with self.assertRaisesRegex(export.EvidenceArchiveError, "EVIDENCE_SNAPSHOT_DISK_LOW"):
                export.make_archive(self.root, extended=True)

    def test_offline_verifier_rejects_large_nonlearning_or_legacy_member(self):
        for name, fmt in (("learning_v3.sqlite", "tradingbot-paper-evidence-v1"),
                          ("runtime_audit.sqlite", "tradingbot-paper-evidence-v2")):
            with self.subTest(name=name, fmt=fmt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                files = []
                path = root / "fixture.zip"
                with zipfile.ZipFile(path, "w") as archive:
                    for member in export.EVIDENCE_FILES:
                        data = b"x" * (65536 if member == name else 8192)
                        archive.writestr(member, data)
                        files.append({"name": member, "bytes": len(data),
                                      "sha256": hashlib.sha256(data).hexdigest()})
                    archive.writestr("manifest.json", json.dumps({
                        "format": fmt, "mode": "PAPER", "files": files,
                        "exact_logical_restore": True,
                        "retention_deletion_authorized": False,
                    }))
                with self.bounds():
                    with self.assertRaisesRegex(ValueError, "database_allowlist"):
                        restore.verify_evidence_zip(path)
