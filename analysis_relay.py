"""Manually requested, encrypted report delivery over the existing OIDC relay.

This is the same read-only AnalysisJobs report as the dashboard, not a full
database backup or a new trading worker. No new credentials or upload secret.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from pathlib import Path

from flask import request, jsonify, Response
from werkzeug.wsgi import ClosingIterator

import archive_relay as relay
from archive_crypto import configured_public_key, encrypt_stream

ATTEMPT = "analysis_relay_attempt.json"
RECEIPT = "analysis_relay_receipt.json"
MAX_ENVELOPE = 2*1024**3
ENVELOPE_OVERHEAD = 454
PREFIX = "/api/archive-relay/report/"
CONFIRMATIONS = ("UPLOAD_UI_CONFIRMED", "UPLOAD_RESPONSE_CONFIRMED", "UPLOAD_UI_UNCERTAIN")


def paper_config_ok():
    try:
        from trading_bot import load_cfg
        cfg = load_cfg()
        return (os.getenv("ALPACA_PAPER","").strip().lower() in ("true","1","yes","on")
                and cfg.paper is True and str(cfg.trading_base).rstrip("/") == "https://paper-api.alpaca.markets")
    except Exception:
        return False


def register_analysis_relay(app, state_dir):
    from analysis_jobs import ANALYSIS_JOBS as manager
    from evidence_backup_jobs import BACKUP_JOBS as backup
    from memory_runtime import export_memory_status
    root = Path(state_dir)
    lock = threading.RLock()

    def reply(data, code=200):
        r=jsonify(data);r.status_code=code
        r.headers["Cache-Control"]="no-store, private"
        return r

    def guard():
        if not relay.authorized(request.headers.get("Authorization",""),events=("workflow_dispatch",)):
            return reply({"error":"relay_identity_required"},401)
        if not paper_config_ok():
            return reply({"error":"paper_only_required"},403)
        return None

    def attempt():
        record=relay.read_record(root,ATTEMPT)
        if not isinstance(record,dict) or ((root/ATTEMPT).exists() and
                (not record.get("job_id") or record.get("state") not in
                 ("STARTED","TRANSFERRING","STREAMED","TRANSFER_UNCERTAIN",*CONFIRMATIONS))):
            raise ValueError("report_transfer_state_unavailable")
        return record

    def status_fields(data):
        return {k:data.get(k) for k in ("id","days","phase","size_bytes","stage","rows_processed","elapsed_seconds","error")}

    def key():
        try:
            return configured_public_key()
        except (ValueError,TypeError):
            return None

    @app.post(PREFIX+"start")
    def report_relay_start():
        blocked=guard()
        if blocked is not None:return blocked
        if request.content_length is None or not 0<request.content_length<=1024:
            return reply({"error":"report_request_invalid"},400)
        body=request.get_json(silent=True)
        days=body.get("days") if isinstance(body,dict) else None
        if type(days) is not int or not 1<=days<=30 or set(body)!={"days"}:
            return reply({"error":"days_must_be_1_to_30"},400)
        if key() is None:return reply({"error":"owner_recovery_key_not_configured"},429)
        with lock:
            try:
                prior=attempt()
            except ValueError:
                return reply({"error":"report_transfer_state_unavailable"},409)
            current=manager.status()
            if current.get("id") and prior.get("job_id")==current.get("id") and prior.get("state")!="STARTED":
                return reply({"error":"report_transfer_already_attempted"},409)
            if current.get("phase")=="downloading":
                return reply({"error":"report_download_in_progress"},409)
            from control_server import BOT_VERSION
            state,code=manager.start(days,root,BOT_VERSION)
            if code in (200,202) and state.get("phase") in ("building","ready"):
                if state.get("phase")=="ready" and state.get("paper") is not True:
                    return reply({"error":"report_paper_unverified"},403)
                relay.save_record(root,ATTEMPT,{"job_id":state["id"],"days":days,"state":"STARTED","at":time.time()})
            return reply(status_fields(state),code)

    @app.get(PREFIX+"status")
    def report_relay_status():
        blocked=guard()
        if blocked is not None:return blocked
        if request.method!="GET":return reply({"error":"method"},405)
        with lock:
            try:
                prior=attempt()
            except ValueError:
                return reply({"error":"report_transfer_state_unavailable"},409)
            job=request.args.get("job")
            if not job or job!=prior.get("job_id"):
                return reply({"error":"report_job_mismatch"},409)
            return reply(status_fields(manager.status(job)))

    @app.get(PREFIX+"download")
    def report_relay_download():
        blocked=guard()
        if blocked is not None:return blocked
        if request.method!="GET":return reply({"error":"method"},405)
        public=key()
        if public is None:return reply({"error":"owner_recovery_key_not_configured"},429)
        with lock:
            try:
                prior=attempt()
            except ValueError:
                return reply({"error":"report_transfer_state_unavailable"},409)
            job_id=request.args.get("job")
            if not job_id or job_id!=prior.get("job_id") or prior.get("state")!="STARTED":
                return reply({"error":"report_job_mismatch_or_attempted"},409)
            state=manager.status(job_id)
            if state.get("id")!=job_id or state.get("phase")!="ready":
                return reply({"error":"report_not_ready"},409)
            if state.get("paper") is not True:return reply({"error":"report_paper_unverified"},403)
            size=state.get("size_bytes")
            if type(size) is not int or not 0<size<=MAX_ENVELOPE-ENVELOPE_OVERHEAD:
                return reply({"error":"report_size_invalid"},400)
            try:
                memory=export_memory_status(reserve_mb=64)
            except Exception:
                return reply({"error":"report_memory_unavailable"},503)
            if not memory.get("allowed"):
                return reply({"error":"report_memory_pressure"},429)
            job,error=manager.begin_download(job_id)
            if error:return reply({"error":"report_download_unavailable"},409)
            handle=job["handle"]
            try:
                error=backup.reserve_report_bytes(root,size+ENVELOPE_OVERHEAD)
                if error:
                    manager.finish_download(job_id,handle)
                    return reply({"error":error},429)
                record={**prior,"state":"TRANSFERRING","at":time.time()}
                relay.save_record(root,ATTEMPT,record)
            except Exception:
                manager.finish_download(job_id,handle)
                return reply({"error":"report_transfer_state_unavailable"},503)

        digest=hashlib.sha256()
        sent=0
        completed=False
        closed=False

        def finish():
            nonlocal closed
            with lock:
                if closed:return
                closed=True
                try:
                    final={**record,"state":"STREAMED" if completed else "TRANSFER_UNCERTAIN",
                           "bytes":sent,"sha256":digest.hexdigest(),"at":time.time()}
                    relay.save_record(root,ATTEMPT,final)
                finally:
                    manager.finish_download(job_id,handle)

        def stream():
            nonlocal sent,completed
            inner=encrypt_stream(handle,job["sha256"],public)
            last=0.0
            try:
                for chunk in inner:
                    now=time.monotonic()
                    if now-last>=3:
                        last=now
                        if not export_memory_status(reserve_mb=64).get("allowed"):
                            raise RuntimeError("report_memory_pressure")
                    sent+=len(chunk)
                    digest.update(chunk)
                    yield chunk
                completed=sent==size+ENVELOPE_OVERHEAD
                if not completed:raise ValueError("incomplete_envelope")
            finally:
                inner.close()
                finish()

        response=Response(stream(),mimetype="application/octet-stream",direct_passthrough=True)
        response.content_length=size+ENVELOPE_OVERHEAD
        response.headers["Cache-Control"]="no-store, private"
        response.headers["X-Content-Type-Options"]="nosniff"
        response.response=ClosingIterator(response.response,finish)
        return response

    @app.post(PREFIX+"receipt")
    def report_relay_receipt():
        blocked=guard()
        if blocked is not None:return blocked
        if request.content_length is None or not 0<request.content_length<=4096:
            return reply({"error":"receipt_size"},400)
        body=request.get_json(silent=True)
        if not isinstance(body,dict):return reply({"error":"receipt_invalid"},400)
        with lock:
            try:
                prior=attempt()
            except ValueError:
                return reply({"error":"report_transfer_state_unavailable"},409)
            name,digest,size,job_id,state=(body.get(k) for k in ("name","sha256","bytes","job_id","state"))
            days=prior.get("days")
            if (prior.get("state")!="STREAMED" or job_id!=prior.get("job_id")
                or type(days) is not int or not 1<=days<=30
                or not isinstance(digest,str) or not re.fullmatch("[a-f0-9]{64}",digest)
                or digest!=prior.get("sha256") or type(size) is not int or size!=prior.get("bytes")
                or not isinstance(name,str) or not re.fullmatch(
                    r"Tradingbot_AI_ANALYSE_"+str(days)+r"d_\d{8}T\d{6}Z_"+digest[:12]+r"\.trbk",name)
                or state not in CONFIRMATIONS):
                return reply({"error":"receipt_invalid"},400)
            final={**prior,"name":name,"state":state,"at":time.time(),
                   "remote_readback_verified":False,"retention_deletion_authorized":False}
            # Store the receipt, then consume the one-time transfer attempt.
            relay.save_record(root,RECEIPT,final)
            relay.save_record(root,ATTEMPT,final)
            return reply({"ok":True,"remote_readback_verified":False,"retention_deletion_authorized":False})
