"""Supplemental private AI and immutable archive files; bounded and verified.
No credentials or runtime controls. Never authorize deletion from this export.
"""
import gzip
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from archive_safety import candidate_match,verify_no_credentials

FIXED=('trading_ai_models_v6.json','trading_ai_prospective.json',
       'trading_ai_supervisor.json','paper_research_results.json',
       # Small bot state needed to rebuild a restored bot: 5 % buy halt + peak,
       # trend positions/peaks, shadow/experiment state, execution plans.
       'drawdown_guard.json','stock_trend_paper.json','crypto_trend_paper.json','spy_shelf.json',
       'crypto_experiment_paper.json','trend_shadow.json',
       'trade_plans_v4.json','execution_state_v4_2.json')
MAX_TOTAL=128*1024*1024

def supplemental_candidates(root):
    root=Path(root)
    result=[root/n for n in FIXED if (root/n).is_file() and not (root/n).is_symlink()]
    folder=root/'edge_snapshot_archives'
    if folder.is_dir() and not folder.is_symlink():
        result.extend(p for p in sorted(folder.iterdir())[:256]
                      if p.is_file() and not p.is_symlink() and
                      re.fullmatch(r'snapshots-[a-f0-9]{24}\.jsonl\.gz(?:\.json)?',p.name))
    return result

def add_supplemental(root,output,work,pulse):
    root=Path(root);records=[];excluded=[];used=0
    for source in supplemental_candidates(root):
        name=source.relative_to(root).as_posix()
        size=source.stat().st_size
        if size<1 or used+size>MAX_TOTAL:
            excluded.append({'name':name,'reason':'size_limit'});continue
        temp=Path(work)/'supplemental.tmp'
        writing=False
        try:
            with source.open('rb') as src,temp.open('wb') as dst:
                while True:
                    b=src.read(1024*1024)
                    if not b: break
                    dst.write(b);pulse('supplemental')
                    if dst.tell()>size: raise ValueError('file_changed')
            if temp.stat().st_size!=size: raise ValueError('file_changed')
            verify_no_credentials(temp)
            if name.endswith('.gz'):
                # Archived data is also inspected uncompressed.
                tail=b'';expanded=0
                with gzip.open(temp,'rb') as raw:
                    for b in iter(lambda:raw.read(1024*1024),b''):
                        expanded+=len(b);pulse('supplemental')
                        if expanded>1024*1024*1024 or candidate_match(tail+b) is not None:
                            raise ValueError('archive_scan_blocked')
                        tail=(tail+b)[-1024:]
            digest=hashlib.sha256()
            writing=True
            with temp.open('rb') as src,output.open(name,'w',force_zip64=True) as dst:
                for b in iter(lambda:src.read(1024*1024),b''):
                    digest.update(b);dst.write(b);pulse('supplemental')
            records.append({'name':name,'bytes':size,'sha256':digest.hexdigest()});used+=size
        except (OSError,ValueError,EOFError):
            if writing: raise  # never return ZIP with unmanifested partial member
            excluded.append({'name':name,'reason':'not_verified'})
        finally: temp.unlink(missing_ok=True)
    return records,excluded
