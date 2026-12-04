import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from archive_relay import claims_allowed,authorized,REPO,REPO_ID,WORKFLOW,OWNER_ID,IMMUTABLE_SUB,LEGACY_SUB
from archive_crypto import encrypt_stream,decrypt_file
from evidence_backup_jobs import BackupJobManager

class RelayTests(unittest.TestCase):
    def test_no_unverified_bundled_recovery_key(self):
        from archive_crypto import configured_public_key
        with patch.dict('os.environ',{'TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY':''}):
            with self.assertRaises(ValueError): configured_public_key()
    def test_owner_encrypted_key_generation_and_recovery(self):
        from scripts.create_archive_recovery_key import create
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);password=b'synthetic password fixture only'
            pub=create(root,password)
            private=root/'archive-recovery-private.pem'
            self.assertIn(b'ENCRYPTED PRIVATE KEY',private.read_bytes())
            self.assertIn(b'BEGIN PUBLIC KEY',pub.read_bytes())
            data=b'fixture only';digest=hashlib.sha256(data).hexdigest()
            enc=root/'archive';enc.write_bytes(b''.join(encrypt_stream(io.BytesIO(data),digest,pub.read_bytes())))
            with self.assertRaises(ValueError):decrypt_file(enc,root/'bad',private,password=b'wrong')
            self.assertFalse((root/'bad').exists())
            self.assertEqual(decrypt_file(enc,root/'restored',private,password=password),digest)
            self.assertEqual((root/'restored').read_bytes(),data)
            with self.assertRaises(FileExistsError):create(root,password)
    def test_claim_scope(self):
        c={'repository':REPO,'repository_id':REPO_ID,'repository_owner_id':OWNER_ID,'ref':'refs/heads/main','workflow_ref':WORKFLOW,
           'event_name':'schedule','runner_environment':'github-hosted','sub':IMMUTABLE_SUB}
        self.assertTrue(claims_allowed(c))
        self.assertTrue(claims_allowed({**c,'sub':LEGACY_SUB}))
        for k in c:
            self.assertFalse(claims_allowed({**c,k:'wrong'}))
        self.assertFalse(authorized('Bearer invalid'))
        self.assertFalse(authorized(''))
    def test_authenticated_small_probe_without_backup_or_private_history(self):
        from flask import Flask
        from archive_relay import register,PROBE_BYTES
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        secret=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        with tempfile.TemporaryDirectory() as d,patch.dict('os.environ',{'ALPACA_PAPER':'true','TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY':pub.decode()}):
            root=Path(d);app=Flask(__name__);register(app,root);client=app.test_client()
            self.assertEqual(client.get('/api/archive-relay/status?recovery_probe=1').status_code,401)
            with patch('archive_relay.authorized',return_value=True),patch('evidence_backup_jobs.BACKUP_JOBS.start') as start:
                status=client.get('/api/archive-relay/status').get_json()
                self.assertEqual(status['protocol'],2);self.assertTrue(status['recovery_key_ready'])
                res=client.get('/api/archive-relay/status?recovery_probe=1')
                self.assertEqual(res.status_code,200);self.assertEqual(len(res.data),len(PROBE_BYTES)+454)
                self.assertEqual(list(root.iterdir()),[]);start.assert_not_called()
                p=root/'enc';p.write_bytes(res.data);k=root/'key';k.write_bytes(secret)
                out=root/'out';decrypt_file(p,out,k);self.assertEqual(out.read_bytes(),PROBE_BYTES)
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
    def test_signed_oidc_and_wrong_audience_or_claims(self):
        import jwt,time
        from cryptography.hazmat.primitives.asymmetric import rsa
        from types import SimpleNamespace
        from archive_relay import AUDIENCE,ISSUER
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        now=int(time.time())
        c={'repository':REPO,'repository_id':REPO_ID,'repository_owner_id':OWNER_ID,'ref':'refs/heads/main','workflow_ref':WORKFLOW,
           'event_name':'schedule','runner_environment':'github-hosted','sub':IMMUTABLE_SUB,
           'iss':ISSUER,'aud':AUDIENCE,'iat':now,'nbf':now,'exp':now+300}
        def token(claims): return 'Bearer '+jwt.encode(claims,key,algorithm='RS256',headers={'kid':'test'})
        with patch('archive_relay.signing_key',return_value=SimpleNamespace(key=key.public_key())):
            self.assertTrue(authorized(token(c)))
            self.assertFalse(authorized(token(c),events=('workflow_dispatch','push')))
            self.assertTrue(authorized(token({**c,'event_name':'workflow_dispatch'}),events=('workflow_dispatch','push')))
            self.assertFalse(authorized(token({**c,'event_name':'pull_request'}),events=('workflow_dispatch','push')))
            self.assertFalse(authorized(token({**c,'aud':'wrong'})))
            self.assertFalse(authorized(token({**c,'exp':now-60})))
            self.assertFalse(authorized(token({**c,'event_name':'pull_request'})))
    def test_extended_archive_keeps_legacy_contract_and_omits_blocked(self):
        import sqlite3,zipfile
        from local_backup_export import make_archive,EVIDENCE_FILES
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for n in EVIDENCE_FILES:
                with sqlite3.connect(root/n) as db: db.execute('CREATE TABLE data(x INTEGER)')
            (root/'trading_ai_models_v6.json').write_text('{"models":4}')
            (root/'trading_ai_prospective.json').write_text('{"access_token":"synthetic_fixture_123456789"}')
            with patch.dict('os.environ',{'ALPACA_PAPER':'true'}):
                stream,_,manifest=make_archive(root,extended=True)
                try:
                    self.assertEqual(manifest['format'],'tradingbot-paper-evidence-v2')
                    self.assertFalse(manifest['exact_logical_restore'])
                    self.assertFalse(manifest['retention_deletion_authorized'])
                    self.assertEqual(manifest['supplemental_files'][0]['name'],'trading_ai_models_v6.json')
                    with zipfile.ZipFile(stream) as z:
                        self.assertNotIn('trading_ai_prospective.json',z.namelist())
                        self.assertEqual(z.read('trading_ai_models_v6.json'),b'{"models":4}')
                finally:stream.close()
    def test_profile_isolation(self):
        m=BackupJobManager()
        m.job={'profile':'encrypted','phase':'ready','handle':io.BytesIO(b'private'),'completed_monotonic':__import__('time').monotonic()}
        self.assertEqual(m.status()['phase'],'idle')
        self.assertEqual(m.begin_download('.',profile='legacy')[1],'backup_not_ready')
        self.assertEqual(m.start('.',profile='legacy')[1],429)
        m._discard()
