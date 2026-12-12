"""Append-only PAPER research evidence, not execution state.

Keep the active model and bounded research working sets unchanged.
Callers enforce PAPER and disk admission. No pruning or order authority.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time

NAME = "research_archive.sqlite"
MAX_JSON = 256 * 1024
MAX_WINDOW = 16 * 1024
KINDS = {"model", "research_report", "supervisor", "window_frozen",
         "window_progress", "window_settled", "legacy_log", "legacy_recovery",
         "crypto_universe_frozen", "crypto_universe_settled", "crypto_catalog_observed", "adaptive_v7_model", "v7_price_window",
         "v7_forward_forecast", "v7_forward_outcome"}
SOURCES = {"crypto_research_cache", "crypto_rolling_history", "crypto_rest_backfill"}


@contextmanager
def connection(root, *, timeout=2., read_only=False):
    path = Path(root) / NAME
    if path.is_symlink():
        raise ValueError("research_archive_symlink")
    target = path.resolve().as_uri() + "?mode=ro" if read_only else str(path)
    with closing(sqlite3.connect(target, uri=read_only, timeout=timeout)) as db:
        db.execute("PRAGMA cache_size=-1024")
        if not read_only:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("""CREATE TABLE IF NOT EXISTS records(
                    seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, record_key TEXT NOT NULL,
                    digest TEXT NOT NULL, observed_at REAL NOT NULL, payload BLOB NOT NULL,
                    UNIQUE(kind,record_key,digest))""")
                db.execute("""CREATE INDEX IF NOT EXISTS records_key_seq
                    ON records(kind,record_key,seq)""")
                db.execute("""CREATE TABLE IF NOT EXISTS crypto_bars(
                    source TEXT NOT NULL, symbol TEXT NOT NULL, t INTEGER NOT NULL,
                    o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL,
                    c REAL NOT NULL, v REAL NOT NULL, first_seen REAL NOT NULL,
                    PRIMARY KEY(source,symbol,t,o,h,l,c,v)) WITHOUT ROWID""")
        yield db


def encoded(data, limit=MAX_JSON):
    if not isinstance(data, dict):
        raise ValueError("research_archive_shape")
    raw = json.dumps(data,sort_keys=True,allow_nan=False,separators=(",",":")).encode()
    if not 0 < len(raw) <= limit:
        raise ValueError("research_archive_size")
    from archive_safety import candidate_match
    if candidate_match(raw) is not None:
        raise ValueError("research_archive_credential_pattern")
    return raw


def append(root, kind, key, data, *, immutable=False, timeout=2., now=None):
    if kind not in KINDS or not isinstance(key,str) or len(key)>128:
        raise ValueError("research_archive_kind")
    raw=encoded(data,MAX_WINDOW if kind.startswith("window_") else MAX_JSON)
    digest=hashlib.sha256(raw).hexdigest()
    now=time.time() if now is None else float(now)
    if not math.isfinite(now):
        raise ValueError("research_archive_time")
    with connection(root,timeout=timeout) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if immutable:
            existing=db.execute("SELECT digest FROM records WHERE kind=? AND record_key=? LIMIT 1",
                                (kind,key)).fetchone()
            if existing and existing[0]!=digest:
                raise ValueError("research_archive_conflict")
        cur=db.execute("""INSERT OR IGNORE INTO records(kind,record_key,digest,observed_at,payload)
                          VALUES(?,?,?,?,?)""",(kind,key,digest,now,raw))
        return cur.rowcount==1


def read_file(root, name):
    path=Path(root)/name
    if not path.exists():
        return None
    if path.is_symlink():
        raise ValueError("research_archive_symlink")
    with path.open("rb") as f:
        raw=f.read(MAX_JSON+1)
    if not 0<len(raw)<=MAX_JSON:
        raise ValueError("research_archive_size")
    data=json.loads(raw)
    if not isinstance(data,dict):
        raise ValueError("research_archive_shape")
    return data


def archive_json(root, kind, filename, data=None):
    """Save prior and new JSON versions before replacement, idempotently."""
    old=read_file(root,filename)
    added=0
    if old is not None:
        added+=append(root,kind,filename,old)
    if data is not None:
        added+=append(root,kind,filename,data)
    return added


def archive_bars(root, data, source, *, now=None, limit=20160):
    """Retain distinct bar revisions; first_seen is archive ingestion time."""
    from paper_research import SYMBOLS, clean_bars
    if source not in SOURCES or not 1<=limit<=20160:
        raise ValueError("research_archive_bar_source")
    now=time.time() if now is None else float(now)
    if not math.isfinite(now):
        raise ValueError("research_archive_time")
    count=0
    with connection(root) as db:
        for symbol in SYMBOLS:
            bars=clean_bars(data.get(symbol,[]),now=now,limit=limit)
            for start in range(0,len(bars),512):
                with db:
                    cur=db.executemany("""INSERT OR IGNORE INTO crypto_bars
                       (source,symbol,t,o,h,l,c,v,first_seen) VALUES(?,?,?,?,?,?,?,?,?)""",
                       ((source,symbol,int(b["t"]),b["o"],b["h"],b["l"],b["c"],b["v"],now)
                        for b in bars[start:start+512]))
                    count+=cur.rowcount
    return count


def archive_crypto_scan(root, data, boundary, now):
    """Reuse completed Alpaca US REST minutes already fetched by the scanner.

    The existing crypto_rest_backfill source denotes the same historical
    REST feed, independent of which scheduled caller retrieved a minute.
    Validate each raw observation separately so distinct revisions cannot
    disappear through timestamp deduplication. No new requests, no archive
    of extra trading symbols, no forming bars, no synthetic gap fills.
    Caller holds the shared heavy-work lock and has rechecked admission.
    """
    from market_learning import UNIVERSE
    from paper_research import clean_bars, timestamp
    if (type(boundary) is not int or boundary % 60
            or not math.isfinite(now) or now < boundary
            or not isinstance(data, dict)):
        raise ValueError("crypto_scan_archive_scope")
    lower=boundary-61*60
    rows=[]
    for symbol in UNIVERSE:
        raw=data.get(symbol, [])
        if not isinstance(raw, list) or len(raw)>122:
            continue
        valid=[]
        for bar in raw:
            try:
                t=timestamp(bar.get("t", bar.get("timestamp")))
                if not math.isfinite(t):
                    raise ValueError("crypto_scan_time")
                if not lower<=t<boundary:
                    continue
                clean=clean_bars([bar],now=boundary,limit=1)
                if len(clean)!=1 or clean[0]["t"]!=t:
                    raise ValueError("crypto_scan_bar")
                v=clean[0]
                valid.append(("crypto_rest_backfill",symbol,int(t),
                              v["o"],v["h"],v["l"],v["c"],v["v"],now))
            except (ValueError,TypeError,AttributeError,KeyError,OverflowError,OSError):
                # Do not turn a malformed selected observation into a
                # misleadingly complete series for this symbol.
                valid=[]
                break
        rows.extend(valid)
    if not rows:
        return 0
    with connection(root,timeout=.08) as db, db:
        cur=db.executemany("""INSERT OR IGNORE INTO crypto_bars
            (source,symbol,t,o,h,l,c,v,first_seen) VALUES(?,?,?,?,?,?,?,?,?)""",rows)
        return cur.rowcount


def window_key(version, slot):
    if type(slot) is not int or slot<0 or slot%1800:
        raise ValueError("research_window_slot")
    return f"{version}:{slot:016d}"


def save_window(root,version,phase,window,now):
    if phase not in ("frozen","progress","settled"):
        raise ValueError("research_window_phase")
    return append(root,"window_"+phase,window_key(version,window["slot"]),window,
                  immutable=phase!="progress",timeout=.08,now=now)


def decode_window(row, version):
    key,digest,raw=row
    if len(raw)>MAX_WINDOW or hashlib.sha256(raw).hexdigest()!=digest:
        raise ValueError("research_window_integrity")
    data=json.loads(raw)
    if not isinstance(data,dict) or window_key(version,data["slot"])!=key:
        raise ValueError("research_window_integrity")
    return data


def restore_windows(root,version,capacity,now):
    """Read only recent working set and last unfinished opportunity."""
    if not 1<=capacity<=1000:
        raise ValueError("research_window_capacity")
    if not (Path(root)/NAME).exists():
        return [],None,0
    lower=version+":"+"0"*16
    upper=window_key(version,int(now//1800)*1800)
    with connection(root,timeout=.08,read_only=True) as db:
        where="kind=? AND record_key>=? AND record_key<=?"
        args=("window_settled",lower,upper)
        total=db.execute("SELECT count(*) FROM records WHERE "+where,args).fetchone()[0]
        # substr protects memory even when reading a damaged or foreign database.
        fields="record_key,digest,substr(payload,1,16385)"
        rows=db.execute("SELECT "+fields+" FROM records WHERE "+where+
                        " ORDER BY record_key DESC LIMIT ?",(*args,capacity)).fetchall()
        completed=[decode_window(r,version) for r in reversed(rows)]
        last=completed[-1]["slot"] if completed else -1
        frozen=db.execute("SELECT "+fields+" FROM records WHERE "+where+
                          " ORDER BY record_key DESC LIMIT 1",("window_frozen",lower,upper)).fetchone()
        pending=decode_window(frozen,version) if frozen else None
        if pending and pending["slot"]>last:
            progress=db.execute("SELECT "+fields+" FROM records WHERE kind='window_progress' AND record_key=? ORDER BY seq DESC LIMIT 1",(frozen[0],)).fetchone()
            if progress:
                pending=decode_window(progress,version)
        else:
            pending=None
        return completed,pending,total


def inventory(root):
    """Fixed metadata only; never disclose private payloads."""
    path=Path(root)/NAME
    if not path.exists():
        return {"state":"NOT_CREATED"}
    try:
        with connection(root,read_only=True,timeout=.08) as db:
            counts=dict(db.execute("SELECT kind,count(*) FROM records GROUP BY kind"))
            bars=db.execute("SELECT count(*) FROM crypto_bars").fetchone()[0]
        return {"state":"PERSISTENT_SQLITE","records":counts,"bar_revisions":bars,
                "bytes":path.stat().st_size}
    except (OSError,sqlite3.Error,ValueError) as exc:
        return {"state":"DEFERRED","error_type":type(exc).__name__}
