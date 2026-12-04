import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from archive_relay import claims_allowed,authorized,REPO,REPO_ID,WORKFLOW
from archive_crypto import encrypt_stream,decrypt_file
from evidence_backup_jobs import BackupJobManager

class RelayTests(unittest.TestCase):
    def test_claim_scope(self):
        c={'repository':REPO,'repository_id':REPO_ID,'ref':'refs/heads/main','workflow_ref':WORKFLOW,
           'event_name':'schedule','runner_environment':'github-hosted','sub':'repo:'+REPO+':ref:refs/heads/main'}
        self.assertTrue(claims_allowed(c))
        for k in c:
            self.assertFalse(claims_allowed({**c,k:'wrong'}))
        self.assertFalse(authorized('Bearer invalid'))
        self.assertFalse(authorized(''))
    def test_stream_roundtrip_and_tamper(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        secret=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        data=b'synthetic only'*10000;digest=hashlib.sha256(data).hexdigest()
        encrypted=b''.join(encrypt_stream(io.BytesIO(data),digest,pub))
        self.assertEqual(len(encrypted),len(data)+454)
        self.assertNotIn(data,encrypted)
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);k=root/'key';k.write_bytes(secret);enc=root/'enc';enc.write_bytes(encrypted)
            out=root/'out';self.assertEqual(decrypt_file(enc,out,k),digest);self.assertEqual(out.read_bytes(),data)
            enc.write_bytes(encrypted[:-1]+bytes([encrypted[-1]^1]))
            with self.assertRaises(Exception):decrypt_file(enc,root/'bad',k)
            self.assertFalse((root/'bad').exists())
    def test_profile_isolation(self):
        m=BackupJobManager()
        m.job={'profile':'encrypted','phase':'ready','handle':io.BytesIO(b'private'),'completed_monotonic':__import__('time').monotonic()}
        self.assertEqual(m.status()['phase'],'idle')
        self.assertEqual(m.begin_download('.',profile='legacy')[1],'backup_not_ready')
        self.assertEqual(m.start('.',profile='legacy')[1],429)
        m._discard()
