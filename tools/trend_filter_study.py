"""Offline study behind docs/TREND_FILTER_VOLATILITET_2026-12-18.md. Research only: no orders, no state.

Usage: python tools/trend_filter_study.py bars.json
bars.json = {symbol: [[YYYY-MM-DD, close], ...]} of adjusted daily closes (Alpaca data API),
stocks/ETFs from 2016, crypto from 2021. Prints (1) forward returns by candidate category
and (2) portfolio backtests of the trend engines with account-level 20 % sleeves,
with and without the crypto 200-day entry filter and volatility-scaled entry size.
Needs pandas and numpy (not part of the bot's runtime requirements).
"""
import json, numpy as np, pandas as pd
import sys
raw=json.load(open(sys.argv[1]))
ETFS=['SPY','EFA','EWJ','EWG','EWU','EWC','EWA','EEM','FXI','INDA','EWZ','GLD','SLV','TLT','IEF','DBC','VNQ','USO','UUP']
CR=['BTC/USD','ETH/USD','SOL/USD','XRP/USD','DOGE/USD','LINK/USD','AVAX/USD','LTC/USD','BCH/USD','DOT/USD','UNI/USD','AAVE/USD']
def frame(syms):
    return pd.DataFrame({s:pd.Series(dict(raw[s])) for s in syms if s in raw}).sort_index().set_axis(lambda x: x,axis=0) if False else pd.DataFrame({s:pd.Series(dict(raw[s])) for s in syms if s in raw}).sort_index()
st=[s for s in raw if '/' not in s and s!='SHY']
S=frame(st); S.index=pd.to_datetime(S.index)
C=frame(CR); C.index=pd.to_datetime(C.index)
H=[1,3,7,14,30,60]
def fwd(P,h): return P.shift(-h)/P-1
# ---------- 1) rejected-buy study ----------
def study_stocks():
    sma100=S.rolling(100).mean(); sma200=S.rolling(200).mean()
    spyon=(S['SPY']>sma200['SPY'])
    wk=S.index.to_series().groupby([S.index.isocalendar().year,S.index.isocalendar().week]).first()
    rows=[]
    for d in wk.values:
        i=S.index.get_loc(d)
        if i<201: continue
        # signal from previous close (as engine), forward from previous close day too
        j=i-1; dd=S.index[j]
        for s in S.columns:
            p=S.iloc[j][s]
            if np.isnan(p): continue
            if s in ETFS:
                ok = p>sma200.iloc[j][s]; cat='ETF_pass' if ok else 'ETF_below200'
            else:
                if np.isnan(sma100.iloc[j][s]): continue
                above=p>sma100.iloc[j][s]
                if above and spyon.iloc[j]: cat='STOCK_pass'
                elif above: cat='STOCK_blocked_by_SPY_regime'
                elif spyon.iloc[j]: cat='STOCK_below100'
                else: cat='STOCK_below100_regimeoff'
            r={'date':dd,'sym':s,'cat':cat}
            for h in H:
                if j+h<len(S): r[f'f{h}']=S.iloc[j+h][s]/p-1
            rows.append(r)
    return pd.DataFrame(rows)
def study_crypto():
    sma200=C.rolling(200).mean(); hi=C.shift(1).rolling(20).max(); lo=C.shift(1).rolling(10).min()
    rows=[]
    for j in range(201,len(C)):
        dd=C.index[j]
        for s in C.columns:
            p=C.iloc[j][s]
            if np.isnan(p) or np.isnan(hi.iloc[j][s]) or np.isnan(sma200.iloc[j][s]): continue
            if p>hi.iloc[j][s]:
                cat='BRK_pass' if p>sma200.iloc[j][s] else 'BRK_blocked_by_SMA200'
            else: continue
            r={'date':dd,'sym':s,'cat':cat}
            for h in H:
                if j+h<len(C): r[f'f{h}']=C.iloc[j+h][s]/p-1
            rows.append(r)
    return pd.DataFrame(rows)
def summ(df,label):
    print('\n==',label)
    for per,(a,b) in {'ALL':('2016','2027'),'IS<=2022':('2016','2022-12-31'),'OOS2023+':('2023','2027')}.items():
        d=df[(df.date>=a)&(df.date<=b)]
        print(f'-- {per}')
        out=[]
        for cat,g in d.groupby('cat'):
            row={'cat':cat,'n':len(g)}
            for h in H:
                x=g[f'f{h}'].dropna(); row[f'm{h}%']=round(100*x.mean(),2) if len(x) else None
            row['hit14%']=round(100*(g['f14'].dropna()>0).mean(),0)
            out.append(row)
        print(pd.DataFrame(out).to_string(index=False))

def run(P, kind, volmode=None, volref=None, regime=True, c200=False, cn=200, btcgate=False, side_bp=5.0, mkt_vol=None, lag=0):
    """Return daily account-equity return series (account normalised to 1 at start).
    Engine rules: decisions use previous close, fill at decision-day close (conservative lag).
    stocks: weekly decision; ETF>SMA200; stock>SMA100 and SPY>SMA200. Not resized after entry.
    crypto: daily 20d breakout / 10d low exit. Sizing min(per, total/N) of equity; vol scaling only shrinks."""
    per,total=(0.02,0.20) if kind=='stocks' else (0.07,0.20)
    cost=side_bp/1e4
    idx=P.index; px=P.values; cols=list(P.columns); k={s:i for i,s in enumerate(cols)}
    sma100=P.rolling(100).mean().values; sma200=P.rolling(200).mean().values
    hi=P.shift(1).rolling(20).max().values; lo=P.shift(1).rolling(10).min().values
    ret=P.pct_change(); vol=(ret.rolling(20).std()*np.sqrt(365 if kind=='crypto' else 252)).values
    spy_vol=None
    if kind=='stocks':
        spy=P['SPY']; spyon=(spy>spy.rolling(200).mean()).values
        spyvol=(spy.pct_change().rolling(20).std()*np.sqrt(252)).values
    else: spyvol=None
    smac=P.rolling(cn).mean().values
    btc=(P['BTC/USD']>P['BTC/USD'].rolling(cn).mean()).values if 'BTC/USD' in P else None
    qty=np.zeros(len(cols)); cash=1.0; eq=[]; last_week=None; ntr=0
    out=np.full(len(idx),np.nan); start=None
    wk=idx.isocalendar()
    for i in range(len(idx)):
        row=np.nan_to_num(px[i]); 
        val=cash+float(np.nansum(qty*row))
        decide=False
        if kind=='stocks':
            w=(wk.year.iloc[i],wk.week.iloc[i])
            if w!=last_week and i>=201: decide=True; last_week=w
        else: decide=i>=201
        if decide:
            j=i-1
            held=set(np.nonzero(qty>0)[0])
            want=set()
            for s,c in enumerate(cols):
                p=px[j][c] if False else px[j][s]
                if np.isnan(p): 
                    if s in held: want.add(s)
                    continue
                if kind=='stocks':
                    if cols[s] in ETFS: ok=p>sma200[j][s] if not np.isnan(sma200[j][s]) else False
                    else: ok=(not np.isnan(sma100[j][s])) and p>sma100[j][s] and (spyon[j] if regime else True)
                else:
                    if s in held: ok=p>=lo[j][s]
                    else:
                        ok=(not np.isnan(hi[j][s])) and p>hi[j][s]
                        if ok and c200 and not (p>smac[j][s]): ok=False
                        if ok and btcgate and not btc[j]: ok=False
                if ok: want.add(s)
            fp=px[i-1] if lag==0 else px[i]
            for s in held-want:
                if np.isnan(fp[s]): continue
                cash+=qty[s]*fp[s]*(1-cost); qty[s]=0; ntr+=1
            keep=held&want
            new=sorted(want-held)
            n=len(want)
            if new:
                val=cash+float(np.nansum(qty*np.nan_to_num(px[i])))
                held_val=float(np.nansum(qty*np.nan_to_num(px[i])))
                left=total*val-held_val
                slot=min(per*val,total*val/max(1,n))
                for s in new:
                    if np.isnan(fp[s]): continue
                    amt=slot
                    if volmode=='name' and not np.isnan(vol[i-1][s]) and vol[i-1][s]>0:
                        amt*=min(1.0,volref/vol[i-1][s])
                    elif volmode=='market' and spyvol is not None and not np.isnan(spyvol[i-1]):
                        amt*=min(1.0,volref/spyvol[i-1])
                    elif volmode=='mkt_crypto' and not np.isnan(mkt_vol[i-1]):
                        amt*=min(1.0,volref/mkt_vol[i-1])
                    amt=min(amt,left)
                    if amt<10*1e-0/1e4*0+0.0001: continue
                    cash-=amt; qty[s]+=amt*(1-cost)/fp[s]; left-=amt; ntr+=1
        out[i]=cash+float(np.nansum(qty*np.nan_to_num(px[i])))
    s=pd.Series(out,index=idx).dropna()
    return s,ntr
def stats(s,label,a=None,b=None):
    s=s[a:b] if a else s
    r=s.pct_change().dropna(); yrs=(s.index[-1]-s.index[0]).days/365.25
    ann=(s.iloc[-1]/s.iloc[0])**(1/yrs)-1; dd=(s/s.cummax()-1).min()
    sh=r.mean()/r.std()*np.sqrt(365 if len(s)/yrs>300 else 252) if r.std()>0 else 0
    return dict(label=label,ann_pct=round(100*ann,3),maxdd_pct=round(100*dd,3),sharpe=round(sh,2),worst_day_pct=round(100*r.min(),3),ret_dd=round(ann/abs(dd),2) if dd else None)

def main():
    a = study_stocks(); summ(a, 'AKSJER/ETF ukentlig')
    b = study_crypto(); summ(b, 'KRYPTO daglige 20d-brudd')
    mv = C['BTC/USD'].pct_change().rolling(20).std() * np.sqrt(365)
    periods = {'ALL': (None, None), 'IS 2017-2022': ('2017', '2022'), 'OOS 2023-2026': ('2023', '2027')}
    stocks_cfg = [('baseline', {}), ('ingen SPY-regime', dict(regime=False)),
                  ('vol/navn ref30%', dict(volmode='name', volref=0.30)),
                  ('vol/marked SPY ref15%', dict(volmode='market', volref=0.15)),
                  ('vol/marked SPY ref20%', dict(volmode='market', volref=0.20))]
    crypto_cfg = [('baseline', {}), ('coin>SMA100', dict(c200=True, cn=100)), ('coin>SMA200', dict(c200=True, cn=200)),
                  ('coin>SMA250', dict(c200=True, cn=250)), ('BTC>SMA200 gate', dict(btcgate=True, cn=200)),
                  ('coin>SMA200+vol60', dict(c200=True, volmode='name', volref=0.6))]
    for title, P, kind, cfg, sides in (('AKSJER/ETF', S, 'stocks', stocks_cfg, (5.0, 15.0)),
                                        ('KRYPTO', C, 'crypto', crypto_cfg, (25.0, 50.0))):
        for side in sides:
            print(f'\n#### {title} side-kost {side}bp')
            res = {l: run(P, kind, side_bp=side, **kw)[0] for l, kw in cfg}
            for name, (x, y) in periods.items():
                print('--', name)
                print(pd.DataFrame([stats(s, l, x, y) for l, s in res.items()]).to_string(index=False))


if __name__ == '__main__':
    main()
