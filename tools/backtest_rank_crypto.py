import json,sys
sys.path.insert(0,'/home/user/repo')
import trend_rank as R
D={s:dict(v) for s,v in json.load(open(__import__('sys').argv[1])).items()}
days=sorted(set(d for v in D.values() for d in v))
C={s:[] for s in D}
for s,v in D.items():
    last=None
    for d in days:
        last=v.get(d,last);C[s].append(last)
def run(mode,start,end,N=3,cost=25e-4):
    held=[];rets=[];turn=0
    for i,d in enumerate(days):
        if d<start or d>end or i<125: continue
        pnl=0
        if held:
            w=min(0.07,0.2/len(held));pnl=sum(w*(C[s][i]/C[s][i-1]-1) for s in held)
        # decide on close i (applies from next day)
        keep=[];new=[]
        for s in D:
            h=[x for x in C[s][:i+1] if x is not None]
            if len(h)<22 or C[s][i] is None or d<min(D[s]): continue
            hi=max(h[-21:-1]);lo=min(h[-11:-1])
            if s in held:
                if h[-1]>=lo: keep.append(s)
            elif h[-1]>hi: new.append(s)
        if mode=='alpha': order=sorted(new)
        else: order=R.rank(new,{s:[x for x in C[s][:i+1] if x is not None] for s in new},R.CRYPTO_WINDOWS)
        nh=keep+order[:max(0,N-len(keep))]
        w=min(0.07,0.2/max(1,len(nh)));ch=len(set(nh)^set(held));pnl-=ch*w*cost;turn+=ch;held=nh
        rets.append(pnl)
    e=1;pk=1;md=0
    for x in rets:
        e*=1+x;pk=max(pk,e);md=min(md,e/pk-1)
    return round((e-1)*100,1),round(md*100,1),turn
for a,b in [('2021-07-01','2022-12-31'),('2023-01-01','2023-12-31'),('2024-01-01','2024-12-31'),('2025-01-01','9999'),('2021-07-01','9999')]:
    print(a,b,'alpha',run('alpha',a,b),'rank',run('rank',a,b))
