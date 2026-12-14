"""Research-only expected-payoff and support diagnostics.
No order decision, no live brokerage interface, no holdout tuning.
"""
import math
import statistics
from ai_strategy_comparison import stats_for

EXTRA_BPS=25.0
P_MIN=.60
MAX_Z=4.0
MAX_DIRECT_ROWS=4096
MAX_DIRECT_FEATURES=16
DIRECT_L2=.04

def support_indices(model,x):
    # Preserve the fixed 4-standard-deviation diagnostic; no test-time
    # threshold fitting or suppression of constant-feature drift.
    return [j for j,(v,m,s) in enumerate(zip(x,model['means'],model['scales']))
            if abs(v-m)/s>MAX_Z]

def outside_support(model,x):
    return bool(support_indices(model,x))

def feature_audit(dev,hold,model,features):
    """Aggregate diagnostics, not raw examples or a learned confidence score."""
    counts=[0]*len(features)
    affected=0
    for row in hold:
        hits=support_indices(model,row[1])
        affected+=bool(hits)
        for j in hits: counts[j]+=1
    detail={}
    for j,name in enumerate(features):
        values=[r[1][j] for r in dev]
        low,high=min(values),max(values)
        detail[name]={'development_constant':low==high,
                      'development_scale':round(model['scales'][j],8),
                      'holdout_outside_4sigma':counts[j]}
    return {'development':len(dev),'holdout':len(hold),'outside_any':affected,
            'features':detail,'threshold_stddev':MAX_Z,
            'note':'Marginal warnings can overlap. Constant variables are diagnosed, not ignored. No auto-promotion.'}

def development_policy(dev):
    gains=[r[2] for r in dev if r[2]>0]
    losses=[-r[2] for r in dev if r[2]<=0]
    if min(len(gains),len(losses))<10: return None
    gain=statistics.mean(gains);loss=statistics.mean(losses)
    threshold=max(P_MIN,(loss+EXTRA_BPS)/(gain+loss))
    return {'gain_bps':gain,'loss_bps':loss,'positive_count':len(gains),'nonpositive_count':len(losses),
            'extra_cost_bps':EXTRA_BPS,'probability_threshold':threshold,
            'max_standardized_feature_deviation':MAX_Z}

def direct_payoff(dev,hold,p,model,policy):
    """Fit expected net bps on the same earlier samples, not the holdout.

    Fixed L2 regression of payoff magnitude complements the existing binary
    classifier. The bounded covariance matrix avoids storing an extra design
    matrix or introducing a new dependency. No change to order admission.
    """
    result={'order_authority':False,'auto_promotion':False}
    if max(len(dev),len(hold))>MAX_DIRECT_ROWS:
        return {**result,'state':'BUDGET_LIMIT'}
    d=len(model['means'])
    if not 1<=d<=MAX_DIRECT_FEATURES or len(model['scales'])!=d:
        return {**result,'state':'BUDGET_LIMIT'}
    if len(p)!=len(hold) or not dev or not hold:
        return {**result,'state':'INVALID_INPUT'}
    def finite(v):
        return type(v) in (float,int) and math.isfinite(v)
    if (not all(finite(m) and finite(s) and s>0 for m,s in zip(model['means'],model['scales']))
            or not all(finite(v) and 0<=v<=1 for v in p)):
        return {**result,'state':'INVALID_INPUT'}
    def normalize(x):
        return [max(-5.,min(5.,(v-m)/s)) for v,m,s in zip(x,model['means'],model['scales'])]
    n=len(dev);sx=[0.]*d;sy=0.;sxy=[0.]*d
    xx=[[0.]*d for _ in range(d)]
    for r in dev:
        x,y=r[1],r[2]
        if len(x)!=d or not all(finite(v) for v in x) or not finite(y) or abs(y)>100000:
            return {**result,'state':'INVALID_INPUT'}
        z=normalize(x);sy+=y
        for i,v in enumerate(z):
            sx[i]+=v;sxy[i]+=v*y
            for j in range(i+1): xx[i][j]+=v*z[j]
    mx=[v/n for v in sx];my=sy/n
    a=[[xx[max(i,j)][min(i,j)]/n-mx[i]*mx[j]+(DIRECT_L2 if i==j else 0.)
        for j in range(d)] for i in range(d)]
    b=[sxy[i]/n-mx[i]*my for i in range(d)]
    # Solve the small positive definite ridge system with pivoting.
    for i in range(d):
        k=max(range(i,d),key=lambda j:abs(a[j][i]))
        if abs(a[k][i])<1e-12:return {**result,'state':'NUMERICAL_FAILURE'}
        a[i],a[k]=a[k],a[i];b[i],b[k]=b[k],b[i]
        pivot=a[i][i]
        a[i]=[v/pivot for v in a[i]];b[i]/=pivot
        for j in range(d):
            if j==i:continue
            scale=a[j][i]
            a[j]=[v-scale*w for v,w in zip(a[j],a[i])];b[j]-=scale*b[i]
    bias=my-sum(v*w for v,w in zip(mx,b))
    if not all(finite(v) for v in [bias,*b]):return {**result,'state':'NUMERICAL_FAILURE'}
    gain=policy['gain_bps'];loss=policy['loss_bps'];rows=[];sd=sc=sb=0.
    for r,prob in zip(hold,p):
        x,y=r[1],r[2]
        if len(x)!=d or not all(finite(v) for v in x) or not finite(y) or abs(y)>100000:
            return {**result,'state':'INVALID_INPUT'}
        pred=bias+sum(v*w for v,w in zip(normalize(x),b))
        conditional=prob*gain-(1-prob)*loss
        sd+=(pred-y)**2;sc+=(conditional-y)**2;sb+=(my-y)**2
        rows.append({'t':r[0],'net':y,'direct':prob>=P_MIN and pred>EXTRA_BPS and not outside_support(model,x)})
    return {**result,'state':'EXPLORATORY_HOLDOUT','common_labeled':len(rows),
            'model':{'bias':bias,'weights':b,'l2':DIRECT_L2},
            'rmse_bps':round(math.sqrt(sd/len(rows)),3),
            'conditional_rmse_bps':round(math.sqrt(sc/len(rows)),3),
            'baseline_rmse_bps':round(math.sqrt(sb/len(rows)),3),
            'policy':stats_for(rows,'direct'),
            'note':'Same earlier features and later labels; expected net regression retains the probability, support and cost-stress checks. Not execution evidence.'}

def evaluate(dev,hold,p,model):
    policy=development_policy(dev)
    if policy is None or not hold:return {'state':'INSUFFICIENT_EVIDENCE','order_authority':False}
    threshold=policy['probability_threshold']
    paired=[]
    for r,prob in zip(hold,p):
        ood=outside_support(model,r[1])
        paired.append({'t':r[0],'net':r[2],'p':prob,'ood':ood,'fixed':prob>=P_MIN,
                       'payoff':prob>=threshold,'payoff_supported':prob>=threshold and not ood})
    policies={k:stats_for(paired,k) for k in ('fixed','payoff','payoff_supported')}
    bins=[]
    for i in range(5):
        lo=i/5;hi=(i+1)/5
        rows=[r for r in paired if lo<=r['p'] and (r['p']<hi or (i==4 and r['p']==1))]
        if rows:
            bins.append({'bin_start':lo,'bin_end':hi,'count':len(rows),
                         'mean_probability':round(statistics.mean(r['p'] for r in rows),4),
                         'observed_positive_fraction':round(sum(r['net']>0 for r in rows)/len(rows),4),
                         'mean_net_mark_bps':round(statistics.mean(r['net'] for r in rows),3)})
    return {'state':'EXPLORATORY_HOLDOUT','development_policy':policy,'common_labeled':len(paired),
            'outside_support_count':sum(r['ood'] for r in paired),'policies':policies,'calibration_bins':bins,
            'direct_payoff':direct_payoff(dev,hold,p,model,policy),
            'order_authority':False,'auto_promotion':False,
            'note':'Conditional mean payoff estimated on development only; probabilities uncalibrated. Same held-out 60m marks, no fills. No automatic promotion. Support warning is marginal, not a guarantee.'}
