"""Signed manual analysis delivery uses the existing encrypted file-request channel."""
import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from archive_crypto import decrypt_file
from archive_relay import register, PATHS
from evidence_backup_jobs import BackupJobManager


class AnalysisRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        cls.public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("AI_ANALYSE.json", '{"fixture":true}')
        cls.payload = out.getvalue()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.job_id = "synthetic-report-job"
        self.state = {"id":self.job_id,"phase":"ready","days":7,"size_bytes":len(self.payload),
                      "sha256":hashlib.sha256(self.payload).hexdigest(),"elapsed_seconds":1,"paper":True}
        self.jobs = Mock()
        self.jobs.status.side_effect = lambda *args: dict(self.state)
        self.jobs.start.return_value = (dict(self.state),200)
        self.jobs.begin_download.side_effect = lambda job: ({**self.state,"handle":io.BytesIO(self.payload)},"")
        self.backup = BackupJobManager()
        self.root.joinpath("render_usage.json").write_text(json.dumps({"source":"render_api",
            "checked_at":datetime.now(timezone.utc).isoformat(),"used_gb":0.01,"cap_gb":5}))
        self.patch("analysis_jobs.ANALYSIS_JOBS",self.jobs)
        self.patch("evidence_backup_jobs.BACKUP_JOBS",self.backup)
        self.patch("archive_relay.authorized",side_effect=lambda header,events=None:
                   header=="Bearer dispatch" or (header=="Bearer schedule" and events is None))
        self.patch("trading_bot.load_cfg",return_value=SimpleNamespace(paper=True,trading_base="https://paper-api.alpaca.markets"))
        self.patch("memory_runtime.export_memory_status",return_value={"allowed":True})
        env=patch.dict("os.environ",{"ALPACA_PAPER":"true","TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY":self.public.decode()})
        env.start();self.addCleanup(env.stop)
        app=Flask(__name__);register(app,self.root);self.client=app.test_client()
        self.prefix="/api/archive-relay/report/"
        self.headers={"Authorization":"Bearer dispatch"}

    def patch(self,target,*args,**kw):
        p=patch(target,*args,**kw);p.start();self.addCleanup(p.stop)

    def start(self,days=7,headers=None):
        return self.client.post(self.prefix+"start",json={"days":days},headers=self.headers if headers is None else headers)

    def test_only_signed_manual_dispatch_may_access_report(self):
        for method,route in (("POST","start"),("GET","status"),("GET","download"),("POST","receipt")):
            self.assertIn(self.prefix+route,PATHS)
            for headers in ({},{"Authorization":"Bearer schedule"}):
                self.assertEqual(self.client.open(self.prefix+route,method=method,headers=headers).status_code,401)
        self.jobs.start.assert_not_called()

    def test_invalid_days_and_nonpaper_fail_before_build(self):
        for days in (True,0,31,"7"):
            self.assertEqual(self.start(days).status_code,400)
        with patch("trading_bot.load_cfg",return_value=SimpleNamespace(paper=False,trading_base="https://api.alpaca.markets")):
            self.assertEqual(self.start().status_code,403)
        self.jobs.start.assert_not_called()

    def test_encrypted_delivery_matches_source_and_accepts_only_exact_receipt(self):
        self.assertEqual(self.start().status_code,200)
        wrong=self.client.get(self.prefix+"download?job=wrong",headers=self.headers)
        self.assertEqual(wrong.status_code,409)
        response=self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers)
        self.assertEqual(response.status_code,200)
        cipher=response.get_data();response.close()
        self.assertEqual(len(cipher),len(self.payload)+454)
        self.assertTrue(cipher.startswith(b"TRBKENC1"))
        self.root.joinpath("private.pem").write_bytes(self.private)
        self.root.joinpath("encrypted.trbk").write_bytes(cipher)
        decrypt_file(self.root/"encrypted.trbk",self.root/"restored.zip",self.root/"private.pem")
        self.assertEqual(self.root.joinpath("restored.zip").read_bytes(),self.payload)
        from scripts.restore_encrypted_archive import verify_analysis_zip
        self.assertEqual(verify_analysis_zip(self.root/"restored.zip")["state"],"ANALYSIS_ZIP_VERIFIED")
        digest=hashlib.sha256(cipher).hexdigest()
        receipt={"job_id":self.job_id,"bytes":len(cipher),"sha256":digest,
                 "name":"Tradingbot_AI_ANALYSE_7d_20261208T210000Z_"+digest[:12]+".trbk",
                 "state":"UPLOAD_RESPONSE_CONFIRMED"}
        self.assertEqual(self.client.post(self.prefix+"receipt",json={**receipt,"bytes":len(cipher)+1},headers=self.headers).status_code,400)
        result=self.client.post(self.prefix+"receipt",json=receipt,headers=self.headers)
        self.assertEqual(result.status_code,200)
        self.assertFalse(result.get_json()["remote_readback_verified"])
        self.assertEqual(self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers).status_code,409)
        self.assertEqual(self.start().status_code,409)
        self.assertEqual(self.backup.sent_reserved_bytes,len(cipher))

    def test_partial_transfer_is_not_retried_automatically(self):
        self.assertEqual(self.start().status_code,200)
        r=self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers,buffered=False)
        self.assertEqual(r.status_code,200)
        r.close()
        self.assertEqual(self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers).status_code,409)
        self.assertEqual(self.start().status_code,409)
        self.assertGreater(self.backup.sent_reserved_bytes,0)

    def test_missing_key_and_unverified_ready_report_fail_closed(self):
        with patch.dict("os.environ",{"TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY":""}):
            self.assertEqual(self.start().status_code,429)
        self.jobs.start.assert_not_called()
        self.state["paper"]=False
        self.jobs.start.return_value=(dict(self.state),200)
        self.assertEqual(self.start().status_code,403)

    def test_budget_denial_does_not_download_or_consume_attempt(self):
        self.assertEqual(self.start().status_code,200)
        with patch.object(self.backup,"reserve_report_bytes",return_value="render_bandwidth_budget_low",create=True):
            r=self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers)
            self.assertEqual(r.status_code,429)
        self.assertEqual(self.backup.sent_reserved_bytes,0)
        r=self.client.get(self.prefix+"download?job="+self.job_id,headers=self.headers)
        self.assertEqual(r.status_code,200);r.get_data();r.close()


if __name__ == "__main__":
    unittest.main()
