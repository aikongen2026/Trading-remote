import json,sys,math
sys.path.insert(0,'/home/user/repo')
import trend_rank as R
B={s:dict(v) for s,v in json.load(open(__import__('sys').argv[1])).items()}
ETF=set('SPY EFA EWJ EWG EWU EWC EWA EWZ EEM FXI INDA GLD SLV TLT IEF DBC VNQ USO UUP'.split())
days=sorted(set(d for d in B['SPY']))
ix={d:i for i,d in enumerate(days)}
# aligned close arrays (ffill)
C={}
for s,v in B.items():
    last=None;a=[]
    for d in days:
        last=v.get(d,last);a.append(last)
    C[s]=a
syms=[s for s in C if s!='SHY']
def hist(s,i):
    a=C[s][:i+1]
    return [x for x in a if x is not None]
def sma(a,n): return sum(a[-n:])/n if len(a)>=n else None
def eligible(i):
    spy=hist('SPY',i);m=sma(spy,200)
    on = m is not None and spy[-1]>m
    out=[]
    for s in syms:
        h=hist(s,i)
        if C[s][i] is None: continue
        if s in ETF:
            m2=sma(h,200)
        elif on: m2=sma(h,100)
        else: continue
        if m2 is not None and h[-1]>m2: out.append(s)
    return out,on
def run(mode,N=10,start='2021-06-01',end='9999',cost=5e-4):
    held=[];eq=1.0;curve=[];turn=0;prev=None
    wk=None;rets=[]
    for i,d in enumerate(days):
        if d<start or d>end: continue
        # daily pnl on holdings from prev close
        if held and i>0:
            w=min(0.02,0.2/len(held))
            pnl=sum(w*(C[s][i]/C[s][i-1]-1) for s in held if C[s][i-1] and C[s][i])
        else: pnl=0
        rets.append(pnl)
        iw=__import__('datetime').date.fromisoformat(d).isocalendar()[:2]
        if iw!=wk:
            wk=iw
            el,on=eligible(i)
            keep=[s for s in held if s in el]
            spy=hist('SPY',i)
            new=[s for s in el if s not in keep]
            if mode=='alpha': order=sorted(new)
            elif mode=='rank': order=R.rank(new,{s:hist(s,i) for s in new},spy)
            elif mode=='mom': order=sorted(new,key=lambda s:(-(hist(s,i)[-1]/hist(s,i)[-253]-1) if len(hist(s,i))>253 else 9,s))
            elif mode=='excess': # unadjusted
                def f(s):
                    h=hist(s,i);r=[h[-1]/h[-n-1]-spy[-1]/spy[-n-1] for n in (63,126,252) if len(h)>n and len(spy)>n]
                    return -sum(r)/len(r) if r else 9
                order=sorted(new,key=lambda s:(f(s),s))
            if mode=='dilute': nh=el
            else: nh=keep+order[:max(0,N-len(keep))]
            ch=len(set(nh)^set(held))
            w=min(0.02,0.2/max(1,len(nh)))
            rets[-1]-=ch*w*cost
            turn+=ch
            held=nh
    r=rets;eqv=1;pk=1;mdd=0
    for x in r:
        eqv*=1+x;pk=max(pk,eqv);mdd=min(mdd,eqv/pk-1)
    yrs=len(r)/252
    return dict(mode=mode,ret=round((eqv-1)*100,2),cagr=round((eqv**(1/yrs)-1)*100,2),mdd=round(mdd*100,2),trades=turn)
periods=[('2021-06-01','2022-12-31'),('2023-01-01','2023-12-31'),('2024-01-01','2024-12-31'),('2025-01-01','9999'),('2021-06-01','9999')]
for st,en in periods:
    print(st,en)
    for m in ['alpha','mom','excess','rank','dilute']:
        print('  ',run(m,start=st,end=en))

print('---- variants')
def mk(ws,skip=0,vol=False,excess=False):
    def f(s,i,spy):
        h=hist(s,i);r=[]
        for n in ws:
            if len(h)>n+skip and len(spy)>n+skip:
                a=h[-1-skip]/h[-n-1]-1
                if excess:a-=spy[-1-skip]/spy[-n-1]-1
                r.append(a)
        if len(r)<len(ws): return None
        v=sum(r)/len(r)
        if vol:
            x=h[-64:];rr=[x[k]/x[k-1]-1 for k in range(1,len(x))]
            m=sum(rr)/len(rr);sd=max(0.05,(sum((q-m)**2 for q in rr)/(len(rr)-1))**.5*252**.5)
            v/=sd
        return v
    return f
VAR={'12m':mk((252,)),'12m-1m':mk((252,),skip=21),'6m':mk((126,)),'6+12m':mk((126,252)),'3/6/12':mk((63,126,252)),'6+12 vol':mk((126,252),vol=True),'6+12 exc':mk((126,252),excess=True)}
def run2(f,N,start,end,cost=5e-4):
    global run
    import types
    held=[];wk=None;rets=[];turn=0
    for i,d in enumerate(days):
        if d<start or d>end: continue
        pnl=0
        if held and i>0:
            w=min(0.02,0.2/len(held));pnl=sum(w*(C[s][i]/C[s][i-1]-1) for s in held if C[s][i-1] and C[s][i])
        rets.append(pnl)
        iw=__import__('datetime').date.fromisoformat(d).isocalendar()[:2]
        if iw!=wk:
            wk=iw;el,on=eligible(i);keep=[s for s in held if s in el];spy=hist('SPY',i)
            new=[s for s in el if s not in keep]
            sc={s:f(s,i,spy) for s in new}
            order=sorted(new,key=lambda s:(sc[s] is None,-(sc[s] or 0),s))
            nh=keep+order[:max(0,N-len(keep))]
            w=min(0.02,0.2/max(1,len(nh)));rets[-1]-=len(set(nh)^set(held))*w*cost;turn+=len(set(nh)^set(held));held=nh
    e=1;pk=1;md=0
    for x in rets:
        e*=1+x;pk=max(pk,e);md=min(md,e/pk-1)
    return round((e-1)*100,2),round(md*100,2)
for N in (10,6):
  print('N',N)
  for name,f in VAR.items():
    print(f'{name:10}',[run2(f,N,a,b)[0] for a,b in periods],'mdd',run2(f,N,*periods[-1])[1])
