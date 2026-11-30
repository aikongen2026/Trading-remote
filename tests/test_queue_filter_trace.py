import sqlite3
import threading
import unittest
from unittest.mock import patch
from research_worker import ResearchWorker
from trade_health import rank_gate_summary, stock_rank_tier

class QueueAndFilterTraceRegression(unittest.TestCase):
    def test_periodic_pacing_avoids_redundant_capacity_pressure(self):
        worker = ResearchWorker(capacity=256, start=False)
        with patch("research_worker.time.monotonic", return_value=100):
            for i in range(82):
                for kind in ("learning", "shadow_outcome"):
                    self.assertTrue(worker.submit_periodic((kind,i),30,lambda:None))
            for i in range(18):
                self.assertTrue(worker.submit_periodic(("shadow",i),60,lambda:None))
        with patch("research_worker.time.monotonic", return_value=105):
            for i in range(82):
                for kind in ("learning", "shadow_outcome"):
                    self.assertTrue(worker.submit_periodic((kind,i),30,lambda:None))
            for i in range(18):
                self.assertTrue(worker.submit_periodic(("shadow",i),60,lambda:None))
            for i in range(70):
                self.assertTrue(worker.submit(("snapshot",i),lambda:None))
            stats=worker.summary()
        self.assertEqual(stats["pending"],252)
        self.assertEqual(stats["deferred"],182)
        self.assertEqual(stats["dropped"],0)
        worker.close()

    def test_capacity_rejection_does_not_suppress_retry(self):
        worker=ResearchWorker(capacity=1,start=False)
        self.assertTrue(worker.submit("a",lambda:None))
        self.assertFalse(worker.submit_periodic("b",30,lambda:None))
        self.assertFalse(worker.submit_periodic("b",30,lambda:None))
        stats=worker.summary()
        self.assertEqual(stats["reasons"]["capacity_full"],2)
        self.assertEqual(stats["deferred"],0)
        self.assertEqual(worker.details()["recent"][-1]["key"],"b")
        worker.close()

    def test_task_outcomes_and_bounded_retry(self):
        worker=ResearchWorker()
        attempts=[]
        def once():
            attempts.append(1)
            if len(attempts)==1:
                raise sqlite3.OperationalError("database is locked")
        try:
            worker.submit_periodic("idempotent",30,once,retry_once=True)
            worker.submit("skip",lambda:"skipped_no_data")
            worker.submit("fail",lambda: (_ for _ in ()).throw(ValueError("bad")))
            worker.close()
            stats=worker.summary()
            self.assertEqual((stats["completed"],stats["skipped"],stats["failed"],stats["retried"]),(1,1,1,1))
            self.assertEqual(len(attempts),2)
            events=worker.details()["recent"]
            self.assertEqual(events[0]["attempts"],2)
            self.assertEqual(events[1]["reason"],"skipped_no_data")
            self.assertEqual(events[2]["reason"],"task_exception")
            self.assertTrue(all(e["wait_sec"]>=0 and e["run_sec"]>=0 for e in events))
            self.assertFalse(worker.submit("after_close",lambda:None))
            self.assertEqual(worker.summary()["reasons"]["worker_closed"],1)
        finally:
            worker.close()

    def test_periodic_admission_at_interval(self):
        worker=ResearchWorker(start=False)
        with patch("research_worker.time.monotonic",return_value=100):
            worker.submit_periodic("a",30,lambda:None)
        with patch("research_worker.time.monotonic",return_value=129):
            worker.submit_periodic("a",30,lambda:None)
        with patch("research_worker.time.monotonic",return_value=130):
            worker.submit_periodic("a",30,lambda:None)
        self.assertEqual(worker.summary()["deferred"],1)
        self.assertEqual(worker.summary()["coalesced"],1)
        self.assertEqual(worker.details()["recent"][-1]["reason"],"newer_observation")
        worker.close()

    def test_filter_trace_reports_hidden_failures_without_mutating_input(self):
        import copy
        def row(action,active,score,intel,edge,qty=0):
            return {"action":action,"pos_qty":qty,"debug":{"effective_strategy":"trend","universe_active":active,
                "rank_gate_trace":{"fresh":True,"spread_ok":True,"positive":True,"score_ok":score,"intel_ok":intel,"edge_ok":edge}}}
        rows={"A":row("WAIT_UNIVERSE",False,False,False,False),
              "B":row("WAIT_ENTRY_CONFIRMATION",True,True,True,True),
              "C":row("HOLD",True,True,True,True,qty=1)}
        original=copy.deepcopy(rows)
        report=rank_gate_summary(rows)
        self.assertEqual(report["positive_flat_stocks"],2)
        self.assertEqual(report["independent_failures"],{"score_ok":1,"intel_ok":1,"edge_ok":1,"universe":1})
        self.assertEqual(report["by_strategy"]["trend"]["rank_qualified"],1)
        self.assertEqual(rows,original)

    def test_valid_rank_and_missing_data_still_guarded(self):
        self.assertEqual(stock_rank_tier(True,True,1,True,True),2)
        self.assertEqual(stock_rank_tier(True,True,1,False,True),1)
        self.assertEqual(stock_rank_tier(False,True,1,True,True),0)
        self.assertEqual(stock_rank_tier(True,False,1,True,True),0)
        self.assertEqual(stock_rank_tier(True,True,0,True,True),0)

if __name__=="__main__":
    unittest.main()
