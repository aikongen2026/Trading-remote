"""GitHub OIDC authenticated, encrypted-only, read-only archive relay."""
import functools
import hashlib
import io
import json
import re
import time
import threading
from pathlib import Path

ISSUER='https://token.actions.githubusercontent.com'
AUDIENCE='tradingbot-paper-archive-v1'
REPO='aikongen2026/Trading-remote'
REPO_ID='1404567251'
OWNER_ID='289039130'
IMMUTABLE_SUB='repo:aikongen2026@'+OWNER_ID+'/Trading-remote@'+REPO_ID+':ref:refs/heads/main'
LEGACY_SUB='repo:'+REPO+':ref:refs/heads/main'
PROBE_BYTES=b'Tradingbot recovery probe v1. No trading or personal data.\n'
WORKFLOW=REPO+'/.github/workflows/automatic-onedrive-archive.yml@refs/heads/main'
PATHS=frozenset('/api/archive-relay/'+p for p in ('start','status','download','receipt',
                                                   'offload-next','offload-download','offload-receipt','offload-verified'))
RECEIPT='archive_relay_receipt.json'
ATTEMPT='archive_relay_attempt.json'
PROFILE='encrypted'
INTERVAL=7*24*3600  # one full copy per week (traffic budget, decided 25.12.2026)
_KEY_LOCK=threading.Lock()
_KEY_CACHE={}
_KEY_REFRESH_AFTER=0.0

@functools.lru_cache(maxsize=1)
def jwks():
    import jwt
    return jwt.PyJWKClient(ISSUER+'/.well-known/jwks',cache_keys=True,max_cached_keys=4,timeout=5)

def claims_allowed(claims):
    return (claims.get('repository')==REPO and str(claims.get('repository_id'))==REPO_ID
            and str(claims.get('repository_owner_id'))==OWNER_ID
            and claims.get('ref')=='refs/heads/main' and claims.get('workflow_ref')==WORKFLOW
            and claims.get('event_name') in ('schedule','workflow_dispatch','push')
            and claims.get('runner_environment')=='github-hosted'
            and claims.get('sub') in (IMMUTABLE_SUB,LEGACY_SUB))

def signing_key(kid):
    # Never force-refresh a public JWKS endpoint on arbitrary unknown kid values.
    global _KEY_CACHE,_KEY_REFRESH_AFTER
    with _KEY_LOCK:
        if time.monotonic()>=_KEY_REFRESH_AFTER:
            _KEY_REFRESH_AFTER=time.monotonic()+300
            _KEY_CACHE={}
            _KEY_CACHE={k.key_id:k for k in jwks().get_signing_keys()}
        return _KEY_CACHE.get(kid)

def authorized(header, *, events=None):
    if not isinstance(header,str) or not header.startswith('Bearer ') or len(header)>12000:
        return False
    try:
        import jwt
        token=header[7:]
        h=jwt.get_unverified_header(token)
        if h.get('alg')!='RS256' or not isinstance(h.get('kid'),str) or len(h['kid'])>200: return False
        # This untrusted precheck is only a cheap rejection. Signature, issuer,
        # audience, expiry and all claims are verified independently below.
        preview=jwt.decode(token,options={'verify_signature':False})
        if not claims_allowed(preview): return False
        key=signing_key(h['kid'])
        if key is None: return False
        claims=jwt.decode(token,key.key,algorithms=['RS256'],audience=AUDIENCE,issuer=ISSUER,
                          options={'require':['exp','iat','nbf','sub','iss','aud']},leeway=15)
        return claims_allowed(claims) and (events is None or claims.get('event_name') in events)
    except Exception:
        return False

def read_record(root,name):
    try:
        with (Path(root)/name).open('rb') as f:
            raw=f.read(8193)
        return json.loads(raw) if len(raw)<=8192 else {}
    except (OSError,ValueError): return {}

def save_record(root,name,data):
    p=Path(root)/name;tmp=p.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(data,sort_keys=True,separators=(',',':')),encoding='utf-8')
        tmp.replace(p)
    finally: tmp.unlink(missing_ok=True)

def relay_status(root):
    return {'last_transfer':read_record(root,RECEIPT),
            'last_attempt':read_record(root,ATTEMPT),
            'remote_readback_verified':False,'retention_deletion_authorized':False,
            'transport':'GITHUB_OIDC_ENCRYPTED_ONEDRIVE'}

def register(app,state_dir):
    from flask import request,jsonify,Response
    from evidence_backup_jobs import BACKUP_JOBS
    from archive_crypto import encrypt_stream
    from werkzeug.wsgi import ClosingIterator
    root=Path(state_dir)

    def paper():
        import os
        return os.getenv('ALPACA_PAPER','true').strip().lower() in ('true','1','yes','on')

    def reply(data,code=200):
        res=jsonify(data);res.status_code=code
        res.headers['Cache-Control']='no-store, private'
        return res

    def guard():
        if not authorized(request.headers.get('Authorization','')):
            return reply({'error':'relay_identity_required'},401)
        if not paper(): return reply({'error':'paper_only_required'},403)
        return None

    @app.post('/api/archive-relay/start')
    def relay_start():
        blocked=guard()
        if blocked is not None: return blocked
        with BACKUP_JOBS.lock:
            current=BACKUP_JOBS.status(profile=PROFILE)
            if current.get('phase') in ('building','ready','downloading'):
                return reply(current,202)
            last=read_record(root,RECEIPT)
            if time.time()-last.get('at',0)<INTERVAL:
                return reply({'phase':'deferred','error':'archive_interval'},429)
            attempt=read_record(root,ATTEMPT)
            if time.time()-attempt.get('at',0)<6*3600:
                return reply({'phase':'deferred','error':'archive_attempt_cooldown'},429)
            from archive_crypto import configured_public_key
            try: configured_public_key()
            except (ValueError,TypeError):
                return reply({'phase':'deferred','error':'owner_recovery_key_not_configured'},429)
            # The owner explicitly approved this one-time push/dispatch. Never
            # trust an unsigned event name, request body or client header.
            owner_afterhours=authorized(request.headers.get('Authorization',''), events=('workflow_dispatch','push'))
            # One-run traffic exception: only a signed workflow_dispatch (owner
            # pressed run) may ask; schedule and push runs never can.
            traffic_once=(request.headers.get('X-Archive-Traffic-Override','')=='once' and
                          authorized(request.headers.get('Authorization',''), events=('workflow_dispatch',)))
            status,code=BACKUP_JOBS.start(root,profile=PROFILE,owner_afterhours=owner_afterhours,allow_traffic_once=traffic_once)
            if status.get('phase') in ('building','ready'):
                save_record(root,ATTEMPT,{'at':time.time(),'job_id':status['id'],'state':'STARTED'})
            if code==429 and 'budget' in str(status.get('error','')):
                at=read_record(root,RECEIPT).get('at')
                if isinstance(at,(int,float)) and at>0:
                    from datetime import datetime,timezone
                    status={**status,'last_upload_utc':datetime.fromtimestamp(at,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}
            return reply(status,code)

    @app.get('/api/archive-relay/status')
    def relay_poll():
        blocked=guard()
        if blocked is not None: return blocked
        # Bounded, authenticated handshake. This reads no history, broker data,
        # or private key and does not acquire the heavyweight export mutex.
        from archive_crypto import configured_public_key
        from evidence_backup_jobs import _backup_conflicts_with_us_stock_session,owner_afterhours_window
        try: public_key=configured_public_key()
        except (ValueError,TypeError): public_key=None
        if request.args.get('recovery_probe')=='1':
            if public_key is None: return reply({'error':'owner_recovery_key_not_configured'},429)
            stream=encrypt_stream(io.BytesIO(PROBE_BYTES),hashlib.sha256(PROBE_BYTES).hexdigest(),public_key)
            res=Response(stream,mimetype='application/octet-stream')
            res.headers['Cache-Control']='no-store, private'
            res.headers['X-Content-Type-Options']='nosniff'
            return res
        status=BACKUP_JOBS.status(profile=PROFILE)
        return reply({**status,'protocol':2,'recovery_key_ready':public_key is not None,
                      'equity_session_blocked':_backup_conflicts_with_us_stock_session(),
                      'afterhours_override_supported':True,'owner_afterhours_window':owner_afterhours_window()})

    @app.get('/api/archive-relay/download')
    def relay_download():
        blocked=guard()
        if blocked is not None: return blocked
        if request.method!='GET': return reply({'error':'method'},405)
        from archive_crypto import configured_public_key
        try: public_key=configured_public_key()
        except (ValueError,TypeError):
            return reply({'error':'owner_recovery_key_not_configured'},429)
        job,error=BACKUP_JOBS.begin_download(root,profile=PROFILE)
        if error: return reply({'error':error},429 if 'budget' in error else 503)
        try:
            stream=encrypt_stream(job['handle'],job['zip_sha256'],public_key)
            if job.get('owner_afterhours_override'):
                from evidence_backup_jobs import manual_archive_health
                def guarded_stream(inner):
                    last=0.
                    try:
                        for chunk in inner:
                            if time.monotonic()-last>=3:
                                last=time.monotonic()
                                if manual_archive_health(root):
                                    raise RuntimeError('manual_archive_health_changed')
                            yield chunk
                    finally:
                        inner.close()
                stream=guarded_stream(stream)
            res=Response(stream,mimetype='application/octet-stream',direct_passthrough=True)
            res.headers['Cache-Control']='no-store, private'
            res.headers['X-Content-Type-Options']='nosniff'
            res.response=ClosingIterator(res.response,lambda:BACKUP_JOBS.finish_download(job['job_id']))
            return res
        except Exception:
            BACKUP_JOBS.finish_download(job['job_id'])
            return reply({'error':'encryption_failed'},500)

    @app.post('/api/archive-relay/receipt')
    def relay_receipt():
        blocked=guard()
        if blocked is not None: return blocked
        if request.content_length is None or not 0<request.content_length<=4096:
            return reply({'error':'receipt_size'},400)
        body=request.get_json(silent=True)
        if not isinstance(body,dict): return reply({'error':'receipt_invalid'},400)
        name=body.get('name');digest=body.get('sha256');size=body.get('bytes');job=body.get('job_id')
        if (not isinstance(name,str) or not re.fullmatch(r'Tradingbot_Evidence_\d{8}T\d{6}Z_[a-f0-9]{12}\.trbk',name)
                or not isinstance(digest,str) or not re.fullmatch(r'[a-f0-9]{64}',digest)
                or digest[:12] not in name or type(size) is not int or not 0<size<=2*1024**3
                or body.get('state') not in ('UPLOAD_UI_CONFIRMED','UPLOAD_RESPONSE_CONFIRMED','UPLOAD_UI_UNCERTAIN')
                or not isinstance(job,str) or job!=read_record(root,ATTEMPT).get('job_id')):
            return reply({'error':'receipt_invalid'},400)
        save_record(root,RECEIPT,{'at':time.time(),'name':name,'sha256_ciphertext':digest,'bytes':size,
                    'state':body['state'],'job_id':job,'remote_readback_verified':False,
                    'retention_deletion_authorized':False})
        return reply({'ok':True,'remote_readback_verified':False})

    # Learning-data move to OneDrive (learning_offload.py). Same OIDC guard,
    # same encryption to the owner's recovery key, same upload link.
    @app.get('/api/archive-relay/offload-next')
    def offload_next():
        blocked=guard()
        if blocked is not None: return blocked
        import learning_offload
        from evidence_backup_jobs import _backup_conflicts_with_us_stock_session
        if _backup_conflicts_with_us_stock_session():
            # Keep the trading session free of transfers, like the evidence archive.
            return reply({'chunk':None,'deferred':'equity_session','summary':learning_offload.summary(root)})
        chunk=learning_offload.next_chunk(root)
        if chunk is None:
            return reply({'chunk':None,'summary':learning_offload.summary(root)})
        return reply({'chunk':{'day':chunk['day'],'rows':chunk['rows'],'plain_bytes':chunk['plain_bytes']}})

    @app.get('/api/archive-relay/offload-download')
    def offload_download():
        blocked=guard()
        if blocked is not None: return blocked
        import learning_offload
        from archive_crypto import configured_public_key
        try: public_key=configured_public_key()
        except (ValueError,TypeError):
            return reply({'error':'owner_recovery_key_not_configured'},429)
        chunk=learning_offload.next_chunk(root)
        if chunk is None or request.args.get('day')!=chunk['day']:
            return reply({'error':'no_chunk'},404)
        handle=open(chunk['file'],'rb')
        stream=encrypt_stream(handle,chunk['plain_sha256'],public_key)
        res=Response(stream,mimetype='application/octet-stream',direct_passthrough=True)
        res.headers['Cache-Control']='no-store, private'
        res.headers['X-Content-Type-Options']='nosniff'
        res.response=ClosingIterator(res.response,handle.close)
        return res

    @app.post('/api/archive-relay/offload-receipt')
    def offload_receipt():
        blocked=guard()
        if blocked is not None: return blocked
        if request.content_length is None or not 0<request.content_length<=4096:
            return reply({'error':'receipt_size'},400)
        body=request.get_json(silent=True)
        if not isinstance(body,dict): return reply({'error':'receipt_invalid'},400)
        import learning_offload
        out=learning_offload.record_upload(root,body.get('name'),body.get('sha256'),body.get('bytes'),body.get('state'))
        print('LEARNING_OFFLOAD_RECEIPT '+json.dumps(out,sort_keys=True,default=str),flush=True)
        return reply(out,400 if out['state']=='RECEIPT_REJECTED' else 200)

    @app.post('/api/archive-relay/offload-verified')
    def offload_verified():
        # Only a manual run of the main-branch workflow can confirm that the
        # file in the owner's OneDrive matched the receipt.
        if not authorized(request.headers.get('Authorization',''),events=('workflow_dispatch',)):
            return reply({'error':'relay_identity_required'},401)
        if not paper(): return reply({'error':'paper_only_required'},403)
        if request.content_length is None or not 0<request.content_length<=4096:
            return reply({'error':'verify_size'},400)
        body=request.get_json(silent=True)
        if not isinstance(body,dict): return reply({'error':'verify_invalid'},400)
        import learning_offload
        out=learning_offload.confirm_verified(root,body.get('name'),body.get('sha256'))
        print('LEARNING_OFFLOAD_VERIFIED '+json.dumps(out,sort_keys=True,default=str),flush=True)
        return reply(out,200 if out['state']=='MOVED' else 409)
