import unittest
from v7_candidate_rank_research import compare

DAY = 86400
SPLIT = 10 * DAY

def row(at, symbol, ev, mtf, net, *, score=65):
    return dict(at=at, observed=at-1, symbol=symbol, ev_bps=ev, score=score,
                mtf=mtf, label=None if net is None else
                {'outcome': 'TARGET' if net > 0 else 'STOP', 'net_bps': net})

class RankResearchTests(unittest.TestCase):
    def test_equal_capacity_and_no_backfill(self):
        at = SPLIT + 60
        data = [row(at, 'A', 10, -20, None), row(at, 'B', 9, 20, 8),
                row(at+60, 'C', 100, 100, 1000), row(at+60, 'D', 99, 99, 1000)]
        out = compare(data, SPLIT, SPLIT+1800)
        self.assertEqual(out['periods']['later']['slots'], 1)
        a = out['periods']['later']['policies']['recorded_ev']
        self.assertEqual(a['selected'], 1)
        self.assertEqual(a['missing'], 1)
        self.assertIsNone(a['mean_net_bps'])
        self.assertFalse(out['order_authority'])
        self.assertFalse(out['auto_promotion'])

    def test_mtf_ranking_compares_same_slots(self):
        at = SPLIT+60
        data = [row(at,'A',10,-10,-20), row(at,'B',9,20,10), row(at,'C',8,0,-5)]
        out = compare(data,SPLIT,SPLIT+1800)['periods']['later']
        self.assertEqual(out['policies']['recorded_ev']['mean_net_bps'],-20)
        self.assertEqual(out['policies']['ev_mtf']['mean_net_bps'],10)
        self.assertEqual(out['paired']['ev_mtf']['mean_delta_bps'],30)
        self.assertEqual(out['policies']['ev_mtf']['selected'],1)

    def test_later_labels_do_not_refit_prior(self):
        train=[]
        for day in range(1,7):
            for slot in range(6):
                at=day*DAY+slot*900
                train.extend([row(at,'A',-5,0,15),row(at,'B',10,0,-10)])
        at=SPLIT+60
        later=[row(at,'A',-5,0,-500),row(at,'B',10,0,500)]
        one=compare(train+later,SPLIT,SPLIT+1800)
        two=compare(train+[row(at,'A',-5,0,900),row(at,'B',10,0,-900)],SPLIT,SPLIT+1800)
        self.assertEqual(one['training'],two['training'])
        self.assertEqual(one['periods']['later']['policies']['empirical_ev']['mean_net_bps'],-500)
        self.assertEqual(two['periods']['later']['policies']['empirical_ev']['mean_net_bps'],900)

    def test_incomplete_inputs_and_embargo(self):
        at=SPLIT-60
        data=[row(at,'A',10,0,10),row(at,'B',5,1,10),
              row(SPLIT+60,'X',5,1,5),row(SPLIT+60,'Y',7,2,7)]
        data[-1]['observed']=SPLIT+61
        out=compare(data,SPLIT,SPLIT+1800)
        self.assertEqual(out['periods']['development']['slots'],0)
        self.assertEqual(out['periods']['later']['slots'],0)
        self.assertEqual(out['coverage']['invalid_inputs'],1)
        self.assertEqual(out['coverage']['embargoed_candidates'],2)

    def test_sparse_empirical_bucket_is_unsupported(self):
        data=[row(SPLIT+60,'A',10,0,1),row(SPLIT+60,'B',-5,10,2)]
        out=compare(data,SPLIT,SPLIT+1800)['periods']['later']
        self.assertEqual(out['policies']['empirical_ev']['unsupported_slots'],1)
        self.assertEqual(out['policies']['empirical_ev']['selected'],0)
        self.assertIsNone(out['paired']['empirical_ev']['mean_delta_bps'])

    def test_conflicting_future_labels_do_not_remove_candidate(self):
        at = SPLIT+60
        data = [row(at,'A',10,0,15), row(at,'B',5,0,1), row(at,'A',10,0,-15)]
        out = compare(data,SPLIT,SPLIT+1800)
        self.assertEqual(out['periods']['later']['slots'],1)
        self.assertEqual(out['periods']['later']['policies']['recorded_ev']['selected'],1)
        self.assertEqual(out['periods']['later']['policies']['recorded_ev']['missing'],1)
        self.assertEqual(out['coverage']['conflicting_labels'],1)
