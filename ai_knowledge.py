"""Reviewed, bundled knowledge; no execution of downloaded instructions."""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

PATH=Path(__file__).resolve().parent/'knowledge'/'Trading_Knowledge_V6_2026-12-04.json'

@lru_cache(maxsize=1)
def library():
    with PATH.open('rb') as f:
        raw=f.read(65537)
    if len(raw)>65536:
        raise ValueError('knowledge_size')
    data=json.loads(raw)
    if (data.get('schema')!=1 or data.get('scope')!='PUBLIC_RESEARCH_ONLY' or
            data.get('order_authority') is not False or data.get('auto_promotion') is not False):
        raise ValueError('knowledge_schema')
    sources={s['id']:s for s in data['sources']}
    if len(sources)!=len(data['sources']) or not 1<=len(sources)<=64:
        raise ValueError('knowledge_sources')
    rules=data['rules']
    if len({r['id'] for r in rules})!=len(rules) or not 1<=len(rules)<=64:
        raise ValueError('knowledge_rules')
    for r in rules:
        if not set(r['sources'])<=sources.keys() or len(r['action'])>512:
            raise ValueError('knowledge_rule')
    # Versioned, reviewed thresholds are research only. Do not allow a shared
    # folder or arbitrary source text to change runtime parameters.
    if data['validation']!={'development_fraction':.7,'minimum_development':60,
        'minimum_holdout':30,'minimum_development_days':3,'minimum_holdout_days':2,
        'cost_stress_bps':[10,25]}:
        raise ValueError('knowledge_validation')
    return data,hashlib.sha256(raw).hexdigest()

def metadata():
    data,digest=library()
    return {'version':data['version'],'sha256':digest,'source_count':len(data['sources']),
            'rule_count':len(data['rules']),'source':'reviewed_bundled_copy',
            'onedrive_role':'archive_mirror_not_runtime_database'}

def recommendations(alerts):
    data,_=library()
    return [{'id':r['id'],'action':r['action'],'sources':r['sources']}
            for r in data['rules'] if r['trigger']=='ALWAYS' or r['trigger'] in alerts]
