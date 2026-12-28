"""Offline evidence-ZIP verification. No broker, network or live restore.

Extract one allowlisted database at a time into a fresh temporary directory;
verify authenticated manifest bytes and full SQLite integrity, then discard
the temporary copy. A redacted/excluded archive is not an exact original.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import zipfile

REQUIRED={'learning_v3.sqlite','runtime_audit.sqlite','broker_history.sqlite','alpaca_edge_v49.sqlite'}
OPTIONAL={'market_discovery.sqlite','research_archive.sqlite'}
SUPPLEMENTAL={'trading_ai_models_v6.json','trading_ai_prospective.json',
              'trading_ai_supervisor.json','paper_research_results.json',
              'drawdown_guard.json','stock_trend_paper.json','crypto_trend_paper.json','spy_shelf.json',
              'crypto_experiment_paper.json','trend_shadow.json',
              'trade_plans_v4.json','execution_state_v4_2.json'}
MAX_DB=2*1024**3
# Same narrow raw-member contract as the extended encrypted exporter.
MAX_EXTENDED_LEARNING_DB_BYTES=5*1024**3
MAX_SUPPLEMENTAL=128*1024**2
MAX_MANIFEST=1024**2


def unique_object(pairs):
    result={}
    for k,v in pairs:
        if k in result:raise ValueError('duplicate_manifest_key')
        result[k]=v
    return result


def supplemental_name(name):
    return name in SUPPLEMENTAL or bool(re.fullmatch(
        r'edge_snapshot_archives/snapshots-[a-f0-9]{24}\.jsonl\.gz(?:\.json)?',name))


def verify_evidence_zip(path):
    with zipfile.ZipFile(path,'r') as archive:
        infos=archive.infolist()
        if len(infos)>len(REQUIRED)+len(OPTIONAL)+len(SUPPLEMENTAL)+257:
            raise ValueError('archive_member_budget')
        by_name={i.filename:i for i in infos}
        if len(by_name)!=len(infos) or 'manifest.json' not in by_name:
            raise ValueError('duplicate_or_missing_manifest')
        if by_name['manifest.json'].file_size>MAX_MANIFEST:
            raise ValueError('manifest_budget')
        manifest=json.loads(archive.read('manifest.json'),object_pairs_hook=unique_object)
        if (not isinstance(manifest,dict) or manifest.get('mode')!='PAPER' or
            manifest.get('format') not in ('tradingbot-paper-evidence-v1','tradingbot-paper-evidence-v2') or
            manifest.get('retention_deletion_authorized') is not False or
            type(manifest.get('exact_logical_restore')) is not bool):
            raise ValueError('manifest_contract')
        databases=manifest.get('files')
        supplemental=manifest.get('supplemental_files',[])
        excluded=manifest.get('supplemental_excluded',[])
        redactions=manifest.get('credential_redactions',{})
        if not isinstance(databases,list) or not isinstance(supplemental,list) or not isinstance(excluded,list) or not isinstance(redactions,dict):
            raise ValueError('manifest_shape')
        if manifest['exact_logical_restore'] and (excluded or redactions):
            raise ValueError('contradictory_restore_claim')
        entries={};db_names=set();extra_bytes=0
        for is_db,rows in ((True,databases),(False,supplemental)):
            for row in rows:
                if not isinstance(row,dict):raise ValueError('manifest_entry')
                name=row.get('name');size=row.get('bytes');digest=row.get('sha256')
                if (not isinstance(name,str) or name in entries or type(size) is not int or size<=0 or
                    not isinstance(digest,str) or not re.fullmatch('[a-f0-9]{64}',digest)):
                    raise ValueError('manifest_entry')
                if is_db:
                    db_limit = (MAX_EXTENDED_LEARNING_DB_BYTES
                                if manifest['format']=='tradingbot-paper-evidence-v2' and name=='learning_v3.sqlite'
                                else MAX_DB)
                    if name not in REQUIRED|OPTIONAL or size>db_limit:raise ValueError('database_allowlist')
                    if name=='research_archive.sqlite' and manifest['format'].endswith('v1'):
                        raise ValueError('archive_profile')
                    db_names.add(name)
                else:
                    if not manifest['format'].endswith('v2') or not supplemental_name(name):
                        raise ValueError('supplemental_allowlist')
                    extra_bytes+=size
                    if extra_bytes>MAX_SUPPLEMENTAL:raise ValueError('supplemental_budget')
                if name not in by_name or by_name[name].file_size!=size:
                    raise ValueError('member_size_or_presence')
                entries[name]=(size,digest,is_db)
        if not REQUIRED<=db_names or set(by_name)!=set(entries)|{'manifest.json'}:
            raise ValueError('archive_coverage')
        checked=[]
        with tempfile.TemporaryDirectory(prefix='tradingbot-offline-verify-') as tmp:
            for name,(expected,digest,is_db) in entries.items():
                h=hashlib.sha256();total=0
                db_path=Path(tmp)/'verify.sqlite'
                with archive.open(name,'r') as source:
                    out=db_path.open('xb') if is_db else None
                    try:
                        for chunk in iter(lambda:source.read(1024*1024),b''):
                            total+=len(chunk)
                            if total>expected:raise ValueError('member_size')
                            h.update(chunk)
                            if out:out.write(chunk)
                    finally:
                        if out:out.close()
                if total!=expected or h.hexdigest()!=digest:raise ValueError('member_hash')
                if is_db:
                    with closing(sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
                        db.execute('PRAGMA query_only=ON')
                        db.execute('PRAGMA trusted_schema=OFF')
                        db.execute('PRAGMA cache_size=-4096')
                        db.execute('PRAGMA mmap_size=0')
                        if db.execute('PRAGMA integrity_check').fetchone()!=('ok',):
                            raise ValueError('sqlite_integrity')
                    db_path.unlink()
                checked.append(name)
        return {'state':'EVIDENCE_ZIP_VERIFIED','database_count':len(db_names),
                'supplemental_count':len(checked)-len(db_names),
                'exact_logical_restore':manifest['exact_logical_restore'],
                'redacted_database_count':len(redactions),'excluded_file_count':len(excluded),
                'remote_readback_verified':False,'retention_deletion_authorized':False,
                'live_restore_performed':False}
