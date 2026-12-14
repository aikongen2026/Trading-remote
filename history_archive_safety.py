"""Credential-shaped field sanitation only on a disposable backup snapshot.

No change to the live evidence database. Unknown fields/tables remain subject
to the existing fail-closed raw scanner. Redacted archives are not exact
restores and cannot authorize retention deletion.
"""
import json
import re
import sqlite3
from contextlib import closing
from archive_safety import PATTERN, candidate_match

FIELDS=(('decisions','context_json'),('world_analysis','snapshot_json'))
MARKER='[REDACTED_CREDENTIAL_PATTERN]'
MAX_FIELD=2*1024*1024

def sanitize(value):
    if isinstance(value,dict):
        out={};n=0
        for key,item in value.items():
            # Do not leak credentials in object keys.
            if PATTERN.search(key.encode()):
                raise ValueError('ARCHIVE_CREDENTIAL_PATTERN_BLOCKED')
            if isinstance(item,str) and PATTERN.search(json.dumps({key:item},ensure_ascii=False).encode()):
                out[key]=MARKER;n+=1
            else:
                out[key],count=sanitize(item);n+=count
        return out,n
    if isinstance(value,list):
        out=[];n=0
        for item in value:
            clean,count=sanitize(item);out.append(clean);n+=count
        return out,n
    if isinstance(value,str) and PATTERN.search(value.encode()):
        return MARKER,1
    return value,0

def scrub_learning_copy(path,pulse=lambda:None):
    report={'redacted_values':0,'redacted_rows':0,'fields':{}}
    with closing(sqlite3.connect(path,timeout=5)) as db:
        db.execute('PRAGMA cache_size=-4096')
        db.execute('PRAGMA mmap_size=0')
        db.execute('PRAGMA secure_delete=ON')
        names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table,column in FIELDS:
            if table not in names or column not in {r[1] for r in db.execute('PRAGMA table_info('+table+')')}: continue
            last=-(1<<63)
            while True:
                pulse()
                ids=db.execute(f'SELECT rowid,length(CAST({column} AS BLOB)) FROM {table} WHERE rowid>? ORDER BY rowid LIMIT 128',(last,)).fetchall()
                if not ids: break
                for rid,size in ids:
                    last=rid
                    if size is None: continue
                    if size>MAX_FIELD:
                        # Leave large/unrecognized data alone; final raw scan
                        # must reject if credential-shaped bytes remain.
                        continue
                    value=db.execute(f'SELECT {column} FROM {table} WHERE rowid=?',(rid,)).fetchone()[0]
                    if not isinstance(value,str) or candidate_match(value.encode()) is None: continue
                    try:
                        clean,n=sanitize(json.loads(value))
                        raw=json.dumps(clean,ensure_ascii=False,separators=(',',':'),allow_nan=False)
                    except (ValueError,TypeError,RecursionError):
                        continue
                    if not n or PATTERN.search(raw.encode()): continue
                    db.execute(f'UPDATE {table} SET {column}=? WHERE rowid=?',(raw,rid))
                    report['redacted_rows']+=1;report['redacted_values']+=n
                    k=table+'.'+column;report['fields'][k]=report['fields'].get(k,0)+n
                db.commit()
    return report


# Public news text (headlines, article URLs and payloads) can contain
# credential-SHAPED words such as the URL slug "sk-hynix-...". In the
# disposable copy only, each matching substring is replaced by MARKER. The
# raw credential scan after compaction stays the authority: anything left
# still blocks the export. Nothing is allowlisted and nothing live changes.
NEWS_COLUMNS=('headline','payload','source','symbols')

def scrub_news_copy(path,pulse=lambda:None):
    report={'redacted_values':0,'redacted_rows':0,'fields':{}}
    pattern=re.compile(PATTERN.pattern.decode('ascii'))
    with closing(sqlite3.connect(path,timeout=5)) as db:
        db.execute('PRAGMA cache_size=-4096')
        db.execute('PRAGMA mmap_size=0')
        db.execute('PRAGMA secure_delete=ON')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='news'").fetchone():
            return report
        present={r[1] for r in db.execute('PRAGMA table_info(news)')}
        for column in (c for c in NEWS_COLUMNS if c in present):
            last=-(1<<63)
            while True:
                pulse()
                rows=db.execute(f'SELECT rowid,{column} FROM news WHERE rowid>? ORDER BY rowid LIMIT 256',(last,)).fetchall()
                if not rows: break
                for rid,value in rows:
                    last=rid
                    if not isinstance(value,str) or len(value)>MAX_FIELD: continue
                    if candidate_match(value.encode()) is None: continue
                    clean,n=pattern.subn(MARKER,value)
                    if not n: continue
                    db.execute(f'UPDATE news SET {column}=? WHERE rowid=?',(clean,rid))
                    report['redacted_rows']+=1;report['redacted_values']+=n
                    k='news.'+column;report['fields'][k]=report['fields'].get(k,0)+n
                db.commit()
    return report
