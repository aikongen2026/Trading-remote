"""Tests for complete paper-only evidence exports, without network or real broker."""
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
import warnings
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from local_backup_export import make_archive, EvidenceArchiveError
from local_backup_export import EVIDENCE_FILES, OPTIONAL_EVIDENCE_FILES

INSTALLER = Path(__file__).resolve().parents[1] / 'scripts' / 'install-local-onedrive-backup.ps1'


class EvidenceBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {"ALPACA_PAPER": "true"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def create_data(self):
        for name in EVIDENCE_FILES:
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute("create table evidence (n integer)")
                db.execute("insert into evidence values (123)")

    def test_archives_entire_sqlite_history_and_excludes_credentials(self):
        self.create_data()
        (self.root / "control.json").write_text("do not archive me")
        (self.root / "saxo_sim_tokens.json").write_text("secret token")
        (self.root / "trade_plans.json").write_text("private")
        stream, sha, manifest = make_archive(self.root)
        try:
            body = stream.read()
            self.assertEqual(hashlib.sha256(body).hexdigest(), sha)
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                self.assertEqual(set(archive.namelist()), set(EVIDENCE_FILES) | {"manifest.json"})
                self.assertEqual(manifest["mode"], "PAPER")
                self.assertEqual(len(manifest["files"]), len(EVIDENCE_FILES))
                for item in manifest["files"]:
                    data = archive.read(item["name"])
                    self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])
                    self.assertEqual(len(data), item["bytes"])
                    with tempfile.TemporaryDirectory() as testdir:
                        copy = Path(testdir) / "verify.sqlite"
                        copy.write_bytes(data)
                        with closing(sqlite3.connect(copy)) as db, db:
                            self.assertEqual(db.execute("select n from evidence").fetchone()[0], 123)
                            self.assertEqual(db.execute("pragma integrity_check").fetchone()[0], "ok")
            self.assertNotIn(b"secret token", body)
            self.assertNotIn(b"do not archive me", body)
        finally:
            stream.close()
        for name in EVIDENCE_FILES:
            self.assertTrue((self.root / name).exists())

    def test_refuses_live_trading(self):
        self.create_data()
        with patch.dict(os.environ, {"ALPACA_PAPER": "false"}):
            with self.assertRaises(EvidenceArchiveError):
                make_archive(self.root)

    def test_optional_discovery_database_is_included_without_changing_required_sources(self):
        self.create_data()
        with closing(sqlite3.connect(self.root / 'market_discovery.sqlite')) as db, db:
            db.execute('CREATE TABLE shadow(horizon INTEGER,measured INTEGER)')
            db.execute('INSERT INTO shadow VALUES(900,3)')
        stream, _, manifest = make_archive(self.root)
        try:
            with zipfile.ZipFile(stream) as archive:
                self.assertIn('market_discovery.sqlite', archive.namelist())
                self.assertEqual(set(archive.namelist()), set(EVIDENCE_FILES) | {'market_discovery.sqlite', 'manifest.json'})
                self.assertTrue(any(row['name'] == 'market_discovery.sqlite' for row in manifest['files']))
        finally:
            stream.close()

    def test_missing_database_fails_without_partial_archive(self):
        with self.assertRaises(EvidenceArchiveError):
            make_archive(self.root)

    def test_installer_allowlist_matches_required_and_optional_export_contract(self):
        source = INSTALLER.read_text(encoding='utf-8')
        for variable, expected in [('required', EVIDENCE_FILES), ('optional', OPTIONAL_EVIDENCE_FILES)]:
            match = re.search(r'\$' + variable + r'\s*=\s*@\(([^)]*)\)', source)
            self.assertIsNotNone(match, variable + ' must be explicit in the installer validator')
            self.assertEqual(set(re.findall(r"'([^']+)'", match.group(1))), set(expected))

    def test_optional_discovery_database_still_rejects_credential_payloads(self):
        self.create_data()
        with closing(sqlite3.connect(self.root / 'market_discovery.sqlite')) as db, db:
            db.execute('CREATE TABLE test_payload(value TEXT)')
            db.execute('INSERT INTO test_payload VALUES(?)',
                       ('{"access_token":"synthetic_test_credential_1234567890"}',))
        with self.assertRaisesRegex(EvidenceArchiveError, 'EVIDENCE_CREDENTIAL_PATTERN_BLOCKED'):
            make_archive(self.root)


    def test_deleted_credential_bytes_are_removed_only_from_temporary_snapshot(self):
        """A safely compacted backup may not contain deleted token remnants."""
        from archive_safety import PATTERN
        self.create_data()
        original = self.root / EVIDENCE_FILES[0]
        marker = '{"refresh_token":"synthetic_deleted_test_token_1234567890"}'
        with closing(sqlite3.connect(original)) as db, db:
            db.execute("PRAGMA secure_delete=OFF")
            db.execute("CREATE TABLE disposable(value TEXT)")
            db.execute("INSERT INTO disposable VALUES(?)", (marker * 800,))
            db.execute("DELETE FROM disposable")
            db.execute("INSERT INTO disposable VALUES('keep_this_row')")
        raw_before = original.read_bytes()
        self.assertIsNotNone(PATTERN.search(raw_before))
        stream, _, manifest = make_archive(self.root)
        try:
            with zipfile.ZipFile(stream) as archive:
                exported = archive.read(EVIDENCE_FILES[0])
                self.assertIsNone(PATTERN.search(exported))
                with tempfile.TemporaryDirectory() as temp:
                    destination = Path(temp) / "restored.sqlite"
                    destination.write_bytes(exported)
                    with closing(sqlite3.connect(destination)) as db:
                        self.assertEqual(db.execute("SELECT value FROM disposable").fetchall(),
                                         [("keep_this_row",)])
                        self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            stream.close()
        self.assertEqual(raw_before, original.read_bytes())

    def test_progress_is_reported_and_snapshot_can_abort_without_source_changes(self):
        self.create_data()
        from local_backup_export import EvidenceArchiveError
        callbacks = []
        before = [(name, (self.root / name).stat().st_size) for name in EVIDENCE_FILES]
        stream, _digest, _manifest = make_archive(
            self.root, on_progress=lambda *args: callbacks.append(args))
        stream.close()
        self.assertIn("snapshot", [entry[0] for entry in callbacks])
        self.assertIn("archive_hash", [entry[0] for entry in callbacks])
        self.assertTrue(any(entry[0] == "completed" for entry in callbacks))
        with self.assertRaisesRegex(EvidenceArchiveError, "EVIDENCE_BUILD_TIMEOUT"):
            make_archive(self.root, max_seconds=0)
        self.assertEqual(before, [(name, (self.root / name).stat().st_size) for name in EVIDENCE_FILES])


class PowerShellInstallerArchiveTests(unittest.TestCase):
    """Execute the real validator, without setup/login/OneDrive side effects.

    The existing Windows CI job requires powershell.exe (Windows PowerShell 5.1).
    Local environments without PowerShell explicitly skip this execution suite.
    """

    @classmethod
    def setUpClass(cls):
        requested = os.environ.get('TRADINGBOT_TEST_POWERSHELL')
        cls.executable = shutil.which(requested) if requested else (shutil.which('pwsh') or shutil.which('powershell'))
        if not cls.executable:
            if requested:
                raise RuntimeError('Required PowerShell test runtime was not found: ' + requested)
            raise unittest.SkipTest('PowerShell is not installed; real validator execution runs in the Windows CI job')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(os.environ, {'ALPACA_PAPER': 'true'})
        self.env.start()
        self.runner = self.root / 'validate-archive.ps1'
        self.runner.write_text(r'''
param([string]$SourceScript, [string]$Archive, [string]$ExpectedSha,
      [switch]$WithoutFileHashCmdlet)
$ErrorActionPreference = 'Stop'
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($SourceScript, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count -gt 0) { throw 'Installer has a PowerShell syntax error.' }
$functions = @($ast.FindAll({ param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -eq 'Assert-Archive'
}, $true))
if ($functions.Count -ne 1) { throw 'Expected exactly one archive validator.' }
. ([scriptblock]::Create($functions[0].Extent.Text))
if ($WithoutFileHashCmdlet) {
    function Get-FileHash { throw 'Get-FileHash is unavailable in this synthetic host.' }
}
try {
    Assert-Archive -File $Archive -ExpectedSha $ExpectedSha
    Write-Output 'ARCHIVE_VALID'
    exit 0
} catch {
    Write-Output 'ARCHIVE_REJECTED'
    # This runner receives only synthetic fixtures. Keep the original failure
    # visible in CI instead of masking a runtime error as an expected rejection.
    Write-Output ('POWERSHELL_VERSION: ' + $PSVersionTable.PSVersion.ToString())
    Write-Output ('ARCHIVE_ERROR_TYPE: ' + $_.Exception.GetType().FullName)
    Write-Output ('ARCHIVE_ERROR_ID: ' + $_.FullyQualifiedErrorId)
    Write-Output ('ARCHIVE_ERROR_MESSAGE: ' + $_.Exception.Message)
    Write-Output ('ARCHIVE_ERROR_STACK: ' + $_.ScriptStackTrace)
    if ($_.Exception -is [System.Management.Automation.RuntimeException] -and
        $_.Exception.WasThrownFromThrowStatement) {
        exit 23
    }
    exit 24  # A broken validator must not make a negative fixture pass.
}
''', encoding='utf-8')
        for name in (*EVIDENCE_FILES, *OPTIONAL_EVIDENCE_FILES):
            with closing(sqlite3.connect(self.root / name)) as db, db:
                db.execute('CREATE TABLE evidence(value INTEGER)')
                db.execute('INSERT INTO evidence VALUES(123)')

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def archive(self, optional):
        if not optional:
            (self.root / 'market_discovery.sqlite').unlink(missing_ok=True)
        stream, sha, _ = make_archive(self.root)
        try:
            return stream.read(), sha
        finally:
            stream.close()

    def run_validator(self, body, expected=True, sha=None, *, without_file_hash_cmdlet=False):
        archive = self.root / 'fixture.zip'
        archive.write_bytes(body)
        command = [
            self.executable, '-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
            '-File', str(self.runner), '-SourceScript', str(INSTALLER), '-Archive', str(archive),
            '-ExpectedSha', sha or hashlib.sha256(body).hexdigest(),
        ]
        if without_file_hash_cmdlet:
            command.append('-WithoutFileHashCmdlet')
        result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(result.returncode, 0 if expected else 23, result.stdout + result.stderr)
        self.assertIn('ARCHIVE_VALID' if expected else 'ARCHIVE_REJECTED', result.stdout)

    @staticmethod
    def rewrite(body, mutate):
        with zipfile.ZipFile(io.BytesIO(body)) as source:
            entries = [(item.filename, source.read(item)) for item in source.infolist()]
        manifest = json.loads(next(value for name, value in entries if name == 'manifest.json'))
        entries = [(name, value) for name, value in entries if name != 'manifest.json']
        entries, manifest, extra_manifest = mutate(entries, manifest)
        output = io.BytesIO()
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore', message='Duplicate name:', category=UserWarning)
            with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                for name, value in entries:
                    archive.writestr(name, value)
                archive.writestr('manifest.json', json.dumps(manifest))
                if extra_manifest:
                    archive.writestr('manifest.json', json.dumps(manifest))
        return output.getvalue()

    def test_accepts_original_four_database_archive(self):
        body, sha = self.archive(optional=False)
        self.run_validator(body, sha=sha)

    def test_accepts_optional_discovery_database_archive(self):
        body, sha = self.archive(optional=True)
        self.run_validator(body, sha=sha)

    def test_accepts_archive_without_file_hash_cmdlet(self):
        body, sha = self.archive(optional=True)
        self.run_validator(body, sha=sha, without_file_hash_cmdlet=True)

    def test_rejects_extra_duplicate_missing_and_tampered_members(self):
        full, _ = self.archive(optional=True)
        original, _ = self.archive(optional=False)

        def duplicate_manifest_record(entries, manifest):
            manifest['files'][-1] = dict(manifest['files'][0])
            return entries, manifest, False

        def missing_required(entries, manifest):
            required = EVIDENCE_FILES[0]
            manifest['files'] = [item for item in manifest['files'] if item['name'] != required]
            return [(name, value) for name, value in entries if name != required], manifest, False

        def wrong_optional_hash(entries, manifest):
            manifest['files'][-1]['sha256'] = '0' * 64
            return entries, manifest, False

        def wrong_optional_size(entries, manifest):
            manifest['files'][-1]['bytes'] += 1
            return entries, manifest, False

        def orphan_manifest(entries, manifest):
            manifest['files'].append({'name': 'market_discovery.sqlite', 'bytes': 1, 'sha256': '0' * 64})
            return entries, manifest, False

        def traversal(entries, manifest):
            name, value = entries[0]
            return [('../' + name, value), *entries[1:]], manifest, False

        cases = {
            'duplicate_zip_database': (original, lambda e, m: ([*e, e[0]], m, False)),
            'duplicate_zip_manifest': (original, lambda e, m: (e, m, True)),
            'duplicate_manifest_record': (full, duplicate_manifest_record),
            'missing_required_replaced_by_optional': (full, missing_required),
            'credential_file': (original, lambda e, m: ([*e, ('saxo_sim_tokens.json', b'synthetic-only')], m, False)),
            'optional_without_manifest_record': (original, lambda e, m: ([*e, ('market_discovery.sqlite', b'synthetic-only')], m, False)),
            'manifest_record_without_optional': (original, orphan_manifest),
            'wrong_optional_database_hash': (full, wrong_optional_hash),
            'wrong_optional_database_size': (full, wrong_optional_size),
            'path_traversal': (original, traversal),
            'wrong_case_filename': (original, lambda e, m: ([(e[0][0].upper(), e[0][1]), *e[1:]], m, False)),
            'live_mode': (full, lambda e, m: (e, {**m, 'mode': 'LIVE'}, False)),
        }
        for name, (body, mutate) in cases.items():
            with self.subTest(case=name):
                self.run_validator(self.rewrite(body, mutate), expected=False)
        with self.subTest(case='wrong_download_hash'):
            self.run_validator(full, expected=False, sha='0' * 64)


if __name__ == "__main__":
    unittest.main()
