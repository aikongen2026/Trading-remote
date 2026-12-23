import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import drawdown_guard as dg
import trading_bot as tb

T0 = 1_800_000_000.0


def flows(v):
    return lambda since: v


class DrawdownGuardTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def test_no_data_blocks_without_latch(self):
        self.assertEqual(dg.buy_blocked(self.d, T0), (True, "NO_DATA"))
        dg.observe(self.d, None, now=T0)
        dg.observe(self.d, "abc", now=T0)
        dg.observe(self.d, 0, now=T0)
        self.assertFalse(dg.load(self.d).get("halted"))
        self.assertEqual(dg.buy_blocked(self.d, T0), (True, "NO_DATA"))

    def test_normal_and_small_drop_allow_buys(self):
        dg.observe(self.d, 100000, flows(0), T0)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 1), (False, ""))
        dg.observe(self.d, 96000, flows(0), T0 + 60)  # -4 %
        self.assertEqual(dg.buy_blocked(self.d, T0 + 61), (False, ""))

    def test_five_percent_drop_latches_and_survives_restart(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 110000, flows(0), T0 + 60)
        dg.observe(self.d, 104500, flows(0), T0 + 120)  # exactly -5 % from 110000
        self.assertEqual(dg.buy_blocked(self.d, T0 + 121), (True, "HALTED"))
        dg.observe(self.d, 120000, flows(0), T0 + 180)  # recovery does not restart buys
        self.assertEqual(dg.buy_blocked(self.d, T0 + 181), (True, "HALTED"))
        self.assertEqual(json.loads((Path(self.d) / dg.FILE).read_text())["halted_peak"], 110000)  # persisted

    def test_resume_only_by_owner_and_rebases_peak(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 90000, flows(0), T0 + 60)
        dg.resume(self.d, 90000, T0 + 120)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 121), (False, ""))
        self.assertEqual(dg.load(self.d)["peak"], 90000)

    def test_withdrawal_is_not_a_fall(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 80000, flows(-20000), T0 + 60)  # 20k withdrawn
        self.assertEqual(dg.buy_blocked(self.d, T0 + 61), (False, ""))
        self.assertEqual(dg.load(self.d)["peak"], 80000)

    def test_stale_flow_after_withdrawal_fails_safe(self):
        # The flow figure can be up to a minute old. A withdrawal it has not seen yet may
        # trip the stop: that only blocks buys (needs owner resume), it never allows extra buys.
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 80000, flows(0), T0 + 30)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 31), (True, "HALTED"))

    def test_stale_flow_after_deposit_still_sees_real_loss(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 120000, flows(0), T0 + 30)  # deposit not yet in the flow figure
        self.assertEqual(dg.buy_blocked(self.d, T0 + 31), (False, ""))
        dg.observe(self.d, 113000, flows(0), T0 + 90)  # real loss of more than 5 % afterwards
        self.assertEqual(dg.buy_blocked(self.d, T0 + 91), (True, "HALTED"))

    def test_unreadable_flow_blocks_buys_without_latch(self):
        def broken(since):
            raise RuntimeError("down")
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 99000, broken, T0 + 30)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 31), (True, "UNVERIFIED"))
        self.assertFalse(dg.load(self.d).get("halted"))

    def test_real_loss_after_withdrawal_still_latches(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 70000, flows(-20000), T0 + 60)  # 20k out, then 10k real loss (-12.5 %)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 61), (True, "HALTED"))

    def test_deposit_does_not_hide_a_loss_nor_cause_one(self):
        dg.observe(self.d, 100000, flows(0), T0)
        dg.observe(self.d, 120000, flows(0), T0 + 60)  # deposit raises peak, fine
        dg.observe(self.d, 113000, flows(0), T0 + 120)  # -5.8 % from 120000
        self.assertEqual(dg.buy_blocked(self.d, T0 + 121), (True, "HALTED"))

    def test_unreadable_flows_block_but_do_not_latch(self):
        def bad(since):
            raise RuntimeError("down")
        dg.observe(self.d, 100000, bad, T0)
        dg.observe(self.d, 90000, bad, T0 + 60)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 61), (True, "UNVERIFIED"))
        self.assertFalse(dg.load(self.d)["halted"])
        dg.observe(self.d, 99000, bad, T0 + 120)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 120), (True, "UNVERIFIED"))
        dg.observe(self.d, 99000, flows(0), T0 + 121)
        self.assertEqual(dg.buy_blocked(self.d, T0 + 121), (False, ""))

    def test_stale_value_blocks_buys_without_latch(self):
        dg.observe(self.d, 100000, flows(0), T0)
        self.assertEqual(dg.buy_blocked(self.d, T0 + dg.STALE_SEC + 5), (True, "STALE"))
        self.assertFalse(dg.load(self.d)["halted"])

    def test_public_status_has_no_secrets(self):
        dg.observe(self.d, 100000, flows(0), T0)
        out = dg.public_status(self.d, T0 + 1)
        self.assertFalse(out["buys_blocked"])
        self.assertEqual(set(out) & {"api_key", "account_number"}, set())


class FakeResp:
    status_code = 200
    text = "{}"
    headers = {}

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class RestHookTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        patcher = patch.object(tb, "STATE_DIR", self.d)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = tb.AlpacaRest.__new__(tb.AlpacaRest)
        self.api._cooldowns = {}
        self.api._api_budget = None
        self.api.cfg = type("C", (), {"trading_base": "https://paper-api.alpaca.markets"})()
        self.sent = []
        equity = {"v": "100000"}
        self.equity = equity

        def request(method, url, **kw):
            self.sent.append((method, url))
            if url.endswith("/v2/account"):
                return FakeResp({"equity": equity["v"]})
            if "activities" in url:
                return FakeResp([])
            return FakeResp({"id": "x"})
        self.api.s = type("S", (), {"request": staticmethod(request)})()

    def buy(self):
        return self.api.submit_notional_order("BTC/USD", "buy", 100)

    def test_buy_allowed_after_fresh_equity_then_blocked_after_drop(self):
        self.buy()
        self.assertIn(("POST", "https://paper-api.alpaca.markets/v2/orders"), self.sent)
        self.equity["v"] = "90000"
        self.api.account()
        self.sent.clear()
        with self.assertRaises(tb.AlpacaApiError):
            self.buy()
        self.assertEqual(self.sent, [])  # nothing reached Alpaca

    def test_sells_still_pass_when_halted(self):
        self.api.account()
        self.equity["v"] = "90000"
        self.api.account()
        r = self.api.submit_order("BTC/USD", "sell", 1)
        self.assertEqual(r, {"id": "x"})

    def test_account_read_failure_blocks_buy_fail_closed(self):
        def boom(method, url, **kw):
            raise RuntimeError("net")
        self.api.s = type("S", (), {"request": staticmethod(boom)})()
        with self.assertRaises(tb.AlpacaApiError):
            self.buy()
        self.assertFalse(dg.load(self.d).get("halted"))


if __name__ == "__main__":
    unittest.main()
