"""Tests for optional offsite evidence backups. No real Graph credentials or calls."""
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests
import onedrive_backup
from onedrive_backup import OneDriveBackup, OneDriveBackupError


class FakeResponse:
    def __init__(self, status_code=200, payload=None, body=b""):
        self.status_code = status_code
        self.payload = payload or {}
        self.body = body
        self.headers = {}

    def json(self):
        return self.payload

    def iter_content(self, chunk_size=131072):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset:offset + chunk_size]

    def close(self):
        pass


class FakeGraphSession:
    def __init__(self, email="christian@straye.no"):
        self.files = {}
        self.email = email
        self.file_body_count = 0
        self.chunk_sizes = []
        self.upload_data = bytearray()
        self.upload_total = 0

    def request(self, method, url, headers=None, **kwargs):
        if url.endswith("/me?$select=mail,userPrincipalName"):
            return FakeResponse(payload={"mail": self.email, "userPrincipalName": self.email})
        if "/me/drive/root:/" in url:
            return FakeResponse(payload={"id": "folder-id", "folder": {"childCount": 0}})
        if method == "POST" and ":/createUploadSession" in url:
            return FakeResponse(payload={"uploadUrl": "https://sn3302.up.1drv.com/synthetic-session"})
        if method == "PUT" and "/content" in url:
            name = url.split(":/")[-1].removesuffix(":/content")
            data = kwargs.get("data")
            if hasattr(data, "read"):
                self.file_body_count += 1
                chunks = []
                while chunk := data.read(128 * 1024):
                    chunks.append(chunk)
                data = b"".join(chunks)  # A small fake remote; production never collects this list.
            file_id = f"file-{len(self.files)+1}"
            self.files[file_id] = data
            return FakeResponse(payload={"id": file_id, "size": len(data), "name": name})
        if method == "GET" and "/content" in url:
            file_id = url.split("/items/")[-1].split("/")[0]
            if file_id not in self.files:
                return FakeResponse(status_code=404)
            return FakeResponse(body=self.files[file_id])
        raise AssertionError((method, url))

    def put(self, url, data=None, headers=None, **kwargs):
        assert url == "https://sn3302.up.1drv.com/synthetic-session"
        self.chunk_sizes.append(len(data))
        self.upload_data.extend(data)
        self.upload_total = int(headers["Content-Range"].split("/")[-1])
        if len(self.upload_data) >= self.upload_total:
            file_id = f"file-{len(self.files)+1}"
            self.files[file_id] = bytes(self.upload_data)
            return FakeResponse(status_code=201, payload={"id":file_id, "size":self.upload_total})
        return FakeResponse(status_code=202, payload={
            "nextExpectedRanges": [f"{len(self.upload_data)}-"]})

    def post(self, url, data=None, **kwargs):
        return FakeResponse(payload={"access_token": "fake", "refresh_token": "R"*25})


class OneDriveBackupTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.env = patch.dict(os.environ, {
            "ONEDRIVE_CLIENT_ID": "test-id",
            "ONEDRIVE_CLIENT_SECRET": "test-secret",
            "ONEDRIVE_EXPECTED_EMAIL": "christian@straye.no",
            "ONEDRIVE_FOLDER": "AI/TR bots/Lagring",
        })
        self.env.start()
        self.session = FakeGraphSession()
        self.backup = OneDriveBackup(self.root, session=self.session)

    def tearDown(self):
        self.env.stop()
        self.dir.cleanup()

    def test_private_graph_app_registration_survives_restart(self):
        with patch.dict(os.environ, {"ONEDRIVE_CLIENT_ID": "", "ONEDRIVE_CLIENT_SECRET": ""}):
            app = OneDriveBackup(self.root, session=self.session)
            self.assertFalse(app.configured())
            client_id = "01234567-89ab-cdef-0123-456789abcdef"
            app.configure_app(client_id, "test-secret-value-01234567", "organizations")
            self.assertTrue(app.configured())
            self.assertTrue(app.app_config_path.is_file())
            data = json.loads(app.app_config_path.read_text(encoding="utf-8"))
            self.assertEqual(data["client_id"], client_id)
            self.assertEqual(data["client_secret"], "test-secret-value-01234567")
            self.assertEqual(app.app_config_path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("client_secret", app.status())
            after_restart = OneDriveBackup(self.root, session=self.session)
            self.assertTrue(after_restart.configured())
            self.assertNotIn("test-secret", json.dumps(after_restart.status()))
            with self.assertRaisesRegex(OneDriveBackupError, "CLIENT_ID_INVALID"):
                app.configure_app("invalid-id", "test-secret-value-01234567")
            with self.assertRaisesRegex(OneDriveBackupError, "CLIENT_SECRET_INVALID"):
                app.configure_app(client_id, "short")

    def test_failed_backup_records_attempt_and_preserves_originals(self):
        self.backup._store_refresh_token("R"*25)
        self.assertFalse(self.backup.backup_once())
        self.assertIsNotNone(self.backup.status()["last_attempt_utc"])
        self.assertEqual(self.backup.status()["last_error"], "EVIDENCE_DATABASES_MISSING")
        self.assertEqual(self.backup.status()["retry_after_failure_sec"],
                         onedrive_backup.FAILED_ATTEMPT_RETRY_SEC)

    def test_sqlite_snapshot_integrity(self):
        db = self.root / "learning_v3.sqlite"
        with sqlite3.connect(db) as conn:
            conn.execute("CREATE TABLE learn (x TEXT)")
            conn.execute("INSERT INTO learn VALUES ('history')")
        destination = self.root / "snapshot.gz"
        checksum, packed_hash, size = self.backup._snapshot_db(db, destination)
        compressed = destination.read_bytes()
        self.assertEqual(size, len(compressed))
        self.assertEqual(packed_hash, hashlib.sha256(compressed).hexdigest())
        raw = gzip.decompress(compressed)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), checksum)
        with tempfile.TemporaryDirectory() as dest:
            out = Path(dest) / "copy.sqlite"
            out.write_bytes(raw)
            with sqlite3.connect(out) as conn:
                self.assertEqual(conn.execute("SELECT x FROM learn").fetchone()[0], "history")
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def make_legacy_archive(self, payload="observation"):
        folder = self.root / "edge_snapshot_archives"
        folder.mkdir(exist_ok=True)
        line = json.dumps({"table": "events", "row": [1, "DECISION", payload]}).encode() + b"\n"
        digest = hashlib.sha256(line).hexdigest()
        packed = folder / ("snapshots-" + digest[:24] + ".jsonl.gz")
        packed.write_bytes(gzip.compress(line))
        Path(str(packed) + ".json").write_text(json.dumps({
            "format": "edge-observation-rows-v2",
            "sha256_uncompressed": digest, "rows": 1
        }), encoding="utf-8")
        return packed

    def test_legacy_archives_are_offloaded_and_deleted_only_after_cloud_verification(self):
        packed = self.make_legacy_archive()
        source_bytes = packed.read_bytes()
        count = self.backup._offload_legacy_archives("fake", "folder-id")
        self.assertEqual(count, 1)
        self.assertFalse(packed.exists())
        self.assertTrue(Path(str(packed) + ".json").exists())
        self.assertTrue(Path(str(packed) + ".offloaded.json").is_file())
        self.assertIn(source_bytes, self.session.files.values())
        self.assertEqual(self.backup.status()["archives_offloaded"], 1)

    def test_failed_cloud_verification_never_removes_legacy_archive(self):
        packed = self.make_legacy_archive()
        original = packed.read_bytes()
        with patch.object(self.backup, "_upload_verified",
                          side_effect=[None, OneDriveBackupError("REMOTE_CHECKSUM_MISMATCH")]):
            with self.assertRaisesRegex(OneDriveBackupError, "REMOTE_CHECKSUM_MISMATCH"):
                self.backup._offload_legacy_archives("fake", "folder-id")
        self.assertEqual(packed.read_bytes(), original)
        self.assertFalse(Path(str(packed) + ".offloaded.json").exists())

    def test_legacy_archive_with_credential_never_uploaded_or_deleted(self):
        packed = self.make_legacy_archive(payload="api_key:abcdefghijklmnopqrstuvwx")
        with self.assertRaisesRegex(OneDriveBackupError, "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED"):
            self.backup._offload_legacy_archives("fake", "folder-id")
        self.assertTrue(packed.is_file())
        self.assertFalse(self.session.files)

    def test_direct_graph_upload_respects_shared_render_bandwidth_cap(self):
        with patch.dict(os.environ, {"RENDER": "true"}):
            with self.assertRaisesRegex(OneDriveBackupError, "ONEDRIVE_METERING_UNAVAILABLE"):
                self.backup._upload_verified("fake", "folder-id", "sample.json",
                                              b"public", "application/json")
            self.assertEqual(self.session.files, {})
            usage = {"source": "render_api",
                     "checked_at": datetime.now(timezone.utc).isoformat(),
                     "cap_gb": 5.0, "used_gb": 1.0}
            (self.root / "render_usage.json").write_text(json.dumps(usage))
            self.backup._upload_verified("fake", "folder-id", "sample.json",
                                         b"public", "application/json")
            self.assertEqual(len(self.session.files), 1)
            usage["used_gb"] = 3.6
            (self.root / "render_usage.json").write_text(json.dumps(usage))
            with self.assertRaisesRegex(OneDriveBackupError, "ONEDRIVE_BANDWIDTH_RESERVE"):
                self.backup._upload_verified("fake", "folder-id", "again.json",
                                              b"public", "application/json")

    def test_large_graph_upload_uses_bounded_parts(self):
        payload = bytes(range(256)) * (32 * 1024)  # 8 MiB
        source = self.root / "archive.gz"
        source.write_bytes(payload)
        result = self.backup._upload_verified("fake", "folder-id",
                                              "archive.gz", source, "application/gzip")
        self.assertIn(result, self.session.files)
        self.assertEqual(self.session.files[result], payload)
        self.assertGreater(len(self.session.chunk_sizes), 1)
        self.assertTrue(all(0 < n <= onedrive_backup.GRAPH_CHUNK_BYTES
                            for n in self.session.chunk_sizes))

    def test_backup_uploads_only_allowlisted_evidence(self):
        import state_storage
        self.backup._store_refresh_token("R"*25)
        for name in state_storage.FILES:
            with sqlite3.connect(self.root / name) as db:
                db.execute("CREATE TABLE audit (x INTEGER)")
                db.execute("INSERT INTO audit VALUES (5)")
        for name in ("control.json", "saxo_sim_tokens.json", "trade_plans_v4.json"):
            (self.root / name).write_text("HIGHLY_SENSITIVE_DO_NOT_COPY", encoding="utf-8")
        self.assertTrue(self.backup.backup_once())
        all_uploaded = b"".join(self.session.files.values())
        self.assertNotIn(b"HIGHLY_SENSITIVE_DO_NOT_COPY", all_uploaded)
        self.assertEqual(len(self.session.files), len(state_storage.FILES) + 1)
        manifests = [v for v in self.session.files.values() if v.startswith(b"{")]
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0])
        self.assertEqual(manifest["mode"], "paper")
        self.assertEqual(set(x["source"] for x in manifest["files"]), set(state_storage.FILES))
        self.assertEqual(self.backup.status()["files_verified"], len(state_storage.FILES))
        self.assertEqual(self.session.file_body_count, len(state_storage.FILES))

    def test_snapshot_never_serializes_database_or_uses_unbounded_python_reads(self):
        db = self.root / "large.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE learn (x BLOB)")
            conn.executemany("INSERT INTO learn VALUES (?)", [(bytes(range(256)) * 1024,)] * 10)
        destination = self.root / "large.gz"
        original_connect, original_open = sqlite3.connect, Path.open
        reads = []
        class NoSerialize(sqlite3.Connection):
            def serialize(self, *args, **kwargs):
                raise AssertionError("No whole-database serialization")
        def disk_connection(path, *args, **kwargs):
            self.assertNotEqual(str(path), ":memory:")
            return original_connect(path, *args, **kwargs, factory=NoSerialize)
        class BoundedReader:
            def __init__(self, handle):
                self.handle = handle
            def read(inner, size=-1):
                self.assertGreater(size, 0)
                self.assertLessEqual(size, onedrive_backup.IO_CHUNK_BYTES)
                reads.append(size)
                return inner.handle.read(size)
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                self.handle.close()
            def __getattr__(self, name):
                return getattr(self.handle, name)
        def bounded_open(path, mode="r", *args, **kwargs):
            handle = original_open(path, mode, *args, **kwargs)
            return BoundedReader(handle) if mode == "rb" else handle
        with patch("onedrive_backup.sqlite3.connect", side_effect=disk_connection), patch.object(
                Path, "open", bounded_open), patch.object(Path, "read_bytes", side_effect=AssertionError("whole-file read")), patch(
                "onedrive_backup.gzip.compress", side_effect=AssertionError("whole-file compression")):
            raw_hash, gzip_hash, size = self.backup._snapshot_db(db, destination)
            remote = self.backup._upload_verified("fake", "folder-id", "large.gz", destination, "application/gzip")
        self.assertGreater(len(reads), 10)
        self.assertEqual(hashlib.sha256(gzip.decompress(self.session.files[remote])).hexdigest(), raw_hash)
        self.assertEqual(hashlib.sha256(self.session.files[remote]).hexdigest(), gzip_hash)
        self.assertEqual(len(self.session.files[remote]), size)

    def test_consistent_snapshot_includes_committed_wal_and_enforces_logical_size_cap(self):
        db = self.root / "wal.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            conn.execute("CREATE TABLE learn (x BLOB)")
            conn.execute("INSERT INTO learn VALUES (?)", (b"history" * 5000,))
            conn.commit()
            self.assertLess(db.stat().st_size, 8192)
            with patch("onedrive_backup.MAX_DB_BYTES", 8192):
                with self.assertRaisesRegex(OneDriveBackupError, "DATABASE_TOO_LARGE"):
                    self.backup._snapshot_db(db, self.root / "too-big.gz")
            self.assertFalse((self.root / "too-big.gz").exists())
            target = self.root / "wal.gz"
            self.backup._snapshot_db(db, target)
            restored = self.root / "restored.sqlite"
            with gzip.open(target, "rb") as packed:
                restored.write_bytes(packed.read())
            with closing(sqlite3.connect(restored)) as copy:
                self.assertEqual(copy.execute("SELECT length(x) FROM learn").fetchone()[0], 35000)
                self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_credential_or_storage_failure_cleans_only_temporary_snapshot_files(self):
        db = self.root / "private.sqlite"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE learn (x TEXT)")
            conn.execute("INSERT INTO learn VALUES (?)", ('api_key="synthetic_credential_123456789"',))
        destination = self.root / "private.gz"
        before = db.read_bytes()
        with self.assertRaisesRegex(OneDriveBackupError, "ARCHIVE_CREDENTIAL_PATTERN_BLOCKED"):
            self.backup._snapshot_db(db, destination)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob("onedrive-sqlite-*")))
        with patch("onedrive_backup.shutil.disk_usage", return_value=SimpleNamespace(free=16 * 1024 * 1024)):
            with self.assertRaisesRegex(OneDriveBackupError, "SNAPSHOT_WORKING_SPACE"):
                self.backup._snapshot_db(db, destination)
        self.assertEqual(db.read_bytes(), before)

    def test_compressed_cap_failure_removes_partial_output(self):
        db = self.root / "source.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE learn (x INTEGER)")
        destination = self.root / "source.gz"
        with patch("onedrive_backup.MAX_UPLOAD_BYTES", 10):
            with self.assertRaisesRegex(OneDriveBackupError, "BACKUP_TOO_LARGE"):
                self.backup._snapshot_db(db, destination)
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob("onedrive-sqlite-*")))

    def test_file_upload_rewinds_after_http_error_and_partial_network_failure(self):
        destination = self.root / "retry.gz"
        contents = b"synthetic-archive" * 20000
        destination.write_bytes(contents)
        normal = self.session.request
        attempts = []
        def unreliable(method, url, **kwargs):
            if method == "PUT":
                body = kwargs["data"]
                attempts.append(body.tell())
                if len(attempts) == 1:
                    body.read(19)
                    return FakeResponse(status_code=503)
                if len(attempts) == 2:
                    body.read(37)
                    raise requests.ConnectionError("synthetic private response")
            return normal(method, url, **kwargs)
        with patch.object(self.session, "request", side_effect=unreliable), patch("onedrive_backup.time.sleep"):
            remote = self.backup._upload_verified("fake", "folder-id", "retry.gz", destination, "application/gzip")
        self.assertEqual(attempts, [0, 0, 0])
        self.assertEqual(self.session.files[remote], contents)

    def test_remote_corruption_is_rejected_even_when_size_matches(self):
        destination = self.root / "source.gz"
        destination.write_bytes(b"original-archive")
        normal = self.session.request
        def corrupted(method, url, **kwargs):
            result = normal(method, url, **kwargs)
            if method == "GET" and "/content" in url:
                result.body = b"x" * len(result.body)
            return result
        with patch.object(self.session, "request", side_effect=corrupted):
            with self.assertRaisesRegex(OneDriveBackupError, "REMOTE_CHECKSUM_MISMATCH"):
                self.backup._upload_verified("fake", "folder-id", "source.gz", destination, "application/gzip")

    def test_manifest_verification_precedes_local_snapshot_pruning(self):
        import state_storage
        self.backup._store_refresh_token("R" * 25)
        folder = self.root / "evidence_snapshots"
        folder.mkdir()
        for name in state_storage.FILES:
            with closing(sqlite3.connect(self.root / name)) as db:
                db.execute("CREATE TABLE audit (x INTEGER)")
            for index in range(4):
                (folder / f"{name}.{index:04d}.gz").write_bytes(b"old local copy")
        normal = self.session.request
        def corrupt_manifest(method, url, **kwargs):
            result = normal(method, url, **kwargs)
            if method == "GET" and "/content" in url and result.body.startswith(b"{"):
                result.body = b"x" * len(result.body)
            return result
        with patch.object(self.session, "request", side_effect=corrupt_manifest):
            self.assertFalse(self.backup.backup_once())
        self.assertEqual(len(list(folder.glob("*.gz"))), len(state_storage.FILES) * 4)
        self.assertEqual(self.backup.status()["last_error"], "REMOTE_CHECKSUM_MISMATCH")
        self.assertTrue(self.backup.backup_once())
        self.assertEqual(len(list(folder.glob("*.gz"))), len(state_storage.FILES) * 2)

    def test_wrong_tenant_does_not_write(self):
        self.backup._store_refresh_token("R"*25)
        self.session.email = "other@example.com"
        self.assertFalse(self.backup.backup_once())
        self.assertFalse(self.session.files)
        self.assertEqual(self.backup.status()["last_error"], "WRONG_ONEDRIVE_ACCOUNT")

    def test_live_mode_never_exports_evidence(self):
        self.backup._store_refresh_token("R"*25)
        with patch.dict(os.environ, {"ALPACA_PAPER": "false"}):
            self.assertFalse(self.backup.backup_once())
        self.assertEqual(self.backup.status()["last_error"], "PAPER_ONLY_REQUIRED")
        self.assertEqual(self.session.files, {})

    def test_without_microsoft_credentials_stays_disabled(self):
        with patch.dict(os.environ, {"ONEDRIVE_CLIENT_ID": "", "ONEDRIVE_CLIENT_SECRET": ""}):
            safe = OneDriveBackup(self.root, session=self.session)
            self.assertFalse(safe.configured())
            self.assertFalse(safe.backup_once())

    def test_no_local_pruning_without_a_verified_remote_backup(self):
        folder = self.root / "evidence_snapshots"
        folder.mkdir()
        for index in range(4):
            (folder / f"learning_v3.sqlite.{index:04d}.gz").write_bytes(b"not-a-real-backup")
        self.backup._store_refresh_token("R"*25)
        self.assertFalse(self.backup.backup_once())
        self.assertEqual(len(list(folder.glob("*.gz"))), 4)


if __name__ == "__main__":
    unittest.main()
