"""Research-only expected-payoff and support diagnostics.
No order decision, no live brokerage interface, no holdout tuning.
"""
import math
import statistics
from ai_strategy_comparison import stats_for

EXTRA_BPS=25.0
P_MIN=.60
MAX_Z=4.0

def outside_support(model,x):
    # A cheap marginal standardized-distance warning, not FreqAI's
    # multivariate dissimilarity index or a calibrated confidence probability.
    return any(abs(v-m)/s>MAX_Z for v,m,s in zip(x,model['means'],model['scales']))

def development_policy(dev):
    gains=[r[2] for r in dev if r[2]>0]
    losses=[-r[2] for r in dev if r[2]<=0]
    if min(len(gains),len(losses))<10: return None
    gain=statistics.mean(gains);loss=statistics.mean(losses)
    threshold=max(P_MIN,(loss+EXTRA_BPS)/(gain+loss))
    return {'gain_bps':gain,'loss_bps':loss,'positive_count':len(gains),'nonpositive_count':len(losses),
            'extra_cost_bps':EXTRA_BPS,'probability_threshold':threshold,
            'max_standardized_feature_deviation':MAX_Z}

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
            'order_authority':False,'auto_promotion':False,
            'note':'Conditional mean payoff estimated on development only; probabilities uncalibrated. Same held-out 60m marks, no fills. No automatic promotion. Support warning is marginal, not a guarantee.'}
