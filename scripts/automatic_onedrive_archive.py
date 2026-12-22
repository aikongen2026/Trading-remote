"""GitHub hosted runner: only encrypted bytes leave Render. No log of secrets."""
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import urlsplit
import requests

BASE='https://trading-remote.onrender.com/api/archive-relay/'
AUD='tradingbot-paper-archive-v1'
LIMIT=2*1024**3
CONFIRMED_STATES=frozenset(('UPLOAD_UI_CONFIRMED','UPLOAD_RESPONSE_CONFIRMED'))
SUCCESS_TEXT=re.compile(
    r"^(?:"
    r"(?:your |all (?:your )?)?files? (?:has been |have been |was |were )?(?:successfully )?uploaded(?: successfully)?"
    r"|(?:successfully uploaded|uploaded successfully) (?:\d+ |all (?:your )?)?files?"
    r"|(?:\d+ )files? (?:was |were )?(?:successfully )?uploaded(?: successfully)?"
    r"|(?:your |file )?upload (?:is |was )?(?:complete|completed|successful)"
    r"|(?:alle |dine )?fil(?:en|ene|er)? (?:er |ble )?(?:lastet opp|opplastet)(?: (?:vellykket|uten feil))?"
    r"|opplasting(?:en)? (?:er |ble )?(?:fullført|vellykket)"
    r")[.!]?$",re.IGNORECASE)

def completed_item(payload,name,size):
    """Positive final item receipt; not a status code or a remote readback."""
    if not isinstance(payload,dict) or 'error' in payload or 'odata.error' in payload:
        return False
    item=payload.get('d',payload)
    if not isinstance(item,dict) or 'error' in item or 'odata.error' in item:
        return False
    if 'nextExpectedRanges' in item or 'uploadUrl' in item:
        return False
    names=(name,'Tradingbot_Archive_'+name)
    if (isinstance(item.get('id'),str) and item['id']
            and isinstance(item.get('file'),dict)
            and item.get('name') in names
            and type(item.get('size')) is int and item['size']==size):
        return True
    metadata=item.get('__metadata')
    typed=(isinstance(metadata,dict) and metadata.get('type')=='SP.File') or item.get('@odata.type') in ('#SP.File','SP.File')
    length=item.get('Length')
    return bool(typed and isinstance(item.get('UniqueId'),str) and item['UniqueId']
                and item.get('Name') in names
                and (type(length) is int or isinstance(length,str) and length.isascii() and length.isdecimal())
                and str(length)==str(size))

def upload_session_finished(request,url,payload,size):
    """Final PUT of a Graph upload session: 201 with the new item's id and the
    exact byte size. This reply carries no file name, so completed_item() can
    never match it. Observed on the live page; still needs the same tenant
    host, a PUT to .../items/.../uploadSession, an id, no continuation fields
    and a size equal to the file we sent."""
    if request.method!='PUT' or request.response().status!=201 or not isinstance(payload,dict):
        return False
    segments=[seg.split('(')[0].split(':')[0].lower() for seg in url.path.split('/') if seg]
    if 'items' not in segments or segments[-1]!='uploadsession':
        return False
    if any(k in payload for k in ('error','odata.error','nextExpectedRanges','uploadUrl')):
        return False
    return (isinstance(payload.get('id'),str) and bool(payload['id'])
            and type(payload.get('size')) is int and payload['size']==size and size>0)

def upload_session_last_chunk(request,url,size):
    """Final chunk of a Graph upload session when the reply body is unreadable:
    PUT .../items/.../uploadSession, HTTP 201 (202 means more chunks are due),
    and Content-Range 'bytes a-b/total' with b == size-1 and total == size."""
    if request.method!='PUT' or request.response().status!=201 or size<=0:
        return False
    segments=[seg.split('(')[0].split(':')[0].lower() for seg in url.path.split('/') if seg]
    if 'items' not in segments or segments[-1]!='uploadsession':
        return False
    try:
        headers=request.all_headers()
    except Exception:
        headers=getattr(request,'headers',None) or {}
    match=re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',str(headers.get('content-range','')).strip())
    return bool(match and int(match[2])==size-1 and int(match[3])==size and int(match[1])<=size-1)

def matching_write_response(request,hostname,name,size):
    """Inspect only a completed HTTPS write to the approved tenant."""
    try:
        if request.method not in ('POST','PUT','PATCH') or request.resource_type not in ('xhr','fetch'):
            return False
        response=request.response()
        if response is None or response.status not in (200,201):
            return False
        url=urlsplit(response.url)
        if url.scheme!='https' or url.hostname!=hostname or url.username or url.password:
            return False
        headers=response.headers
        if 'json' not in headers.get('content-type','').lower():
            return False
        if int(headers.get('content-length','0'))>65536:
            return False
        try:
            body=response.body()
        except Exception:
            # A large chunked upload's final reply body can be unavailable to the
            # browser. Fall back to the request itself: the last chunk's
            # Content-Range must end exactly at the file size.
            return upload_session_last_chunk(request,url,size)
        if len(body)>65536:
            return False
        payload=json.loads(body)
        if completed_item(payload,name,size):
            return True
        return upload_session_finished(request,url,payload,size)
    except Exception:
        # Never emit the response, URL, headers or capability links.
        return False

_API_VERBS=frozenset(('uploadsession','createuploadsession','startupload','continueupload',
    'finishupload','content','add','files','items','children','getfolderbyserverrelativeurl',
    'getfolderbyserverrelativepath','driveitem','root','upload','fileupload','batch','$batch',
    'addusingpath','checkin','listitemallfields','validateupdatelistitem','sharepointipcache'))
_SAFE_KEYS=frozenset(('id','name','size','file','error','uploadUrl','nextExpectedRanges','d',
    '@odata.type','@odata.context','UniqueId','Name','Length','value','status','odata.error',
    'expirationDateTime','parentReference','webUrl','eTag','cTag'))
_SAFE_WORDS=frozenset('''a all and archive been by can close done error failed file files for
from has have here is it more n not now of ok one or please received request requested select
sent send success successful successfully thank thanks the this to tradingbot try again upload
uploaded uploading uploads was were with you your you've youve
fil filen filene filer er ble lastet opp opplasting opplastingen opplastet sendt takk fullført
vellykket velg last din dine alle mer'''.split())

def write_diagnostic(request,hostname,name,size):
    """Fixed-shape facts about one write request. No URL, query, token,
    header value, body text or person name is ever included."""
    out={'method':str(getattr(request,'method','?'))[:6]}
    try:
        url=urlsplit(request.url)
        host=url.hostname or ''
        out['host']='same' if host==hostname else ('sharepoint' if host.endswith('.sharepoint.com') else 'other')
        verbs=[seg.split('(')[0].lower() for seg in url.path.split('/') if seg]
        out['path']=[v if v in _API_VERBS else '_' for v in verbs][-4:]
        out['type']=str(getattr(request,'resource_type','?'))[:10]
        response=request.response()
        if response is None:
            out['status']=None;return out
        out['status']=int(response.status)
        ctype=response.headers.get('content-type','').lower()
        out['json']='json' in ctype
        if out['json'] and int(response.headers.get('content-length','0') or 0)<=65536:
            payload=json.loads(response.body())
            item=payload.get('d',payload) if isinstance(payload,dict) else None
            if isinstance(item,dict):
                out['keys']=sorted(k for k in item if k in _SAFE_KEYS)[:12]
                out['name_match']=item.get('name') in (name,'Tradingbot_Archive_'+name) or item.get('Name') in (name,'Tradingbot_Archive_'+name)
                out['size_match']=str(item.get('size',item.get('Length')))==str(size)
    except Exception as exc:  # noqa: BLE001 - diagnostics never fail the upload
        out['diag_error']=type(exc).__name__
    return out

def masked_text(text):
    """Short visible UI line with every word outside a fixed UI vocabulary
    replaced by '*', so names, tenants and file names never reach the log."""
    words=re.findall(r"[A-Za-zÆØÅæøå']+|\d+|[.!?:]",text)[:16]
    return ' '.join(w if w.lower() in _SAFE_WORDS else ('N' if w.isdigit() else (w if w in '.!?:' else '*')) for w in words)

def page_diagnostic(page):
    try:
        texts=page.evaluate("""()=>{const out=[];for(const el of document.querySelectorAll('body *')){
            if(out.length>=40)break;if(el.children.length)continue;const t=(el.innerText||'').trim();
            if(!t||t.length>120)continue;const r=el.getBoundingClientRect();if(!r.width||!r.height)continue;
            if(/upload|opplast|lastet|sent|sendt|thank|takk|done|error|feil|fail/i.test(t))out.push(t);}return out;}""")
        return [masked_text(str(t)) for t in texts[:40]]
    except Exception as exc:  # noqa: BLE001
        return ['diag_error:'+type(exc).__name__]

def wait_for_completion(page,response_confirmed,timeout_ms):
    """A hidden duplicate, intermediate progress or timeout is not success."""
    deadline=time.monotonic()+timeout_ms/1000
    while True:
        if response_confirmed():
            return 'UPLOAD_RESPONSE_CONFIRMED'
        if page.get_by_text(SUCCESS_TEXT).filter(visible=True).count():
            return 'UPLOAD_UI_CONFIRMED'
        if time.monotonic()>=deadline:
            return 'UPLOAD_UI_UNCERTAIN'
        page.wait_for_timeout(min(250,max(1,int((deadline-time.monotonic())*1000))))

def oidc():
    r=requests.get(os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'],
        params={'audience':AUD},headers={'Authorization':'Bearer '+os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']},timeout=15)
    r.raise_for_status()
    return r.json()['value']

def call(method,path,**kwargs):
    hdr={'Authorization':'Bearer '+oidc()}
    if os.getenv('ARCHIVE_TRAFFIC_OVERRIDE')=='once' and os.getenv('GITHUB_EVENT_NAME')=='workflow_dispatch':
        hdr['X-Archive-Traffic-Override']='once'
    return requests.request(method,BASE+path,headers=hdr,timeout=(15,90),allow_redirects=False,**kwargs)

def upload(path,link,timeout_ms=600000):
    from playwright.sync_api import sync_playwright
    u=urlsplit(link)
    if u.scheme!='https' or not u.hostname or not u.hostname.endswith('.sharepoint.com') or not u.path.startswith('/:f:/') or u.username or u.password:
        raise ValueError('upload_destination')
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=True)
        try:
            page=browser.new_page(locale='en-US',accept_downloads=False)
            page.goto(link,wait_until='domcontentloaded',timeout=30000)
            if urlsplit(page.url).hostname!=u.hostname: raise ValueError('unexpected_destination')
            field=page.locator('input[type=file]').first
            try:
                field.wait_for(state='attached',timeout=12000)
                field.set_input_files(str(path))
            except Exception:
                with page.expect_file_chooser(timeout=15000) as choice:
                    page.get_by_role('button',name=re.compile(r'^(Select files|Choose files|Merk filer|Velg filer)$',re.I)).first.click()
                choice.value.set_files(str(path))
            for label,value in [('first name|fornavn','Tradingbot'),('last name|etternavn','Archive')]:
                field=page.get_by_role('textbox',name=re.compile(label,re.I))
                if not field.count(): field=page.get_by_placeholder(re.compile(label,re.I))
                if field.count() and field.first.is_visible(): field.first.fill(value)
            if urlsplit(page.url).hostname!=u.hostname: raise ValueError('unexpected_destination')
            # Capture final server evidence even if the DOM changes. Only one
            # upload click is allowed; a timeout must never submit again.
            if page.get_by_text(SUCCESS_TEXT).filter(visible=True).count():
                raise ValueError('unexpected_preexisting_success')
            size=path.stat().st_size
            writes=[];checked=[0];confirmed=[False]
            def finished(request):
                # Only remember the request here; reading the body inside a
                # Playwright event callback can fail silently.
                if request.method in ('POST','PUT','PATCH') and len(writes)<200:
                    writes.append(request)
            def response_confirmed():
                while not confirmed[0] and checked[0]<len(writes):
                    confirmed[0]=matching_write_response(writes[checked[0]],u.hostname,path.name,size)
                    checked[0]+=1
                return confirmed[0]
            page.on('requestfinished',finished)
            step='click'
            try:
                page.get_by_role('button',name=re.compile(r'^(Upload|Last opp)$',re.I)).first.click(timeout=15000)
                step='wait'
                state=wait_for_completion(page,response_confirmed,timeout_ms)
            except Exception as exc:  # noqa: BLE001
                step=step+':'+type(exc).__name__
                state='UPLOAD_RESPONSE_CONFIRMED' if response_confirmed() else 'UPLOAD_UI_UNCERTAIN'
            if state not in CONFIRMED_STATES:
                print('ARCHIVE_UPLOAD_DIAG '+json.dumps({
                    'step':step,'writes':[write_diagnostic(r,u.hostname,path.name,size) for r in writes[:12]],
                    'write_count':len(writes),'page':page_diagnostic(page)},sort_keys=True,ensure_ascii=False),flush=True)
            return state
        finally:browser.close()

def safe_http_error(stage,response):
    # Do not log response bodies, URLs, headers, or tokens.
    print('ARCHIVE_RELAY_HTTP stage='+stage+' status='+str(response.status_code),flush=True)
    response.raise_for_status()
    if not 200<=response.status_code<300: raise ValueError('unexpected_http_status')

def handshake():
    # Push deploys and Actions may race. Read-only protocol check, bounded
    # wait; no retry of the large archive or of a possibly completed upload.
    until=time.monotonic()+360
    while True:
        r=call('GET','status')
        if r.status_code==200:
            j=r.json()
            if j.get('protocol')==2 and j.get('afterhours_override_supported') is True:
                if not j.get('recovery_key_ready'): raise ValueError('owner_recovery_key_not_configured')
                print('ARCHIVE_RELAY_AUTHENTICATED protocol=2 session_blocked='+str(bool(j.get('equity_session_blocked'))),flush=True)
                return j
        if r.status_code not in (200,401,404,502,503) or time.monotonic()>=until:
            safe_http_error('handshake',r)
            raise ValueError('protocol_not_ready')
        time.sleep(12)

def recovery_probe(link):
    r=call('GET','status?recovery_probe=1',stream=True)
    with r:
        safe_http_error('probe',r)
        raw=bytearray()
        for chunk in r.iter_content(1024):
            raw.extend(chunk)
            if len(raw)>2048: raise ValueError('probe_size')
    expected=len(b'Tradingbot recovery probe v1. No trading or personal data.\n')+454
    if len(raw)!=expected or raw[:8]!=b'TRBKENC1': raise ValueError('probe_envelope')
    digest=hashlib.sha256(raw).hexdigest()
    name='Tradingbot_Recovery_Test_'+digest[:12]+'.trbk'
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/name;path.write_bytes(raw)
        state=upload(path,link,timeout_ms=90000)
    print('ARCHIVE_RELAY_PROBE '+state+' '+name+' bytes='+str(len(raw))+' sha256='+digest,flush=True)
    # A small fixture is not a real backup receipt. Never authorize deletion.
    return state

# Expected throttle decisions are not successful new uploads. Never print
# arbitrary provider error text or mark a blocked transfer as successful.
NO_UPLOAD_REASONS=frozenset(("archive_interval","archive_attempt_cooldown"))
DEFER_REASONS=NO_UPLOAD_REASONS | frozenset((
    "backup_deferred_equity_session","owner_recovery_key_not_configured",
    "other_archive_in_progress","render_bandwidth_budget_low",
    "heavy_work_in_progress","manual_archive_memory_low",
    "manual_archive_engine_busy","manual_archive_status_unavailable",
    "manual_archive_health_changed","paper_only_required",
))
# A genuine traffic deferral is expected and harmless (data stays on the
# Render disk). It exits 0 and always names the last REAL upload, so a green
# job is never mistaken for a fresh backup. Every other reason still fails.
TRAFFIC_DEFER_REASONS=frozenset(("render_bandwidth_budget_low",))
def write_summary(state,reason=""):
    path=os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path,"a",encoding="utf-8") as out:
            out.write("## Encrypted OneDrive archive\n\n")
            out.write("Outcome: **"+state+"**\n\n")
            if reason:
                out.write("Reason: `"+reason+"`\n\n")
            out.write("Remote readback and authenticated recovery are not verified by this job.\n")
    except OSError:
        print("::warning::Archive summary unavailable",flush=True)

def handle_deferral(response):
    try:
        body=response.json()
        reason=body.get("error") if isinstance(body,dict) else None
    except (ValueError,TypeError):
        reason=None
    if not isinstance(reason,str) or reason not in DEFER_REASONS:
        reason="unclassified_deferral"
    if reason in TRAFFIC_DEFER_REASONS:
        last=body.get("last_upload_utc") if isinstance(body,dict) else None
        if not (isinstance(last,str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z",last)):
            last="unknown"
        print("ARCHIVE_RELAY_TRAFFIC_DEFERRED "+reason+" last_real_upload="+last,flush=True)
        print("::notice::No new backup: Render traffic budget. Last real upload "+last,flush=True)
        write_summary("DEFERRED_TRAFFIC",reason+"; last real upload: "+last)
        return 0
    if reason in NO_UPLOAD_REASONS:
        print("ARCHIVE_RELAY_NO_NEW_UPLOAD "+reason,flush=True)
        write_summary("NO_NEW_UPLOAD",reason)
        return 0
    print("ARCHIVE_RELAY_DEFERRED "+reason,flush=True)
    print("::warning::No archive uploaded; existing safety admission deferred the transfer",flush=True)
    write_summary("DEFERRED",reason)
    return 1

OFFLOAD_NAME=re.compile(r'Tradingbot_Laering_\d{4}-\d{2}-\d{2}_[a-f0-9]{12}\.trbk')
OFFLOAD_PER_RUN=3

def offload_once(link):
    """One learning-data chunk: encrypted download, upload, receipt."""
    r=call('GET','offload-next');safe_http_error('offload_next',r)
    chunk=r.json().get('chunk')
    if not chunk: return None
    day=chunk['day'];expected=int(chunk['plain_bytes'])+454
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day) or expected>LIMIT: raise ValueError('offload_chunk')
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'pending.trbk';digest=hashlib.sha256();size=0
        with call('GET','offload-download?day='+day,stream=True) as d:
            safe_http_error('offload_download',d)
            with path.open('wb') as out:
                for part in d.iter_content(1024*1024):
                    if not part:continue
                    size+=len(part)
                    if size>expected:raise ValueError('offload_size')
                    out.write(part);digest.update(part)
        with path.open('rb') as src:
            if src.read(8)!=b'TRBKENC1':raise ValueError('not_encrypted')
        if size!=expected:raise ValueError('incomplete_envelope')
        name='Tradingbot_Laering_'+day+'_'+digest.hexdigest()[:12]+'.trbk'
        final=path.with_name(name);path.rename(final)
        state=upload(final,link)
    r=call('POST','offload-receipt',json={'name':name,'sha256':digest.hexdigest(),'bytes':size,'state':state})
    safe_http_error('offload_receipt',r)
    print('LEARNING_OFFLOAD '+state+' '+name+' bytes='+str(size)+' sha256='+digest.hexdigest()+' result='+str(r.json().get('state')),flush=True)
    return state

def offload_phase(link):
    """Never fails the archive job; reports its own outcome."""
    verify=os.getenv('OFFLOAD_VERIFY','').strip()
    if verify and os.getenv('GITHUB_EVENT_NAME')=='workflow_dispatch':
        name,_,sha=verify.partition(':')
        if not OFFLOAD_NAME.fullmatch(name) or not re.fullmatch(r'[a-f0-9]{64}',sha):
            raise ValueError('offload_verify_input')
        r=call('POST','offload-verified',json={'name':name,'sha256':sha})
        print('LEARNING_OFFLOAD_VERIFIED status='+str(r.status_code)+' result='+str(r.json().get('state')),flush=True)
        return 0 if r.status_code==200 else 1
    for _ in range(OFFLOAD_PER_RUN):
        state=offload_once(link)
        if state not in CONFIRMED_STATES: break
    return 0

def main():
    link=os.environ.get('ONEDRIVE_REQUEST_URL','').strip()
    if not link: raise ValueError('file_request_missing')
    if os.getenv('GITHUB_EVENT_NAME')=='push':
        return archive_main(link)
    if os.getenv('OFFLOAD_VERIFY','').strip():
        return offload_phase(link)  # a manual check run moves nothing else
    try:
        code=archive_main(link)
    except Exception as e:
        status=getattr(getattr(e,'response',None),'status_code',None)
        print('ARCHIVE_RELAY_FAILED '+type(e).__name__+(' status='+str(status) if isinstance(status,int) else ''),flush=True)
        code=1
    try:
        offload=offload_phase(link)
    except Exception as e:
        print('LEARNING_OFFLOAD_FAILED '+type(e).__name__,flush=True)
        offload=1
    return code or offload

def archive_main(link):
    state=handshake()
    # Never start another large export merely because code was updated.
    if os.getenv('GITHUB_EVENT_NAME')=='push':
        probe_state=recovery_probe(link)
        write_summary("PROBE_CONFIRMED" if probe_state in CONFIRMED_STATES else "PROBE_UNCERTAIN")
        return 0 if probe_state in CONFIRMED_STATES else 1
    r=call('POST','start',json={})
    if r.status_code==429:
        return handle_deferral(r)
    safe_http_error('start',r);status=r.json();job=status['id']
    deadline=time.monotonic()+1500  # Render build budget is 20 min
    while status['phase']=='building' and time.monotonic()<deadline:
        time.sleep(12)
        r=call('GET','status');safe_http_error('poll',r);status=r.json()
        if status.get('id')!=job: raise ValueError('job_changed')
    if status['phase']!='ready':
        print('ARCHIVE_RELAY_NOT_READY',flush=True)
        write_summary("ARCHIVE_NOT_READY")
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        path=Path(tmp)/'pending.trbk';digest=hashlib.sha256();size=0
        with call('GET','download',stream=True) as r:
            safe_http_error('download',r)
            with path.open('wb') as out:
                for chunk in r.iter_content(1024*1024):
                    if not chunk:continue
                    size+=len(chunk)
                    if size>LIMIT:raise ValueError('archive_size')
                    out.write(chunk);digest.update(chunk)
        with path.open('rb') as src:
            if src.read(8)!=b'TRBKENC1':raise ValueError('not_encrypted')
        # RSA3072 envelope header 438 bytes, plus 16-byte GCM tag.
        if size!=int(status['size_bytes'])+454:raise ValueError('incomplete_envelope')
        stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        name='Tradingbot_Evidence_'+stamp+'_'+digest.hexdigest()[:12]+'.trbk'
        final=path.with_name(name);path.rename(final)
        state=upload(final,link)
        r=call('POST','receipt',json={'name':name,'sha256':digest.hexdigest(),'bytes':size,'job_id':job,'state':state})
        safe_http_error('receipt',r)
        print('ARCHIVE_RELAY '+state+' '+name+' bytes='+str(size),flush=True)
        write_summary(state if state in CONFIRMED_STATES else "UPLOAD_UNCERTAIN")
        return 0 if state in CONFIRMED_STATES else 1

if __name__=='__main__':
    try:sys.exit(main())
    except Exception as e:
        code=getattr(getattr(e,'response',None),'status_code',None)
        print('ARCHIVE_RELAY_FAILED '+type(e).__name__+(' status='+str(code) if isinstance(code,int) else ''),flush=True);sys.exit(1)
