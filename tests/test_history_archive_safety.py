import tempfile
import unittest
import json
import sqlite3
import zipfile
from pathlib import Path
from local_backup_export import make_archive,EVIDENCE_FILES,EvidenceArchiveError
from archive_safety import PATTERN

class ArchiveSafetyTests(unittest.TestCase):
    def test_sanitize_only_temporary_known_context_and_mark_nonexact(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            for name in EVIDENCE_FILES:
                with sqlite3.connect(root/name) as db:
                    if name=='learning_v3.sqlite':
                        db.execute('CREATE TABLE decisions(id INTEGER PRIMARY KEY,price REAL,context_json TEXT)')
                        db.execute('INSERT INTO decisions VALUES(1,100,?)',(json.dumps({'access_token':'synthetic_test_credential_1234567890','strategy':'trend','value':42}),))
                    else:
                        db.execute('CREATE TABLE evidence(n INTEGER)')
            src=root/'learning_v3.sqlite'
            before=src.read_bytes()
            stream,_,manifest=make_archive(root)
            try:
                self.assertFalse(manifest['exact_logical_restore'])
                self.assertFalse(manifest['retention_deletion_authorized'])
                self.assertEqual(manifest['credential_redactions']['learning_v3.sqlite']['redacted_values'],1)
                with zipfile.ZipFile(stream) as z:
                    raw=z.read('learning_v3.sqlite')
                self.assertIsNone(PATTERN.search(raw))
                restored=root/'restored.sqlite';restored.write_bytes(raw)
                with sqlite3.connect(restored) as db:
                    row=db.execute('SELECT id,price,context_json FROM decisions').fetchone()
                self.assertEqual(row[:2],(1,100))
                self.assertEqual(json.loads(row[2])['value'],42)
                self.assertEqual(json.loads(row[2])['strategy'],'trend')
                self.assertEqual(src.read_bytes(),before)
            finally:stream.close()
