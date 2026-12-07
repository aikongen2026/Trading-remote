"""The world panel and engine quote status must use the same observation."""
import copy
import unittest
from datetime import datetime, timezone
from trade_health import crypto_display_snapshot

NOW=1796673600.
def stamp(t):return datetime.fromtimestamp(t,timezone.utc).isoformat()
def state(age=2,bid=99.,ask=100.,fresh=True):
    return {'market':'CRYPTO','bid':bid,'ask':ask,'quote_time':stamp(NOW-age),
            'debug':{'quote_fresh':fresh,'quote_fresh_limit_sec':30}}
def world():
    return {'asof':stamp(NOW-120),'source_health':{'crypto_analysis':'OK'},
        'crypto':{'configured_count':2,'displayed_count':2,'fresh_quotes':2,'complete_returns':2,
                  'market':{'BTCUSD':{'fresh':True,'quote_asof':stamp(NOW-40),
                                     'return_state':'OK','return_15m':.5},
                            'XRPUSD':{'fresh':True,'return_state':'OK','return_15m':-.25}}}}
class CryptoDisplayTests(unittest.TestCase):
    def test_missing_engine_quote_replaces_stale_display_claim(self):
        w=world();h={'crypto_analysis':'OK','crypto_stream':'CONNECTED:2/2'}
        states={'BTC/USD':state(),'XRP/USD':{'market':'CRYPTO','debug':{'quote_fresh':False}}}
        original=copy.deepcopy((w,h,states))
        out,health=crypto_display_snapshot(w,h,states,NOW)
        self.assertEqual((w,h,states),original)
        self.assertEqual(out['crypto']['fresh_quotes'],1)
        self.assertEqual(out['crypto']['complete_returns'],2)
        self.assertEqual(health['crypto_analysis'],'DEGRADED:QUOTE_COVERAGE:1/2')
        self.assertEqual(out['source_health']['crypto_analysis'],health['crypto_analysis'])
        self.assertEqual(health['crypto_stream'],'CONNECTED:2/2')
        self.assertIsNone(out['crypto']['market']['XRPUSD']['quote_asof'])
        self.assertEqual(out['crypto']['market']['XRPUSD']['return_15m'],-.25)
    def test_fresh_actual_quote_and_old_return_context(self):
        w=world()
        out,h=crypto_display_snapshot(w,{}, {'BTC/USD':state(),'XRP/USD':state(3)},NOW)
        self.assertEqual(h['crypto_analysis'],'OK')
        self.assertEqual(out['crypto']['market']['XRPUSD']['quote_asof'],stamp(NOW-3))
        self.assertEqual(out['asof'],w['asof'])
    def test_age_crossed_book_missing_limit_and_false_flag_never_fresh(self):
        for s in (state(31),state(-3),state(bid=101.),state(fresh=False),
                  {**state(),'debug':{'quote_fresh':True}}, {'market':'STOCK',**{k:v for k,v in state().items() if k!='market'}}):
            with self.subTest(s=s):
                out,h=crypto_display_snapshot(world(),{}, {'BTC/USD':state(),'XRP/USD':s},NOW)
                self.assertFalse(out['crypto']['market']['XRPUSD']['fresh'])
                self.assertIsNone(out['crypto']['market']['XRPUSD']['spread_bps'])
    def test_no_engine_snapshot_preserves_existing_context(self):
        w=world();h={'crypto_analysis':'OK'}
        self.assertEqual(crypto_display_snapshot(w,h,None,NOW),(w,h))
    def test_bars_remain_independently_degraded(self):
        w=world();w['crypto']['market']['XRPUSD']['return_state']='MISSING_BARS'
        out,h=crypto_display_snapshot(w,{}, {'BTC/USD':state(),'XRP/USD':state()},NOW)
        self.assertEqual(h['crypto_analysis'],'DEGRADED:BAR_COVERAGE:1/2')
        self.assertEqual(out['crypto']['complete_returns'],1)
