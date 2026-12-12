"""Expanded crypto discovery must remain research-only and time-aligned."""
import copy
import tempfile
import unittest
from datetime import datetime, timezone

from crypto_universe_research import (
    catalog_symbols, choose_symbols, market_row, fresh_quote,
    freeze, settle, load_history, archive_window, ResearchDeferred,
    CryptoUniverseResearch, AlpacaReadSource, PERIOD, MAX_SYMBOLS,
)

AT = 1796517000  # exact completed-minute boundary
NOW = AT + 5


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def asset(symbol, **kw):
    return {"symbol": symbol, "class": "crypto", "status": "active",
            "tradable": True, **kw}


def bars(volume=2):
    return [{"t":iso(AT-(61-i)*60), "o":100+i*.3, "h":101+i*.3,
             "l":99+i*.3, "c":100+i*.3, "v":volume, "n":int(volume),
             "vw":100+i*.3} for i in range(61)]


def quote(at=NOW, bid=118.0, ask=118.1):
    return {"t":iso(at), "bp":bid, "ap":ask, "bs":1, "as":1}


class ResearchTests(unittest.TestCase):
    def test_catalog_filters_non_usd_nonspot_and_untradable(self):
        rows=[asset("BTC/USD"),asset("ETH/USDT"),asset("USDG/USD"),
              asset("AAVE/USD"),asset("XRP/USD",tradable=False),
              asset("SOL/USD",status="inactive"),asset("ADA/USD",**{"class":"crypto_perp"}),
              asset("BTC/USD"),asset("DOGEUSD")]
        self.assertEqual(catalog_symbols(rows),["AAVE/USD","BTC/USD","USDG/USD"])

    def test_catalog_rejects_malformed_or_empty(self):
        for data in ({}, [], [asset("BTC/USD",tradable="true")]):
            with self.assertRaises(ResearchDeferred):
                catalog_symbols(data)

    def test_large_catalog_rotation_preserves_core_and_covers_rest(self):
        universe=sorted(["BTC/USD"]+["A%03d/USD"%i for i in range(100)])
        batches=[choose_symbols(universe,["BTC/USD"],i) for i in range(5)]
        self.assertTrue(all(len(x)<=MAX_SYMBOLS and "BTC/USD" in x for x in batches))
        self.assertEqual(set().union(*map(set,batches)),set(universe))

    def test_quote_requires_fresh_actual_bid_ask_and_time(self):
        self.assertIsNotNone(fresh_quote(quote(),NOW))
        for row in (quote(NOW-21),quote(NOW+1),quote(bid=120),quote(ask=float("inf")),
                    {"bp":1,"ap":2,"t":"2026-12-06T00:00:00"}):
            self.assertIsNone(fresh_quote(row,NOW))

    def test_zero_volume_not_traded_liquidity(self):
        row=market_row("AAVE/USD",bars(0),quote(),AT,NOW,False)
        self.assertEqual(row["state"],"LOW_TRADE_ACTIVITY")
        self.assertEqual(row["f"]["active15"],0)
        self.assertEqual(row["trades_60m"],0)
        self.assertFalse(row["eligible"])

    def test_missing_bar_and_future_bar_do_not_create_complete_window(self):
        incomplete=bars()[:-1]+[{"t":iso(AT),"o":1,"h":1,"l":1,"c":1,"v":1}]
        self.assertEqual(market_row("AAVE/USD",incomplete,quote(),AT,NOW,False)["state"],"MISSING_BARS")

    def test_stablecoin_context_wide_spread_and_valid_candidate(self):
        stable=market_row("USDC/USD",bars(),quote(),AT,NOW,False)
        wide=market_row("AAVE/USD",bars(),quote(ask=120),AT,NOW,False)
        valid=market_row("AAVE/USD",bars(),quote(),AT,NOW,False)
        self.assertEqual(stable["state"],"STABLECOIN_CONTEXT")
        self.assertEqual(wide["state"],"WIDE_SPREAD")
        self.assertTrue(valid["eligible"])
        self.assertGreater(valid["roundtrip_cost_bps"],50)

    def test_frozen_choices_and_later_bid_ask_marks(self):
        rows=[market_row(s,bars(),quote(),AT,NOW,s=="BTC/USD")
              for s in ("BTC/USD","AAVE/USD")]
        w=freeze(rows, NOW, AT, 2, 1)
        before=copy.deepcopy(w)
        end=NOW+PERIOD+5
        settled=settle(w,{"BTC/USD":quote(end,bid=119,ask=119.1)},end)
        self.assertEqual(w,before)
        self.assertEqual(settled["picks"],w["picks"])
        self.assertIsNotNone(settled["rows"][0]["net"])
        self.assertIsNone(settled["rows"][1]["net"])
        self.assertFalse(settled["order_authority"])

    def test_late_quote_never_backfills_missed_exit(self):
        w=freeze([market_row("BTC/USD",bars(),quote(),AT,NOW,True)],NOW,AT,1,1)
        late=NOW+PERIOD+121
        self.assertIsNone(settle(w,{"BTC/USD":quote(late)},late)["rows"][0]["net"])
        with self.assertRaises(ResearchDeferred):
            settle(w,{},NOW+PERIOD-1)

    def test_archive_preserves_frozen_window_and_restores_pending(self):
        with tempfile.TemporaryDirectory() as root:
            w=freeze([market_row("BTC/USD",bars(),quote(),AT,NOW,True)],NOW,AT,1,1)
            archive_window(root,"frozen",w,NOW)
            history,pending=load_history(root)
            self.assertEqual(history,[])
            self.assertEqual(pending,w)
            end=NOW+PERIOD
            done=settle(w,{"BTC/USD":quote(end)},end)
            archive_window(root,"settled",done,end)
            history,pending=load_history(root)
            self.assertIsNone(pending)
            self.assertEqual(len(history),1)
            self.assertEqual(history[0]["picks"],w["picks"])

    def test_matched_core_comparison_requires_all_configured_inputs(self):
        rows=[market_row(s,bars(),quote(),AT,NOW,s=="BTC/USD")
              for s in ("BTC/USD","AAVE/USD")]
        self.assertIn("core_trend",freeze(rows,NOW,AT,2,1)["picks"])
        self.assertNotIn("core_trend",freeze(rows,NOW,AT,3,2)["picks"])

    def test_missing_trade_evidence_is_not_eligible(self):
        rows=bars()
        rows[-1].pop("n")
        r=market_row("AAVE/USD",rows,quote(),AT,NOW,False)
        self.assertEqual(r["state"],"TRADE_EVIDENCE_UNKNOWN")
        self.assertFalse(r["eligible"])

    def test_end_to_end_scan_restart_and_settlement_is_read_only(self):
        with tempfile.TemporaryDirectory() as root:
            clock=[NOW]
            calls=[]
            class Source:
                def __enter__(self):
                    return self
                def __exit__(self,*args):
                    pass
                def catalog(self):
                    calls.append("catalog")
                    return ["AAVE/USD","BTC/USD","USDC/USD"]
                def bars(self,symbols,boundary):
                    calls.append("bars")
                    out={}
                    for s in symbols:
                        out[s]=[{**r,"t":iso(boundary-(61-i)*60)}
                                for i,r in enumerate(bars())]
                    return out
                def quotes(self,symbols):
                    calls.append("quotes")
                    return {s:quote(clock[0]) for s in symbols}
            def instance():
                return CryptoUniverseResearch(root,Source,admit=lambda:True,clock=lambda:clock[0])
            r=instance()
            r.run(["BTC/USD"])
            report=r.report()
            self.assertEqual(report["state"],"OBSERVING")
            self.assertEqual(report["catalog_count"],3)
            self.assertEqual(report["scanned_count"],3)
            self.assertEqual(report["extra_eligible_count"],1)
            self.assertFalse(report["order_authority"])
            self.assertEqual(calls,["catalog","bars","quotes"])
            self.assertNotIn("f",report["rows"][0])
            clock[0]+=5
            r=instance()
            r.run(["BTC/USD"])
            self.assertEqual(r.report()["state"],"RESTORED")
            self.assertEqual(calls,["catalog","bars","quotes"])
            clock[0]=NOW+PERIOD
            r.run(["BTC/USD"])
            self.assertEqual(r.report()["completed_windows"],1)
            self.assertEqual(r.report()["paired_windows"],1)
            self.assertEqual(len(load_history(root)[0]),1)
            self.assertIsNotNone(load_history(root)[1])


    def test_scan_archives_existing_rest_paths_for_all_core_pairs(self):
        from market_learning import UNIVERSE
        from research_archive import connection
        from v7_history_recovery import Recovery
        import time

        at=AT-180
        geometry={'minutes':3,'tp':.01,'sl':.005,
                  'trail_activate':0.,'trail_stop':0.}
        candidate=(at-1,at,'ENTRY',[1.],geometry,60.,None)
        for conflict in (False,True):
            with self.subTest(conflict=conflict), tempfile.TemporaryDirectory() as root:
                calls=[]
                class Source:
                    def __enter__(self): return self
                    def __exit__(self,*args): pass
                    def catalog(self):
                        calls.append('catalog')
                        return sorted([*UNIVERSE,'AAVE/USD'])
                    def bars(self,symbols,boundary):
                        calls.append('bars')
                        result={s:bars() for s in symbols}
                        if conflict:
                            result['DOGE/USD'].append(dict(result['DOGE/USD'][-1],v=9,n=9))
                        # Do not archive a forming bar or an extra candidate
                        # outside the existing recorded-plan research universe.
                        result['LINK/USD'].append(dict(result['LINK/USD'][-1],t=iso(AT)))
                        return result
                    def quotes(self,symbols):
                        calls.append('quotes')
                        return {s:quote() for s in symbols}
                worker=CryptoUniverseResearch(root,Source,admit=lambda:True,clock=lambda:NOW)
                worker.run(list(UNIVERSE))
                self.assertEqual(calls,['catalog','bars','quotes'])
                self.assertEqual(worker.report()['state'],'OBSERVING')
                with connection(root,read_only=True) as db:
                    counts=dict(db.execute("SELECT symbol,count(*) FROM crypto_bars "
                        "WHERE source='crypto_rest_backfill' GROUP BY symbol"))
                    self.assertEqual(counts,{s:62 if conflict and s=='DOGE/USD' else 61
                                             for s in UNIVERSE})
                    self.assertEqual(db.execute("SELECT max(t) FROM crypto_bars").fetchone()[0],AT-60)
                recovery=Recovery(root,NOW)
                for pair in UNIVERSE:
                    result=recovery.offer('crypto',pair,candidate,{},time.monotonic()+5)
                    if conflict and pair=='DOGE/USD':
                        self.assertIsNone(result)
                    else:
                        self.assertEqual([b['t'] for b in result],[at,at+60,at+120])
                self.assertEqual(recovery.counts['queued'],0)

    def test_optional_archive_failure_cannot_erase_frozen_scan(self):
        from unittest.mock import patch
        class Source:
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def catalog(self): return ['BTC/USD']
            def bars(self,symbols,boundary): return {'BTC/USD':bars()}
            def quotes(self,symbols): return {'BTC/USD':quote()}
        with tempfile.TemporaryDirectory() as root:
            worker=CryptoUniverseResearch(root,Source,admit=lambda:True,clock=lambda:NOW)
            # An unavailable optional archive must not invalidate the
            # already persisted prospective observation or its due mark.
            with patch('research_archive.archive_crypto_scan',create=True,
                       side_effect=OSError('fixture')):
                worker.run(['BTC/USD'])
            self.assertEqual(worker.report()['state'],'OBSERVING')
            history,pending=load_history(root)
            self.assertEqual(history,[])
            self.assertEqual(pending,worker.pending)
            self.assertEqual(worker.next_attempt,pending['due_at'])

    def test_due_mark_survives_failed_following_bar_scan(self):
        with tempfile.TemporaryDirectory() as root:
            clock=[NOW]
            calls=[]
            class Source:
                def __enter__(self): return self
                def __exit__(self,*args): pass
                def catalog(self): return ["BTC/USD"]
                def bars(self,symbols,boundary):
                    if clock[0]>NOW:
                        raise ResearchDeferred("BAR_FAILURE")
                    return {"BTC/USD":bars()}
                def quotes(self,symbols):
                    calls.append("quotes")
                    return {s:quote(clock[0]) for s in symbols}
            r=CryptoUniverseResearch(root,Source,admit=lambda:True,clock=lambda:clock[0])
            r.run(["BTC/USD"])
            clock[0]=NOW+PERIOD
            r.run(["BTC/USD"])
            completed,pending=load_history(root)
            self.assertEqual(len(completed),1)
            self.assertIsNotNone(completed[0]["rows"][0]["net"])
            self.assertIsNone(pending)
            self.assertEqual(r.report()["state"],"BAR_FAILURE")
            self.assertEqual(r.report()["completed_windows"],1)
            self.assertEqual(calls,["quotes","quotes"])

    def test_read_source_refuses_live_and_unknown_paths(self):
        from types import SimpleNamespace
        class NoBudget:
            def try_before(self,*a,**kw):
                raise AssertionError("no request allowed")
        with self.assertRaises(ResearchDeferred):
            AlpacaReadSource(SimpleNamespace(paper=False,trading_base="https://api.alpaca.markets"),NoBudget())
        source=AlpacaReadSource(SimpleNamespace(paper=True,trading_base="https://paper-api.alpaca.markets",
                                                key="dummy",secret="dummy"),NoBudget())
        with source:
            with self.assertRaises(ResearchDeferred):
                source.get("https://paper-api.alpaca.markets/v2/orders",{})

    def test_resource_denial_never_constructs_provider(self):
        with tempfile.TemporaryDirectory() as root:
            def unavailable():
                raise AssertionError("must not create provider")
            research=CryptoUniverseResearch(root,unavailable,admit=lambda:False,clock=lambda:NOW)
            research.run(["BTC/USD"])
            self.assertEqual(research.report()["state"],"RESOURCE_DEFERRED")
            self.assertFalse(research.report()["order_authority"])


if __name__=="__main__":
    unittest.main()
