"""Read-only calibration review, separate from the production probability model."""
import sqlite3
import math
from pathlib import Path
from contextlib import closing
from datetime import datetime, timezone

def calibration_review(root):
    path=Path(root)/'learning_v3.sqlite'
    out={'mode':'SHADOW_ONLY','production_probability_changed':False,'markets':{}}
    if not path.exists():
        return out
    try:
        with closing(sqlite3.connect('file:'+path.as_posix()+'?mode=ro',uri=True,timeout=2)) as db:
            for market in ('STOCK','CRYPTO'):
                rows=db.execute("""SELECT ts,symbol,probability_up,outcome_15m,quote_age_sec FROM decisions
                WHERE market=? AND signal>0 AND event_type='SNAPSHOT' AND outcome_15m IS NOT NULL
                AND probability_up IS NOT NULL AND quote_age_sec BETWEEN 0 AND 20
                ORDER BY id DESC LIMIT 6000""",(market,)).fetchall()
                accepted=[]; last={}
                for ts,sym,p,r,age in reversed(rows):
                    try:
                        d=datetime.fromisoformat(str(ts).replace('Z','+00:00'))
                        if d.tzinfo is None: continue
                        t=d.timestamp(); p=float(p); r=float(r)
                        if not math.isfinite(r) or not 0<=p<=1 or t-last.get(sym,-1e20)<900: continue
                        last[sym]=t; accepted.append((p,float(r>0)))
                    except (ValueError,TypeError,OverflowError): continue
                n=len(accepted)
                out['markets'][market]={'samples':n,'brier':round(sum((p-y)**2 for p,y in accepted)/n,5) if n else None,
                  'observed_up_rate':round(sum(y for p,y in accepted)/n,5) if n else None,
                  'note':'Directional shadow outcomes, not executable returns or target-before-stop probabilities.'}
    except (sqlite3.Error,ValueError,TypeError):
        out['error']='journal_unavailable'
    return out
