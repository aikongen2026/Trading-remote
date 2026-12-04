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

def oidc():
    r=requests.get(os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'],
        params={'audience':AUD},headers={'Authorization':'Bearer '+os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']},timeout=15)
    r.raise_for_status()
    return r.json()['value']

def call(method,path,**kwargs):
    return requests.request(method,BASE+path,headers={'Authorization':'Bearer '+oidc()},timeout=(15,90),allow_redirects=False,**kwargs)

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
            page.get_by_role('button',name=re.compile(r'^(Upload|Last opp)$',re.I)).first.click(timeout=15000)
            try:
                page.get_by_text(re.compile(r'files.*(uploaded|lastet opp)|upload.*(complete|successful)|opplastingen.*fullført',re.I)).first.wait_for(state='visible',timeout=timeout_ms)
                return 'UPLOAD_UI_CONFIRMED'
            except Exception:
                # No duplicate upload when the server may have received bytes.
                return 'UPLOAD_UI_UNCERTAIN'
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

def main():
    link=os.environ.get('ONEDRIVE_REQUEST_URL','').strip()
    if not link: raise ValueError('file_request_missing')
    state=handshake()
    if os.getenv('GITHUB_EVENT_NAME')=='push' and not state.get('owner_afterhours_window'):
        recovery_probe(link)
    r=call('POST','start',json={})
    if r.status_code==429:
        print('ARCHIVE_RELAY_DEFERRED '+str(r.json().get('error','budget')),flush=True);return 0
    safe_http_error('start',r);status=r.json();job=status['id']
    deadline=time.monotonic()+900
    while status['phase']=='building' and time.monotonic()<deadline:
        time.sleep(12)
        r=call('GET','status');safe_http_error('poll',r);status=r.json()
        if status.get('id')!=job: raise ValueError('job_changed')
    if status['phase']!='ready':
        print('ARCHIVE_RELAY_NOT_READY '+str(status.get('error','timeout')),flush=True);return 1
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
        return 0 if state=='UPLOAD_UI_CONFIRMED' else 1

if __name__=='__main__':
    try:sys.exit(main())
    except Exception as e:
        code=getattr(getattr(e,'response',None),'status_code',None)
        print('ARCHIVE_RELAY_FAILED '+type(e).__name__+(' status='+str(code) if isinstance(code,int) else ''),flush=True);sys.exit(1)
