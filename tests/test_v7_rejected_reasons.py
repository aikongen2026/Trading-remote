"""Explain rejected opportunity evidence without bypassing protections."""
import unittest
from tests.test_decision_evidence import NOW,row
from decision_evidence import review_rows

class RejectionReasonTests(unittest.TestCase):
    def test_confirmation_and_edge_have_separate_nonoverlapping_marks(self):
        rows=[row(1,minutes=360,action='WAIT_ENTRY_CONFIRMATION',outcome_60m=None),
              row(2,minutes=359,action='WAIT_EDGE:99%/500bp',outcome_60m=.5),
              row(3,minutes=240,action='WAIT_SCORE:64/67',outcome_60m=.003),
              row(4,minutes=120,action='WAIT_EDGE_tp_before_sl+negative_ev',outcome_60m=-.001)]
        r=review_rows(rows,asof=NOW)['rejected_reasons']
        g=r['groups']
        self.assertEqual(g['STOCK:CONFIRMATION']['selected'],1)
        self.assertEqual(g['STOCK:CONFIRMATION']['missing'],1)
        self.assertEqual(g['STOCK:SCORE']['mean_net_mark_bps'],20.)
        self.assertEqual(g['STOCK:EDGE']['selected'],1)
        self.assertEqual(g['STOCK:EDGE']['mean_net_mark_bps'],-20.)
        self.assertFalse(r['order_authority'])

    def test_data_risk_and_mixed_size_reasons_are_not_counterfactual_profit(self):
        rows=[row(1,symbol='AAPL',action='QUOTE_STALE',quote_age_sec=999,outcome_60m=.5),
              row(2,symbol='MSFT',action='WAIT_BROKER_DATA',outcome_60m=.5),
              row(3,symbol='SPY',action='MAX_POSITIONS',outcome_60m=.5),
              row(4,symbol='QQQ',action='WAIT_EDGE_negative_ev+size',outcome_60m=.5)]
        r=review_rows(rows,asof=NOW)['rejected_reasons']['groups']
        self.assertEqual(r['STOCK:DATA']['observed'],2)
        self.assertEqual(r['STOCK:DATA']['invalid_inputs'],1)
        self.assertEqual(r['STOCK:PROTECTION']['observed'],2)
        self.assertEqual(r['STOCK:DATA']['labeled'],0)
        self.assertEqual(r['STOCK:PROTECTION']['labeled'],0)
        self.assertIsNone(r['STOCK:PROTECTION']['mean_net_mark_bps'])

    def test_held_or_unmatured_rows_cannot_be_claimed_as_missed_entries(self):
        rows=[row(1,action='WAIT_SCORE',position_qty=1),
              row(2,symbol='SPY',action='WAIT_SCORE',minutes=10),
              row(3,symbol='MSFT',action='WAIT_UNKNOWN_PRIVATE_TEXT',outcome_60m=.5)]
        r=review_rows(rows,asof=NOW)['rejected_reasons']
        self.assertEqual(r['groups']['STOCK:SCORE']['invalid_inputs'],1)
        self.assertEqual(r['groups']['STOCK:SCORE']['selected'],0)
        self.assertEqual(r['groups']['STOCK:OTHER_WAIT']['labeled'],0)
        self.assertNotIn('PRIVATE_TEXT',str(r))
