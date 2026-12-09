"""All-pair context must not change the frozen USD research policy or trade universe."""
import tempfile
import unittest
from datetime import datetime, timezone

from crypto_universe_research import CryptoUniverseResearch, AlpacaReadSource, PERIOD, ResearchDeferred
from research_archive import connection

NOW=1796517005
def iso(t):
    return datetime.fromtimestamp(t,timezone.utc).isoformat()

def asset(s, **kw):
    return {"symbol":s,"class":"crypto","status":"active","tradable":True,**kw}

def bar_rows(boundary):
    return [{"t":iso(boundary-(61-i)*60),"o":100,"h":101,"l":99,"c":100,
             "v":2,"n":2,"vw":100} for i in range(61)]

class FullCatalogTests(unittest.TestCase):
    def test_catalog_endpoint_includes_cross_pairs_and_deduplicates(self):
        # Exercise the actual endpoint parser without a network request.
        source=AlpacaReadSource.__new__(AlpacaReadSource)
        source.get=lambda url,params:[asset("BTC/USD"),asset("ETH/BTC"),
            asset("BTC/USDC"),asset("SOL/USDT"),asset("ETH/BTC"),
            asset("ABC/USD",tradable=False),asset("BAD/USDC",status="inactive"),
            asset("FUT/USD",**{"class":"crypto_perp"}),asset("INVALID")]
        self.assertEqual(source.catalog(),["BTC/USD","BTC/USDC","ETH/BTC","SOL/USDT"])

    def make_worker(self,root,cross=None,failure=None):
        clock=[NOW]
        cross=list(cross or ["ETH/BTC","SOL/USDT"])
        calls=[]
        class Source:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def catalog(self):return ["BTC/USD","AAVE/USD",*cross]
            def bars(self,syms,boundary):
                calls.append(("bars",list(syms)))
                if failure=="bars" and any(s in cross for s in syms):
                    raise ResearchDeferred("BAR_FAILURE")
                return {s:bar_rows(boundary) for s in syms}
            def quotes(self,syms):
                calls.append(("quotes",list(syms)))
                if failure=="quotes" and any(s in cross for s in syms):
                    raise ResearchDeferred("HTTP_403")
                return {s:{"t":iso(clock[0]-(60 if s=="ETH/BTC" else 0)),
                           "bp":100,"ap":100.1,"bs":2,"as":2} for s in syms}
        worker=CryptoUniverseResearch(root,Source,admit=lambda:True,clock=lambda:clock[0])
        return worker,clock,calls

    def test_full_catalog_archived_in_native_units_without_cross_policy_picks(self):
        with tempfile.TemporaryDirectory() as root:
            worker,clock,calls=self.make_worker(root)
            worker.run(["BTC/USD"])
            report=worker.report()
            self.assertEqual(report["catalog_count"],2)
            self.assertEqual(report["scanned_count"],2)
            self.assertEqual({r["symbol"] for r in worker.pending["rows"]},{"AAVE/USD","BTC/USD"})
            full=report.get("full_catalog",{})
            self.assertEqual(full.get("catalog_count"),4)
            self.assertEqual(full["usd_count"],2)
            self.assertEqual(full["cross_count"],2)
            self.assertEqual(full["quote_attempted_count"],4)
            self.assertEqual(full["fresh_quotes"],3)
            self.assertFalse(full["order_authority"])
            rows={r["symbol"]:r for r in full["rows"]}
            self.assertEqual(rows["ETH/BTC"]["quote_currency"],"BTC")
            self.assertEqual(rows["ETH/BTC"]["turnover_quote_60m"],12000)
            self.assertIsNone(rows["ETH/BTC"]["quote"])
            self.assertEqual(rows["SOL/USDT"]["quote_currency"],"USDT")
            self.assertEqual(rows["SOL/USDT"]["return_15m_bps"],0)
            self.assertNotIn("turnover_usd_60m",rows["ETH/BTC"])
            self.assertNotIn("roundtrip_cost_bps",rows["ETH/BTC"])
            self.assertFalse(rows["ETH/BTC"]["order_authority"])
            with connection(root,read_only=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM records WHERE kind='crypto_catalog_observed'").fetchone()[0],1)

    def test_cross_rotation_is_bounded_and_covers_all_37_pairs(self):
        with tempfile.TemporaryDirectory() as root:
            pairs=["X%02d/USDC"%i for i in range(37)]
            worker,clock,calls=self.make_worker(root,pairs)
            for i in range(3):
                clock[0]=NOW+i*PERIOD
                worker.run(["BTC/USD"])
                self.assertEqual(worker.report()["full_catalog"]["catalog_count"],39)
                self.assertEqual(worker.report()["full_catalog"]["quote_attempted_count"],39)
            batches=[set(ss)&set(pairs) for kind,ss in calls if kind=="bars" and set(ss)&set(pairs)]
            self.assertEqual(len(batches),3)
            self.assertTrue(all(len(b)<=16 for b in batches))
            self.assertEqual(set().union(*batches),set(pairs))
            self.assertEqual(worker.report()["completed_windows"],2)

    def test_optional_cross_failure_preserves_usd_window_and_unknowns(self):
        for failure in ("quotes","bars"):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as root:
                worker,_,_=self.make_worker(root,failure=failure)
                worker.run(["BTC/USD"])
                report=worker.report()
                self.assertEqual(report["state"],"OBSERVING")
                self.assertIsNotNone(worker.pending)
                full=report["full_catalog"]
                self.assertEqual(full["state"],"HTTP_403" if failure=="quotes" else "BAR_FAILURE")
                self.assertEqual(full["catalog_count"],4)
                rows={r["symbol"]:r for r in full["rows"]}
                self.assertIsNone(rows["ETH/BTC"]["return_15m_bps"])
                self.assertFalse(full["order_authority"])


    def test_restart_recovers_last_full_catalog_without_new_market_calls(self):
        with tempfile.TemporaryDirectory() as root:
            worker,clock,calls=self.make_worker(root)
            worker.run(["BTC/USD"])
            expected=worker.report()["full_catalog"]
            pending=worker.pending
            clock[0]+=60
            previous_calls=list(calls)
            restored=CryptoUniverseResearch(root,worker.source_factory,admit=lambda:True,clock=lambda:clock[0])
            restored.run(["BTC/USD"])
            self.assertEqual(restored.report().get("full_catalog"),{**expected,"restored_from_archive":True})
            self.assertEqual(restored.pending,pending)
            self.assertEqual(restored.next_attempt,pending["due_at"])
            self.assertEqual(calls,previous_calls)
            clock[0]=pending["due_at"]
            restored.run(["BTC/USD"])
            fresh=restored.report()["full_catalog"]
            self.assertNotIn("restored_from_archive",fresh)
            self.assertGreater(fresh["asof"],expected["asof"])

    def test_restart_preserves_partial_catalog_failure_and_timestamp(self):
        with tempfile.TemporaryDirectory() as root:
            worker,clock,calls=self.make_worker(root,failure="quotes")
            worker.run(["BTC/USD"])
            expected=worker.report()["full_catalog"]
            clock[0]+=60
            before=list(calls)
            restored=CryptoUniverseResearch(root,worker.source_factory,admit=lambda:True,clock=lambda:clock[0])
            restored.run(["BTC/USD"])
            self.assertEqual(restored.report().get("full_catalog"),{**expected,"restored_from_archive":True})
            self.assertEqual(restored.report()["full_catalog"]["state"],"HTTP_403")
            self.assertEqual(calls,before)

    def test_bad_catalog_archive_never_blocks_pending_usd_recovery(self):
        for payload in (b"{}",b"x"*300000):
            with self.subTest(size=len(payload)),tempfile.TemporaryDirectory() as root:
                worker,clock,calls=self.make_worker(root)
                worker.run(["BTC/USD"])
                with connection(root) as db,db:
                    db.execute("UPDATE records SET payload=? WHERE kind='crypto_catalog_observed'",(payload,))
                clock[0]+=60
                before=list(calls)
                restored=CryptoUniverseResearch(root,worker.source_factory,admit=lambda:True,clock=lambda:clock[0])
                restored.run(["BTC/USD"])
                self.assertNotIn("full_catalog",restored.report())
                self.assertEqual(restored.report()["state"],"RESTORED")
                self.assertEqual(restored.pending,worker.pending)
                self.assertEqual(calls,before)


if __name__=="__main__":
    unittest.main()
