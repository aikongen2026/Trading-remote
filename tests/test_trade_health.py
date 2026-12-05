import unittest
from trade_health import quote_health, bar_health, order_activity, stale_broker_supervision
from datetime import datetime, timezone

class TradeHealthTests(unittest.TestCase):
    def test_quote_book_and_age(self):
        self.assertTrue(quote_health(10, 11, 90, 100, 30)["fresh"])
        for bid, ask, ts in [(11,10,90),(float("nan"),11,90),(10,11,69),(10,11,103),(10,11,None)]:
            self.assertFalse(quote_health(bid,ask,ts,100,30)["fresh"])
    def test_bar_age(self):
        self.assertTrue(bar_health([{"timestamp": 90}],100,60)["fresh"])
        self.assertFalse(bar_health([{"t": 90}],400,60)["fresh"])
        self.assertFalse(bar_health([],400,60)["fresh"])
    def test_order_counts(self):
        rows=[{"id":"1","created_at":90,"filled_at":95,"status":"filled"},{"id":"2","created_at":90,"status":"new"}]
        result=order_activity(rows+rows,100,True)
        self.assertEqual(result["orders_24h"],2)
        self.assertEqual(result["filled_orders_24h"],1)
        self.assertIsNone(order_activity(rows,100,False)["filled_orders_24h"])
    def test_previous_fill(self):
        result=order_activity([{"id":"1","created_at":90,"filled_at":95,"status":"filled"}],100000,True)
        self.assertEqual(result["filled_orders_24h"],0)
        self.assertIsNotNone(result["last_fill_utc"])

    def test_broker_outage_with_unknown_stock(self):
        r=stale_broker_supervision([{"symbol":"AEP","qty":"2"},{"symbol":"BTCUSD","asset_class":"crypto","qty":"1"},{"symbol":"BAD","qty":"x"}])
        self.assertFalse(r["broker_data_fresh"])
        self.assertEqual(r["unknown_positions"],["AEP"])
        self.assertEqual(r["unmanaged_positions"]["AEP"]["protection_status"],"BROKER_DATA_STALE")
        self.assertEqual(r["actions"],{})

    def test_capped_broker_counts_marked_as_lower_bound(self):
        r=order_activity([],100,True,history_may_be_capped=True)
        self.assertTrue(r["history_may_be_capped"])


    def test_crypto_outcomes_use_provenance_and_do_not_require_current_quote(self):
        from unittest.mock import Mock
        from trade_health import submit_crypto_outcomes
        cache=Mock()
        cache.research_bars.side_effect=lambda s,**k:[{'t':'2026-12-05T00:00:00Z','c':100}] if s=='BTC/USD' else []
        worker=Mock()
        worker.submit_periodic.return_value=True
        intelligence=Mock()
        self.assertEqual(submit_crypto_outcomes(worker,intelligence,cache,['BTC/USD','ETH/USD','BTC/USD'],120),1)
        worker.submit_periodic.assert_called_once_with(("learning","CRYPTO","BTC/USD"),30,
            intelligence.update_learning_outcomes,"BTC/USD",100.,bars=[{'t':'2026-12-05T00:00:00Z','c':100}])
        cache.research_bars.assert_any_call('ETH/USD',max_rows=120)

    def test_crypto_audit_reports_thresholds_and_no_authority(self):
        from trade_health import crypto_entry_audit
        states={'BTC/USD':{'market':'CRYPTO','signal':1,'pos_qty':0,'action':'WAIT_SCORE:59/60',
            'debug':{'intel_score':59,'tier_score_threshold':60,'ev_bps':-20,'estimated_rt_cost_bps':59,
                     'quote_fresh':True,'bar_fresh':True,'prob_up_pct':float('nan'),
                     'edge_thresholds':{'minimum_net_edge_bps':20,'calibration_samples':0}}},
            'ETH/USD':{'market':'CRYPTO','signal':1,'pos_qty':1},'AAPL':{'market':'STOCK','signal':1,'pos_qty':0}}
        r=crypto_entry_audit(states)
        self.assertFalse(r['order_authority'])
        self.assertEqual(list(r['candidates']),['BTC/USD'])
        a=r['candidates']['BTC/USD']
        self.assertEqual(a['score_required'],60)
        self.assertEqual(a['action'],'WAIT_SCORE')
        self.assertEqual(a['net_ev_bps'],-20)
        self.assertIsNone(a['direction_probability_pct'])
