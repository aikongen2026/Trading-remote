"""One harmless file-request upload test; no bot data or Microsoft sign-in."""
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

UPLOAD = re.compile(r"^(Upload|Last opp)$", re.I)
SUCCESS = re.compile(r"(your files (have been|were) uploaded|files (have been |were )?successfully uploaded|upload (is )?(complete|successful)|successfully uploaded|filene (dine )?(er|ble) lastet opp|opplastingen er (fullført|vellykket)|filene (dine )?er lastet opp)",re.I)

def valid_link(url):
    try:
        p=urlsplit(url)
        return (p.scheme=="https" and bool(p.hostname) and p.hostname.endswith(".sharepoint.com")
                and not p.username and not p.password and p.port in (None,443)
                and p.path.startswith("/:f:/") and len(url)<4096)
    except ValueError:
        return False

def submit(page, path, allowed_host=None):
    if allowed_host and urlsplit(page.url).hostname!=allowed_host:
        raise RuntimeError("unexpected_destination")
    file_input=page.locator('input[type=file]').first
    try:
        file_input.wait_for(state="attached",timeout=12000)
        file_input.set_input_files(str(path))
    except Exception:
        select=page.get_by_role("button",name=re.compile(r"^(Select files|Choose files|Merk filer|Velg filer)$",re.I))
        with page.expect_file_chooser(timeout=15000) as event:
            select.first.click()
        event.value.set_files(str(path))
    for label,value in [(r"first name|fornavn","Tradingbot"),(r"last name|etternavn","Test")]:
        field=page.get_by_role("textbox",name=re.compile(label,re.I))
        if not field.count():
            field=page.get_by_placeholder(re.compile(label,re.I))
        if field.count() and field.first.is_visible():
            field.first.fill(value)
    if allowed_host and urlsplit(page.url).hostname!=allowed_host:
        raise RuntimeError("unexpected_destination")
    page.get_by_role("button",name=UPLOAD).first.click(timeout=15000)
    page.get_by_text(SUCCESS).first.wait_for(state="visible",timeout=45000)

def main():
    fixture="--fixture" in sys.argv
    url=os.getenv("ONEDRIVE_REQUEST_URL","").strip()
    if not fixture and not url:
        print("ONEDRIVE_PROBE_SECRET_MISSING",flush=True)
        return 2
    if not fixture and not valid_link(url):
        print("ONEDRIVE_PROBE_INVALID_LINK",flush=True)
        return 2
    stage="browser_start"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            name="Tradingbot_OneDrive_Test_"+uuid.uuid4().hex[:12]+".txt"
            path=Path(tmp)/name
            path.write_text("OneDrive connectivity test. No trading or personal data.\n",encoding="utf-8")
            if not fixture and "--knowledge" in sys.argv:
                import json
                import hashlib
                src=Path(__file__).resolve().parent.parent/"knowledge/Trading_Knowledge_V6_2026-12-04.json"
                raw=src.read_bytes()
                data=json.loads(raw)
                if len(raw)>32768 or data.get("scope")!="PUBLIC_RESEARCH_ONLY" or data.get("order_authority") is not False or data.get("auto_promotion") is not False:
                    raise ValueError("knowledge_validation")
                digest=hashlib.sha256(raw).hexdigest()
                name="Trading_Knowledge_V6_2026-12-04_"+digest[:12]+".json"
                path=Path(tmp)/name
                path.write_bytes(raw)
                print("ONEDRIVE_KNOWLEDGE_ATTEMPT "+name+" sha256="+digest,flush=True)
            with sync_playwright() as p:
                browser=p.chromium.launch(headless=True)
                try:
                    context=browser.new_context(locale="en-US",accept_downloads=False)
                    page=context.new_page()
                    page.set_default_timeout(15000)
                    stage="open_request"
                    if fixture:
                        page.set_content("""<input type=file><label>First name<input></label>
                        <label>Last name<input></label><button onclick="if(document.querySelector('input[type=file]').files.length)document.querySelector('p').textContent='Your files were uploaded'">Upload</button><p></p>""")
                    else:
                        host=urlsplit(url).hostname
                        page.goto(url,wait_until="domcontentloaded",timeout=30000)
                        if urlsplit(page.url).hostname!=host:
                            raise RuntimeError("unexpected_destination")
                    stage="submit_and_confirm"
                    submit(page,path,None if fixture else host)
                    print(("ONEDRIVE_PROBE_FIXTURE_OK" if fixture else "ONEDRIVE_PROBE_UI_CONFIRMED")+" "+name,flush=True)
                finally:
                    browser.close()
        return 0
    except Exception as exc:
        # Never echo URLs, cookies, page contents, exception messages or traces.
        print("ONEDRIVE_PROBE_NOT_VERIFIED stage="+stage+" error="+type(exc).__name__,flush=True)
        return 1

if __name__=="__main__":
    sys.exit(main())
