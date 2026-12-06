"""Regression tests for the fixed V7 research protocol. No broker or network."""
import copy
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from adaptive_v7 import (
    START, TRAIN_END, VALIDATION_END, TEST_END, PERIOD,
    read_evidence, fit_regimes, evaluate, report, checked_pair,
)
from crypto_universe_research import freeze, settle, archive_window
from market_learning import quote_net


def candidate(symbol, at, core=True, regime="UP"):
    return {"symbol":symbol,"configured":core,"eligible":True,"state":"RESEARCH_ELIGIBLE",
            "quote":{"t":at,"bid":100.,"ask":100.05,"spread_bps":4.9988,
                     "bid_size":2.,"ask_size":2.},
            "f":{"regime":regime,"r5":40.,"r15":120.,"r60":150.,
                 "active15":12,"vol30":100.,"stop_bps":65.,"target_bps":117.},
            "trades_60m":40,"turnover_usd_60m":4000.,"roundtrip_cost_bps":58.9988}


def raw_quote(at, bid):
    return {"t":datetime.fromtimestamp(at,timezone.utc).isoformat(),
            "bp":bid,"ap":bid+.05,"bs":2,"as":2}


def pair(at, bid=102., missing=False):
    rows=[candidate("BTC/USD",at),candidate("ETH/USD",at),
          candidate("AAVE/USD",at,False)]
    frozen=freeze(rows,at,int(at//60)*60,3,2)
    due=frozen["due_at"]
    quotes={r["symbol"]:raw_quote(due,bid) for r in rows}
    if missing:
        quotes.pop("AAVE/USD")
    return frozen,settle(frozen,quotes,due)


def compact_pair(at, bid=102., missing=False):
    a,b=pair(at,bid,missing)
    return checked_pair(a,b,at,at+PERIOD,at+PERIOD+1)


class AdaptiveTests(unittest.TestCase):
    def test_pair_rejects_revised_inputs_and_fabricated_net(self):
        a,b=pair(START+5)
        wrong=copy.deepcopy(b)
        wrong["rows"][0]["f"]["r15"]=999
        with self.assertRaises(ValueError):
            checked_pair(a,wrong,START+5,START+5+PERIOD,START+5+PERIOD+1)
        wrong=copy.deepcopy(b)
        wrong["rows"][0]["net"]+=100
        with self.assertRaises(ValueError):
            checked_pair(a,wrong,START+5,START+5+PERIOD,START+5+PERIOD+1)

    def test_read_archive_retains_unsettled_as_missing_and_no_write(self):
        with tempfile.TemporaryDirectory() as root:
            at=START+5
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            later=at+PERIOD+5
            c,_=pair(later)
            archive_window(root,"frozen",c,later)
            archive_window(root,"settled",b,at+PERIOD)
            p=Path(root)/"research_archive.sqlite"
            before=p.read_bytes()
            data=read_evidence(root,later+PERIOD+121)
            self.assertEqual(len(data["windows"]),2)
            self.assertEqual(data["unsettled"],1)
            self.assertIsNone(data["windows"][1]["rows"][0]["net"])
            self.assertEqual(before,p.read_bytes())

    def test_regime_learning_counts_independent_slots_not_symbols(self):
        windows=[compact_pair(START+i*86400+j*PERIOD+5)
                 for i in range(5) for j in range(6)]
        model=fit_regimes(windows)
        self.assertEqual(model["UP"]["slots"],30)
        self.assertEqual(model["UP"]["days"],5)
        self.assertTrue(model["UP"]["supported"])
        few=fit_regimes(windows[:6])
        self.assertFalse(few["UP"]["supported"])

    def test_missing_outcomes_reduce_support(self):
        windows=[compact_pair(START+i*86400+j*PERIOD+5,missing=True)
                 for i in range(5) for j in range(6)]
        model=fit_regimes(windows)
        self.assertEqual(model["UP"]["coverage_pct"],66.67)
        self.assertFalse(model["UP"]["supported"])

    def test_policy_choice_does_not_use_later_return(self):
        train=[compact_pair(START+i*86400+j*PERIOD+5)
               for i in range(5) for j in range(6)]
        model=fit_regimes(train)
        future=compact_pair(TRAIN_END+PERIOD+5)
        changed=copy.deepcopy(future)
        for r in changed["rows"]:
            r["net"]=-1000.
        a=evaluate([future],model,TRAIN_END,VALIDATION_END,TRAIN_END)
        b=evaluate([changed],model,TRAIN_END,VALIDATION_END,TRAIN_END)
        self.assertEqual(a["results"]["learned"]["selected"],b["results"]["learned"]["selected"])
        self.assertNotEqual(a["results"]["learned"]["mean_net_bps"],b["results"]["learned"]["mean_net_bps"])

    def test_evaluation_excludes_pre_freeze_and_embargoed_rows(self):
        data=[compact_pair(TRAIN_END+5),compact_pair(TRAIN_END+2*PERIOD+5),
              compact_pair(VALIDATION_END-PERIOD+5)]
        e=evaluate(data,{},TRAIN_END,VALIDATION_END,TRAIN_END+PERIOD)
        self.assertEqual(e["observed_windows"],1)
        self.assertEqual(e["excluded_pre_freeze"],1)
        self.assertEqual(e["excluded_embargo"],1)

    def test_empty_archive_does_not_train_or_expose_future_test(self):
        with tempfile.TemporaryDirectory() as root:
            r=report(root,START+10,may_archive=False)
            self.assertEqual(r["state"],"COLLECTING_TRAIN")
            self.assertFalse(r["order_authority"])
            self.assertFalse(r["auto_promotion"])
            self.assertIsNone(r["test"])
            self.assertIsNone(r["model"])

    def test_model_is_immutable_and_later_period_cannot_refit_it(self):
        with tempfile.TemporaryDirectory() as root:
            for i in range(5):
                for j in range(6):
                    at=START+i*86400+j*PERIOD+5
                    a,b=pair(at)
                    archive_window(root,"frozen",a,at)
                    archive_window(root,"settled",b,at+PERIOD)
            first=report(root,TRAIN_END+5,may_archive=True)
            self.assertTrue(first["model"]["regimes"]["UP"]["supported"])
            at=TRAIN_END+PERIOD+5
            a,b=pair(at,bid=80.)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            second=report(root,at+PERIOD+121,may_archive=True)
            self.assertEqual(first["model"],second["model"])
            self.assertIsNone(second["test"])
            self.assertFalse(second["activation_ready"])

    def test_future_partitions_are_not_read_until_released(self):
        with tempfile.TemporaryDirectory() as root:
            at=VALIDATION_END+PERIOD+5
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            early=read_evidence(root,at+PERIOD+121,until=VALIDATION_END)
            self.assertEqual(early["record_count"],0)
            released=read_evidence(root,TEST_END)
            self.assertEqual(released["record_count"],1)

    def test_pretrial_fit_uses_measured_history_immediately_without_freeze(self):
        with tempfile.TemporaryDirectory() as root:
            at=START-2*PERIOD+5
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            result=report(root,at+PERIOD+121,may_archive=True)
            pre=result["preliminary"]
            self.assertEqual(pre["state"],"PRELIMINARY_FIT")
            self.assertEqual(pre["windows"],1)
            self.assertEqual(pre["eligible_measured"],3)
            self.assertEqual(pre["eligible_regimes"]["UP"]["slots"],1)
            self.assertFalse(pre["eligible_regimes"]["UP"]["supported"])
            self.assertFalse(pre["order_authority"])
            self.assertFalse(pre["auto_promotion"])
            self.assertIsNone(result["model"])
            self.assertIsNone(result["test"])
            from adaptive_v7 import load_model
            self.assertIsNone(load_model(root))

    def test_preliminary_learns_from_rejected_but_not_stablecoin_or_pending(self):
        with tempfile.TemporaryDirectory() as root:
            at=START-3*PERIOD+5
            bad=candidate("AAVE/USD",at,False)
            bad["eligible"]=False
            bad["state"]="WIDE_SPREAD"
            stable=candidate("USDC/USD",at,False)
            stable["eligible"]=False
            stable["state"]="STABLECOIN_CONTEXT"
            rows=[candidate("BTC/USD",at),bad,stable]
            a=freeze(rows,at,int(at//60)*60,3,1)
            b=settle(a,{r["symbol"]:raw_quote(at+PERIOD,102.) for r in rows},at+PERIOD)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            next_at=at+PERIOD+5
            pending,_=pair(next_at)
            archive_window(root,"frozen",pending,next_at)
            result=report(root,next_at+10,may_archive=False)["preliminary"]
            self.assertEqual(result["windows"],1)
            self.assertEqual(result["eligible_measured"],1)
            self.assertEqual(result["rejected_measured"],1)
            self.assertEqual(result["rejected_regimes"]["UP"]["measured"],1)
            self.assertFalse(result["rejected_regimes"]["UP"]["supported"])
            self.assertFalse(result["order_authority"])

    def test_preliminary_is_not_used_for_frozen_calendar_model(self):
        with tempfile.TemporaryDirectory() as root:
            at=START-2*PERIOD+5
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            pre=report(root,START+1,may_archive=True)["preliminary"]
            self.assertEqual(pre["eligible_measured"],3)
            frozen=report(root,TRAIN_END+1,may_archive=True)
            self.assertEqual(frozen["model"]["train_windows"],0)
            self.assertEqual(frozen["model"]["regimes"],{})
            self.assertIsNone(frozen["preliminary"])
            self.assertFalse(frozen["activation_ready"])

    def test_shadow_trial_is_immutable_and_expires_without_restart(self):
        from adaptive_v7 import open_shadow_trial, SHADOW_START, SHADOW_LAST_START, SHADOW_DURATION
        with tempfile.TemporaryDirectory() as root:
            now=SHADOW_START+10
            at=now-2*PERIOD
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            trial=open_shadow_trial(root,now)
            self.assertEqual(trial["started_at"],now)
            self.assertEqual(trial["ends_at"],now+SHADOW_DURATION)
            self.assertFalse(trial["order_authority"])
            self.assertFalse(trial["auto_promotion"])
            self.assertIsNone(trial["regimes"].get("UP",{}).get("supported") or None)
            at=now+5
            a,b=pair(at)
            archive_window(root,"frozen",a,at)
            archive_window(root,"settled",b,at+PERIOD)
            self.assertEqual(open_shadow_trial(root,at+PERIOD+1),trial)
            self.assertEqual(open_shadow_trial(root,trial["ends_at"]+1),trial)
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(open_shadow_trial(root,SHADOW_LAST_START+1))

    def test_shadow_picks_frozen_and_same_inputs_no_support_no_trade(self):
        from adaptive_v7 import add_shadow_picks, SHADOW_START, SHADOW_DURATION
        now=SHADOW_START+5
        trial={"started_at":now,"ends_at":now+SHADOW_DURATION,
               "regimes":{},"order_authority":False,"auto_promotion":False}
        a,b=pair(now+5)
        add_shadow_picks(a,trial)
        self.assertEqual(a["shadow_trial"]["state"],"NO_SUPPORTED_REGIME")
        self.assertIn("v7_shadow",a["picks"])
        self.assertIsNone(a["picks"]["v7_shadow"])
        self.assertEqual(a["picks"]["shadow_core_reference"],"BTC/USD")
        self.assertFalse(a["shadow_trial"]["order_authority"])
        done=settle(a,{r["symbol"]:raw_quote(a["due_at"],80.) for r in a["rows"]},a["due_at"])
        self.assertEqual(done["picks"],a["picks"])
        self.assertEqual(done["shadow_trial"],a["shadow_trial"])
        later,_=pair(trial["ends_at"]-PERIOD+1)
        add_shadow_picks(later,trial)
        self.assertNotIn("v7_shadow",later["picks"])

    def test_shadow_missing_input_is_not_a_cash_decision(self):
        from adaptive_v7 import add_shadow_picks, SHADOW_START, SHADOW_DURATION
        now=SHADOW_START+5
        trial={"started_at":now,"ends_at":now+SHADOW_DURATION,"regimes":{},
               "order_authority":False,"auto_promotion":False}
        a,_=pair(now+5)
        a["rows"][0].update(quote=None,eligible=False,state="MISSING_QUOTE")
        add_shadow_picks(a,trial)
        self.assertEqual(a["shadow_trial"]["state"],"PARTIAL_INPUT")
        self.assertNotIn("v7_shadow",a["picks"])
        self.assertNotIn("shadow_core_reference",a["picks"])

    def test_shadow_summary_uses_only_its_own_archived_windows(self):
        from adaptive_v7 import add_shadow_picks, shadow_summary, SHADOW_START, SHADOW_DURATION
        from crypto_universe_research import compact
        now=SHADOW_START+5
        trial={"started_at":now,"ends_at":now+SHADOW_DURATION,
               "regimes":{},"fit_windows":0,"fit_eligible_measured":0,"invalid_records":0,
               "order_authority":False,"auto_promotion":False}
        old,_=pair(now-PERIOD)
        a,_=pair(now+5)
        add_shadow_picks(a,trial)
        closed=settle(a,{r["symbol"]:raw_quote(a["due_at"],102.) for r in a["rows"]},a["due_at"])
        result=shadow_summary([compact(old),compact(closed)],None,trial,trial["ends_at"])
        self.assertEqual(result["state"],"FINISHED")
        self.assertEqual(result["completed_windows"],1)
        self.assertEqual(result["paired_windows"],1)
        self.assertEqual(result["results"]["v7_shadow"]["selected"],0)
        self.assertEqual(result["results"]["shadow_core_reference"]["measured"],1)
        self.assertFalse(result["order_authority"])

    def test_missing_archive_permission_never_freezes_model(self):
        with tempfile.TemporaryDirectory() as root:
            r=report(root,TRAIN_END+5,may_archive=False)
            self.assertEqual(r["state"],"MODEL_FREEZE_DEFERRED")
            self.assertIsNone(r["model"])
            self.assertIsNone(r["validation"])
            self.assertFalse(r["activation_ready"])


if __name__=="__main__":
    unittest.main()
