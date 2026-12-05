"""Fixtures only: no network or broker calls."""
import copy
from datetime import datetime,timezone
import json
import tempfile
import unittest
from pathlib import Path

from legacy_research_recovery import START,END,MARKER,PREFIX,epoch,recover,validate
from market_learning import MarketLearning,VERSION,PERIOD,UNIVERSE
from research_archive import inventory,restore_windows
from tests.test_market_learning import bars,states

SERVICE="srv-fixture"
BASE=int(epoch(START))


def event_log(phase,w,at):
    return {"id":f"{phase}-{w['slot']}","timestamp":datetime.fromtimestamp(at,timezone.utc).isoformat(),
            "labels":[{"name":"resource","value":SERVICE},{"name":"type","value":"app"}],
            "message":PREFIX+json.dumps({"event":phase,"window":w},allow_nan=False)}


def pair(slot=BASE):
    a=MarketLearning(slot)
    a.tick(slot,states(slot),lambda _:bars(slot),paper=True,enabled=True)
    frozen=copy.deepcopy(a.pending)
    ev=a.tick(slot+PERIOD,states(slot+PERIOD,110),lambda _:bars(slot+PERIOD),paper=True,enabled=True)
    return event_log("FROZEN",frozen,slot+.1),event_log("SETTLED",ev[0]["window"],slot+PERIOD+.1)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def test_exact_original_inputs_results_and_idempotence(self):
        f,s=pair()
        orphan,_=pair(BASE+PERIOD)
        for _ in range(2):
            result=recover(self.root,[f,s,orphan],SERVICE)
            self.assertEqual(result["paired_windows"],1)
            self.assertEqual(result["unpaired_slots"],1)
            self.assertEqual(result["measured_symbol_outcomes"],len(UNIVERSE))
        completed,pending,total=restore_windows(self.root,VERSION,336,BASE+2*PERIOD)
        self.assertEqual(total,1)
        self.assertIsNone(pending)
        self.assertEqual(completed[0],json.loads(s["message"][len(PREFIX):])["window"])
        self.assertEqual(inventory(self.root)["records"]["legacy_log"],3)

    def test_missing_and_conflicting_or_wrong_service_never_learned(self):
        f,s=pair()
        x=json.loads(s["message"][len(PREFIX):])
        x["window"]["picks"]["learned"]="BTC/USD"
        bad=copy.deepcopy(s)
        bad["message"]=PREFIX+json.dumps(x)
        result=recover(self.root,[f,s,bad],SERVICE)
        self.assertEqual(result["paired_windows"],0)
        self.assertEqual(result["conflicting_slots"],1)
        self.assertEqual(restore_windows(self.root,VERSION,336,BASE+PERIOD)[2],0)
        with self.assertRaisesRegex(ValueError,"legacy_resource"):
            validate(f,"srv-other")

    def test_fabricated_net_is_rejected(self):
        f,s=pair()
        x=json.loads(s["message"][len(PREFIX):])
        x["window"]["rows"][0]["net"]+=1
        s["message"]=PREFIX+json.dumps(x)
        report=recover(self.root,[f,s],SERVICE)
        self.assertEqual(report["invalid_events"],1)
        self.assertEqual(report["paired_windows"],0)

    def test_recovered_learning_reloads_without_mutating_current_pending(self):
        now=int(epoch(END)//PERIOD)*PERIOD+PERIOD
        live=MarketLearning(now,self.root)
        live.tick(now,states(now),lambda _:bars(now),paper=True,enabled=True)
        original=copy.deepcopy(live.pending)
        self.assertIsNotNone(original)
        result=recover(self.root,list(pair()),SERVICE)
        (self.root/MARKER).write_text(json.dumps(result))
        live.tick(now+5,states(now+5,999),lambda _:bars(now),paper=True,enabled=True)
        self.assertEqual(live.pending,original)
        self.assertEqual(live.report()["legacy_recovered_windows"],1)
        self.assertEqual(len(live.windows),1)
        self.assertTrue(live.report()["learned_regimes"])
        self.assertFalse(live.report()["order_authority"])
