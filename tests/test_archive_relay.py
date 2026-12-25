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
    def test_encrypted_database_archive_offline_integrity_and_manifest(self):
        import sqlite3,zipfile
        from archive_restore_verify import verify_evidence_zip,REQUIRED
        from local_backup_export import make_archive
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        secret=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        with tempfile.TemporaryDirectory() as d,patch.dict('os.environ',{'ALPACA_PAPER':'true'}):
            root=Path(d);state=root/'state';state.mkdir()
            for name in REQUIRED:
                with sqlite3.connect(state/name) as db,db:
                    db.execute('CREATE TABLE evidence(x INTEGER)')
                    db.execute('INSERT INTO evidence VALUES(42)')
            stream,sha,_=make_archive(state,extended=True)
            enc=root/'encrypted'
            try:enc.write_bytes(b''.join(encrypt_stream(stream,sha,pub)))
            finally:stream.close()
            private=root/'private';private.write_bytes(secret)
            restored=root/'restored.zip'
            self.assertEqual(decrypt_file(enc,restored,private),sha)
            before=restored.read_bytes()
            result=verify_evidence_zip(restored)
            self.assertEqual(result['database_count'],len(REQUIRED))
            self.assertEqual(result['state'],'EVIDENCE_ZIP_VERIFIED')
            self.assertFalse(result['remote_readback_verified'])
            self.assertFalse(result['retention_deletion_authorized'])
            self.assertEqual(restored.read_bytes(),before)
            bad=root/'bad.zip'
            with zipfile.ZipFile(restored) as original,zipfile.ZipFile(bad,'w') as altered:
                for name in original.namelist():
                    payload=original.read(name)
                    if name=='manifest.json':
                        manifest=json.loads(payload)
                        manifest['files'][0]['sha256']='0'*64
                        payload=json.dumps(manifest).encode()
                    altered.writestr(name,payload)
            with self.assertRaisesRegex(ValueError,'member_hash'):
                verify_evidence_zip(bad)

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
    def test_extended_archive_includes_bot_state_files(self):
        import sqlite3,zipfile
        from local_backup_export import make_archive,EVIDENCE_FILES
        from archive_restore_verify import verify_evidence_zip
        names=('drawdown_guard.json','stock_trend_paper.json','crypto_trend_paper.json')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            for n in EVIDENCE_FILES:
                with sqlite3.connect(root/n) as db: db.execute('CREATE TABLE data(x INTEGER)')
            for n in names:(root/n).write_text('{"peak":1000.0}')
            with patch.dict('os.environ',{'ALPACA_PAPER':'true'}):
                stream,_,manifest=make_archive(root,extended=True)
                try:
                    self.assertTrue(manifest['exact_logical_restore'])
                    with zipfile.ZipFile(stream) as z:
                        for n in names:self.assertEqual(z.read(n),b'{"peak":1000.0}')
                    out=Path(d)/'e.zip';stream.seek(0);out.write_bytes(stream.read())
                    self.assertEqual(verify_evidence_zip(out)['supplemental_count'],3)
                finally:stream.close()
    def test_profile_isolation(self):
        m=BackupJobManager()
        m.job={'profile':'encrypted','phase':'ready','handle':io.BytesIO(b'private'),'completed_monotonic':__import__('time').monotonic()}
        self.assertEqual(m.status()['phase'],'idle')
        self.assertEqual(m.begin_download('.',profile='legacy')[1],'backup_not_ready')
        self.assertEqual(m.start('.',profile='legacy')[1],429)
        m._discard()


class UploadConfirmationTests(unittest.TestCase):
    def test_explicit_success_text(self):
        from scripts.automatic_onedrive_archive import SUCCESS_TEXT
        for text in ('Your files have been uploaded.', 'Successfully uploaded 1 file',
                     'Upload successful!', '1 file was successfully uploaded',
                     'Filene er lastet opp.', 'Opplastingen er fullført.'):
            with self.subTest(text=text): self.assertIsNotNone(SUCCESS_TEXT.fullmatch(text))
        for text in ('No files uploaded', 'Files not uploaded', 'Upload unsuccessful',
                     'Upload complete with errors', 'Waiting for upload to complete',
                     'Files will be uploaded', 'Your files have not been uploaded',
                     'All done!', 'Uploading files'):
            with self.subTest(text=text): self.assertIsNone(SUCCESS_TEXT.fullmatch(text))

    def test_matching_item_receipt(self):
        from scripts.automatic_onedrive_archive import completed_item
        name='fixture.trbk';size=151611974
        item={'id':'fixture-id','name':'Tradingbot_Archive_'+name,'size':size,'file':{}}
        self.assertTrue(completed_item(item,name,size))
        self.assertTrue(completed_item({'d':{'__metadata':{'type':'SP.File'},
            'Name':name,'Length':str(size),'UniqueId':'fixture-uuid'}},name,size))
        for body in ({**item,'size':size-1}, {**item,'name':'wrong.trbk'},
                     {**item,'id':''}, {**item,'error':{'code':'failed'}},
                     {**item,'nextExpectedRanges':['0-']}, {'status':'success'},
                     {'value':[item]}, {'d':{'Name':name,'Length':str(size),'UniqueId':'fixture-uuid'}}):
            self.assertFalse(completed_item(body,name,size))

    def test_http_200_alone_and_foreign_tenant_are_not_confirmation(self):
        from scripts.automatic_onedrive_archive import matching_write_response
        from types import SimpleNamespace
        host='fixture.sharepoint.com';name='fixture.trbk';size=151611974
        body=json.dumps({'id':'fixture-id','name':name,'size':size,'file':{}}).encode()
        def request(status=201,method='POST',url='https://fixture.sharepoint.com/_api/upload',payload=body):
            response=SimpleNamespace(status=status,url=url,headers={'content-type':'application/json'},
                                     body=lambda:payload)
            return SimpleNamespace(method=method,resource_type='xhr',response=lambda:response)
        self.assertTrue(matching_write_response(request(),host,name,size))
        for req in (request(status=202),request(method='GET'),request(url='https://other.sharepoint.com/_api/upload'),
                    request(status=200,payload=b'{"error":"failed"}'),request(payload=b'{"nextExpectedRanges":["0-"]}')):
            self.assertFalse(matching_write_response(req,host,name,size))

    def test_final_upload_session_reply_without_name_is_confirmation(self):
        from scripts.automatic_onedrive_archive import matching_write_response
        from types import SimpleNamespace
        host='fixture.sharepoint.com';name='fixture.trbk';size=513
        def request(payload,status=201,method='PUT',
                    url='https://fixture.sharepoint.com/_api/v2.0/drives/d/items/i/uploadSession/x'):
            url=url.replace('/uploadSession/x','/uploadSession')
            response=SimpleNamespace(status=status,url=url,headers={'content-type':'application/json'},
                                     body=lambda:json.dumps(payload).encode())
            return SimpleNamespace(method=method,resource_type='xhr',response=lambda:response,url=url)
        good={'@odata.context':'x','id':'item-id','size':size}
        self.assertTrue(matching_write_response(request(good),host,name,size))
        for req in (request({**good,'size':size+1}),request({**good,'id':''}),request(good,status=200),
                    request(good,method='POST'),request({**good,'nextExpectedRanges':['0-']}),
                    request(good,url='https://fixture.sharepoint.com/_api/v2.0/drives/d/other'),
                    request(good,url='https://other.sharepoint.com/_api/v2.0/drives/d/items/i/uploadSession/x')):
            self.assertFalse(matching_write_response(req,host,name,size))

    def test_last_chunk_is_confirmation_when_reply_body_is_unreadable(self):
        from scripts.automatic_onedrive_archive import matching_write_response
        from types import SimpleNamespace
        host='fixture.sharepoint.com';name='fixture.trbk';size=390151063
        url='https://fixture.sharepoint.com/_api/v2.0/drives/d/items/i/uploadSession'
        def unreadable():
            raise RuntimeError('body unavailable')
        def request(rng,status=201,method='PUT',target=url):
            response=SimpleNamespace(status=status,url=target,headers={'content-type':'application/json'},body=unreadable)
            return SimpleNamespace(method=method,resource_type='xhr',response=lambda:response,url=target,
                                   all_headers=lambda:{'content-range':rng})
        last='bytes 385875968-390151062/390151063'
        self.assertTrue(matching_write_response(request(last),host,name,size))
        for req in (request(last,status=202),request('bytes 0-327679/390151063'),
                    request('bytes 385875968-390151062/390151064'),request('garbage'),
                    request(last,method='POST'),request(last,target=url.replace('items','other')),
                    request(last,target=url.replace('fixture','other'))):
            self.assertFalse(matching_write_response(req,host,name,size))

    def test_visible_or_response_or_uncertain(self):
        from scripts.automatic_onedrive_archive import wait_for_completion
        from unittest.mock import MagicMock
        page=MagicMock()
        locator=page.get_by_text.return_value.filter.return_value
        locator.count.return_value=0
        self.assertEqual(wait_for_completion(page,lambda:False,0),'UPLOAD_UI_UNCERTAIN')
        self.assertEqual(wait_for_completion(page,lambda:True,0),'UPLOAD_RESPONSE_CONFIRMED')
        locator.count.return_value=1
        self.assertEqual(wait_for_completion(page,lambda:False,0),'UPLOAD_UI_CONFIRMED')
        page.get_by_text.return_value.filter.assert_called_with(visible=True)

    def test_push_probe_does_not_export_even_in_owner_window(self):
        from scripts import automatic_onedrive_archive as runner
        with patch.dict('os.environ',{'GITHUB_EVENT_NAME':'push','ONEDRIVE_REQUEST_URL':'synthetic'}), \
             patch.object(runner,'handshake',return_value={'owner_afterhours_window':True}), \
             patch.object(runner,'recovery_probe',return_value='UPLOAD_RESPONSE_CONFIRMED') as probe, \
             patch.object(runner,'call') as call:
            self.assertEqual(runner.main(),0)
            probe.assert_called_once_with('synthetic');call.assert_not_called()

    def test_response_receipt_cannot_authorize_deletion(self):
        from archive_relay import register,save_record,ATTEMPT,relay_status
        from flask import Flask
        with tempfile.TemporaryDirectory() as d,patch.dict('os.environ',{'ALPACA_PAPER':'true'}):
            root=Path(d);app=Flask(__name__);register(app,root)
            save_record(root,ATTEMPT,{'job_id':'fixture-job'})
            digest='a'*64
            body={'name':'Tradingbot_Evidence_20261204T000000Z_'+digest[:12]+'.trbk',
                  'sha256':digest,'bytes':151611974,'job_id':'fixture-job',
                  'state':'UPLOAD_RESPONSE_CONFIRMED'}
            with patch('archive_relay.authorized',return_value=True):
                self.assertEqual(app.test_client().post('/api/archive-relay/receipt',json=body).status_code,200)
                status=relay_status(root)
                self.assertEqual(status['last_transfer']['state'],'UPLOAD_RESPONSE_CONFIRMED')
                self.assertFalse(status['remote_readback_verified'])
                self.assertFalse(status['retention_deletion_authorized'])


class ArchiveSchedulingTests(unittest.TestCase):
    def test_existing_workflow_has_three_off_peak_safe_windows(self):
        from datetime import datetime, timedelta, timezone
        from zoneinfo import ZoneInfo
        from evidence_backup_jobs import _backup_conflicts_with_us_stock_session
        import re
        workflow = (Path(__file__).resolve().parents[1] /
                    ".github/workflows/automatic-onedrive-archive.yml").read_text()
        schedules = re.findall(r"^\s+- cron: '([0-9, ]+ \* \* \*)'$", workflow, re.M)
        slots = set()
        for schedule in schedules:
            minute, hours, *_ = schedule.split()
            for hour in hours.split(","):
                slots.add((int(hour), int(minute)))
        self.assertGreaterEqual(len(slots), 3)
        self.assertIn("group: tradingbot-encrypted-archive", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        with patch.dict("os.environ", {"RENDER": "true"}):
            for month, day in ((1, 12), (7, 13)):
                for hour, minute in slots:
                    start = datetime(2026, month, day, hour, minute, tzinfo=timezone.utc)
                    self.assertFalse(_backup_conflicts_with_us_stock_session(start))
                    self.assertFalse(_backup_conflicts_with_us_stock_session(start + timedelta(minutes=38)))
                    self.assertNotEqual(minute, 0)

    def test_session_deferral_is_not_a_successful_backup(self):
        from scripts import automatic_onedrive_archive as runner
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as d:
            summary = Path(d) / "summary"
            response = Mock(status_code=429)
            response.json.return_value = {"error": "backup_deferred_equity_session"}
            with patch.dict("os.environ", {"GITHUB_EVENT_NAME": "schedule",
                    "ONEDRIVE_REQUEST_URL": "synthetic",
                    "GITHUB_STEP_SUMMARY": str(summary)}), \
                 patch.object(runner, "handshake", return_value={"equity_session_blocked": True}), \
                 patch.object(runner, "call", return_value=response) as call, \
                 patch.object(runner, "upload") as upload, \
                 patch.object(runner, "offload_phase", return_value=0):
                self.assertNotEqual(runner.main(), 0)
                call.assert_called_once_with("POST", "start", json={})
                upload.assert_not_called()
                self.assertIn("DEFERRED", summary.read_text())
                self.assertIn("backup_deferred_equity_session", summary.read_text())

    def test_interval_skip_has_explicit_non_upload_summary(self):
        from scripts import automatic_onedrive_archive as runner
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as d:
            summary = Path(d) / "summary"
            response = Mock(status_code=429)
            response.json.return_value = {"error": "archive_interval"}
            with patch.dict("os.environ", {"GITHUB_EVENT_NAME": "schedule",
                    "ONEDRIVE_REQUEST_URL": "synthetic",
                    "GITHUB_STEP_SUMMARY": str(summary)}), \
                 patch.object(runner, "handshake", return_value={}), \
                 patch.object(runner, "call", return_value=response), \
                 patch.object(runner, "upload") as upload, \
                 patch.object(runner, "offload_phase", return_value=0):
                self.assertEqual(runner.main(), 0)
                upload.assert_not_called()
                self.assertIn("NO_NEW_UPLOAD", summary.read_text())
                self.assertIn("archive_interval", summary.read_text())


class ArchiveIntervalTest(unittest.TestCase):
    def test_one_full_copy_per_week(self):
        import archive_relay
        self.assertEqual(archive_relay.INTERVAL, 7 * 24 * 3600)
