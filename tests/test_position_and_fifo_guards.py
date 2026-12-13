"""Synthetic regressions for short / unknown-basis positions and FIFO ledgers.

Offline only: no broker, network, orders or production state. The broker and
execution guard are mocks or temporary-directory instances.
"""
import ast
import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import trade_export
from execution_guard import ExecutionGuard
from position_state import (FLAT, LONG, LONG_BASIS_MISSING, SHORT, UNKNOWN,
                            entry_position_allowed, hold_non_flat_position,
                            position_state)
from report_streaming import ReportStore

ROOT = Path(__file__).resolve().parents[1]


def fill(identity, side, qty, price, ts, symbol="XYZ"):
    return {"id": identity, "activity_type": "FILL", "symbol": symbol, "side": side,
            "qty": qty, "price": price, "transaction_time": ts, "order_id": "o" + identity}


def both_ledgers(test, fills, positions=None):
    """Run the in-memory and disk FIFO; they must agree exactly."""
    expected_coverage = {}
    expected = trade_export._trade_ledger(fills, expected_coverage, positions=positions)
    with ReportStore() as store:
        coverage = {}
        actual = list(trade_export._trade_ledger(store.add("fills", list(reversed(fills))),
                                                 coverage, positions=positions))
    test.assertEqual(actual, expected)
    test.assertEqual(coverage, expected_coverage)
    return expected, expected_coverage


class PositionStateTests(unittest.TestCase):
    def test_classification(self):
        self.assertEqual(position_state(0, None), FLAT)
        self.assertEqual(position_state(1e-12, 0), LONG_BASIS_MISSING)
        self.assertEqual(position_state(-1e-12, 100), SHORT)
        self.assertEqual(position_state(5, 101.5), LONG)
        self.assertEqual(position_state(-10, 50), SHORT)
        self.assertEqual(position_state(5, 0), LONG_BASIS_MISSING)
        self.assertEqual(position_state(5, None), LONG_BASIS_MISSING)
        self.assertEqual(position_state(5, float("nan")), LONG_BASIS_MISSING)
        self.assertEqual(position_state(float("nan"), 1), UNKNOWN)
        self.assertEqual(position_state("x", 1), UNKNOWN)
        self.assertEqual(position_state(None, None), UNKNOWN)
        # A long whose live price is required (crypto management) but missing.
        self.assertEqual(position_state(1, 100, price=None, require_price=True), LONG_BASIS_MISSING)
        self.assertEqual(position_state(1, 100, price=101, require_price=True), LONG)

    def test_only_flat_allows_new_entries(self):
        for state in (LONG, SHORT, LONG_BASIS_MISSING, UNKNOWN):
            self.assertFalse(entry_position_allowed(state), state)
        self.assertTrue(entry_position_allowed(FLAT))


class NonFlatHoldMockTests(unittest.TestCase):
    """Findings 1 and 5 with a mocked execution guard and order callback."""

    def run_hold(self, state, has_exit):
        guard = MagicMock()
        guard.get_exit.return_value = {"reason": "STOP"} if has_exit else None
        advance = MagicMock(return_value="EXIT_PENDING")
        st = {"pos_qty": -10 if state == SHORT else 5, "debug": {}}
        action = hold_non_flat_position(st, state, market="STOCK", symbol="XYZ",
                                        guard=guard, advance_existing_exit=advance)
        return action, st, guard, advance

    def test_short_blocks_entry_and_keeps_exit_and_plan(self):
        for has_exit in (False, True):
            action, st, guard, advance = self.run_hold(SHORT, has_exit)
            self.assertEqual(action, "SHORT_POSITION_UNSUPPORTED")
            self.assertEqual(st["action"], action)
            guard.block_entry.assert_called_once_with("STOCK", "XYZ", "short_position_unsupported")
            guard.clear_exit.assert_not_called()
            guard.rearm_entry.assert_not_called()
            # Never buys to cover, never sells more: no order path at all.
            advance.assert_not_called()

    def test_long_without_basis_holds_but_continues_existing_exit(self):
        action, st, guard, advance = self.run_hold(LONG_BASIS_MISSING, False)
        self.assertEqual(action, "POSITION_BASIS_MISSING")
        guard.block_entry.assert_called_once_with("STOCK", "XYZ", "position_basis_missing")
        guard.clear_exit.assert_not_called()
        advance.assert_not_called()
        action, st, guard, advance = self.run_hold(LONG_BASIS_MISSING, True)
        # An already requested risk-reducing exit of the real long qty goes on.
        advance.assert_called_once_with()
        self.assertEqual(action, "EXIT_PENDING")
        guard.clear_exit.assert_not_called()

    def test_unknown_quantity_blocks(self):
        action, st, guard, advance = self.run_hold(UNKNOWN, True)
        self.assertEqual(action, "POSITION_UNKNOWN")
        advance.assert_not_called()
        guard.clear_exit.assert_not_called()


class ExecutionGuardShortTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.guard = ExecutionGuard(self.tmp.name)

    def test_negative_or_invalid_qty_never_reports_done_or_submits(self):
        for qty in (-5.0, float("nan"), float("-inf"), None, "", False, True):
            with self.subTest(qty=qty):
                self.guard.start_exit("STOCK", "XYZ", 5, "STOP")
                api = MagicMock()
                action = self.guard.advance_exit(api, [], market="STOCK", symbol="XYZ",
                                                 position_qty=qty, reason="STOP",
                                                 regular_market_open=True)
                self.assertEqual(action, "EXIT_RECONCILE_REQUIRED")
                self.assertIsNotNone(self.guard.get_exit("STOCK", "XYZ"))
                api.submit_order.assert_not_called()
                api.cancel_order.assert_not_called()
                self.guard.clear_exit("STOCK", "XYZ")

    def test_flat_still_completes(self):
        self.guard.start_exit("STOCK", "XYZ", 5, "STOP")
        self.assertEqual(self.guard.advance_exit(MagicMock(), [], market="STOCK", symbol="XYZ",
                                                 position_qty=0.0, reason="POSITION_CLOSED"),
                         "EXIT_DONE")


class TradingBotWiringTests(unittest.TestCase):
    """The engine loop needs a live broker; assert the guarded gates are wired."""

    @classmethod
    def setUpClass(cls):
        cls.src = (ROOT / "trading_bot.py").read_text(encoding="utf-8")

    def test_no_entry_gate_treats_negative_quantity_as_flat(self):
        self.assertNotIn('st["pos_qty"] <= 0', self.src)
        tree = ast.parse(self.src)
        gates = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "entry_position_allowed"]
        self.assertGreaterEqual(len(gates), 3)

    def test_both_markets_hold_non_flat_positions_before_flat_cleanup(self):
        self.assertEqual(self.src.count("hold_non_flat_position("), 2)
        for market in ("STOCK", "CRYPTO"):
            hold = self.src.index(f'market="{market}", symbol=sym, guard=execution_guard')
            cleanup = self.src.index('reason="POSITION_CLOSED"', hold)
            self.assertLess(hold, cleanup)


class FifoLedgerTests(unittest.TestCase):
    def test_legacy_without_positions_is_unchanged(self):
        rows, cov = both_ledgers(self, [
            fill("1", "sell", 10, 50, "2026-12-01T10:00:00Z"),
            fill("2", "buy", 10, 40, "2026-12-01T10:05:00Z"),
            fill("3", "sell", 10, 41, "2026-12-01T11:00:00Z")])
        self.assertEqual([r["gross_pnl_usd"] for r in rows], [10.0])
        self.assertFalse(cov["inventory_reconciled"])

    def test_short_cover_is_not_a_long_lot(self):
        rows, cov = both_ledgers(self, [
            fill("1", "sell", 10, 50, "2026-12-01T10:00:00Z"),
            fill("2", "buy", 10, 40, "2026-12-01T10:05:00Z"),
            fill("3", "buy", 10, 60, "2026-12-01T11:00:00Z"),
            fill("4", "sell", 10, 61, "2026-12-01T11:30:00Z")], positions=[])
        self.assertEqual([(r["entry_price"], r["exit_price"], r["gross_pnl_usd"]) for r in rows],
                         [(60.0, 61.0, 10.0)])
        self.assertTrue(cov["inventory_reconciled"])
        self.assertEqual(cov["short_cover_qty_by_symbol"], {"XYZ": 10.0})
        self.assertEqual(cov["unclosed_buy_qty_by_symbol"], {})
        self.assertEqual(cov["unmatched_sell_qty_by_symbol"], {"XYZ": 10.0})

    def test_open_short_position_at_cutoff(self):
        rows, cov = both_ledgers(self, [
            fill("1", "sell", 10, 50, "2026-12-01T10:00:00Z")],
            positions=[{"symbol": "XYZ", "qty": "-10", "side": "short"}])
        self.assertEqual(rows, [])
        self.assertEqual(cov["opening_unknown_basis_qty_by_symbol"], {})
        self.assertEqual(cov["unclosed_buy_qty_by_symbol"], {})

    def test_pre_history_inventory_is_closed_first_without_invented_basis(self):
        rows, cov = both_ledgers(self, [
            fill("1", "buy", 10, 100, "2026-12-01T10:00:00Z"),
            fill("2", "sell", 10, 90, "2026-12-01T11:00:00Z")],
            positions=[{"symbol": "XYZ", "qty": "10", "side": "long"}])
        self.assertEqual(rows, [])
        self.assertEqual(cov["opening_unknown_basis_qty_by_symbol"], {"XYZ": 10.0})
        self.assertEqual(cov["missing_basis_sell_qty_by_symbol"], {"XYZ": 10.0})
        self.assertEqual(cov["unclosed_buy_qty_by_symbol"], {"XYZ": 10.0})

    def test_crypto_aliases_match_and_keep_slash_display(self):
        for positions in (None, []):
            rows, cov = both_ledgers(self, [
                fill("1", "buy", 1, 100, "2026-12-01T10:00:00Z", symbol="BTC/USD"),
                fill("2", "sell", 1, 110, "2026-12-01T11:00:00Z", symbol="BTCUSD")],
                positions=positions)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["symbol"], "BTC/USD")
            self.assertEqual(rows[0]["gross_pnl_usd"], 10.0)
            self.assertEqual(cov["unmatched_sell_qty_by_symbol"], {})
            self.assertEqual(cov["unclosed_buy_qty_by_symbol"], {})

    def test_invalid_positions_fall_back_to_unreconciled(self):
        rows, cov = both_ledgers(self, [
            fill("1", "buy", 1, 10, "2026-12-01T10:00:00Z"),
            fill("2", "sell", 1, 11, "2026-12-01T11:00:00Z")],
            positions=[{"symbol": "XYZ", "qty": "nan"}])
        self.assertFalse(cov["inventory_reconciled"])
        self.assertEqual(len(rows), 1)


class FakeApi:
    def __init__(self, fills, snapshots):
        self.cfg = type("Cfg", (), {"trading_base": "https://paper-api.alpaca.markets", "paper": True})()
        self._fills = fills
        self._snapshots = list(snapshots)

    def _req(self, method, url, params=None):
        assert method == "GET"
        return self._fills

    def positions(self):
        item = self._snapshots.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class RealizedWinningTradesTests(unittest.TestCase):
    def fills(self):
        now = datetime.now(timezone.utc)
        t = lambda h: (now - timedelta(hours=h)).isoformat()
        return [fill("1", "sell", 10, 50, t(5)), fill("2", "buy", 10, 40, t(4)),
                fill("3", "buy", 10, 60, t(3)), fill("4", "sell", 10, 61, t(2))]

    def test_stable_snapshot_removes_phantom_short_cover_gain(self):
        result = trade_export.realized_winning_trades(FakeApi(self.fills(), [[], []]), 1)
        self.assertEqual(result["winner_count"], 1)
        self.assertTrue(math.isclose(result["gross_profit_usd"], 10.0))
        self.assertTrue(result["fill_matching_coverage"]["inventory_reconciled"])

    def test_moving_or_failed_snapshot_is_not_used(self):
        moved = [[], [{"symbol": "XYZ", "qty": "1", "side": "long"}]]
        for snapshots in (moved, [RuntimeError("down"), []]):
            result = trade_export.realized_winning_trades(FakeApi(self.fills(), snapshots), 1)
            self.assertFalse(result["fill_matching_coverage"]["inventory_reconciled"])

    def test_cutoff_must_include_first_snapshot_boundary(self):
        start = datetime(2026, 12, 13, 1, 0, tzinfo=timezone.utc)
        fills = [
            fill("1", "buy", 1, 100, (start-timedelta(hours=2)).isoformat()),
            fill("2", "sell", 1, 110, (start-timedelta(hours=1)).isoformat()),
            fill("3", "buy", 1, 120, (start+timedelta(seconds=1)).isoformat()),
        ]
        snapshot = [{"symbol": "XYZ", "qty": "1", "side": "long"}]
        with patch("trade_export._now", side_effect=[start, start+timedelta(seconds=2)]):
            result = trade_export.realized_winning_trades(FakeApi(fills, [snapshot, snapshot]), 1)
        self.assertFalse(result["fill_matching_coverage"]["inventory_reconciled"])

    def test_quantity_adjustment_cannot_be_inferred_as_opening_short(self):
        start = datetime.now(timezone.utc)-timedelta(hours=5)
        t = lambda i: (start+timedelta(minutes=i)).isoformat()
        fills = [fill("1", "buy", 1, 100, t(1), "BTC/USD"),
                 fill("2", "sell", 1, 110, t(2), "BTC/USD"),
                 fill("3", "buy", 1, 200, t(3), "BTC/USD"),
                 {"id": "fee", "activity_type": "CFEE", "symbol": "BTC/USD",
                  "qty": "-0.1", "transaction_time": t(4)},
                 fill("4", "sell", 0.9, 220, t(5), "BTC/USD")]
        result = trade_export.realized_winning_trades(FakeApi(fills, [[], []]), 1)
        self.assertFalse(result["fill_matching_coverage"]["inventory_reconciled"])
        self.assertEqual(result["fill_matching_coverage"]["short_cover_qty_by_symbol"], {})


class BrokerPositionBoundaryTests(unittest.TestCase):
    def test_invalid_position_response_is_not_a_fresh_flat_snapshot(self):
        from trading_bot import AlpacaRest
        from types import SimpleNamespace
        api = object.__new__(AlpacaRest)
        api.cfg = SimpleNamespace(trading_base="https://paper-api.alpaca.markets")
        valid = [{"symbol": "AAPL", "qty": "1", "side": "long",
                  "avg_entry_price": "100"}]
        for response in (
            None, {}, [{"symbol": "AAPL"}],
            [{"symbol": "AAPL", "qty": None}],
            [{"symbol": "AAPL", "qty": ""}],
            [{"symbol": "AAPL", "qty": "nan"}],
            [{"symbol": "AAPL", "qty": True}],
            [{"symbol": "AAPL", "qty": "1", "side": "short"}],
            [{"symbol": "AAPL", "qty": "-1", "side": "long"}],
            valid + valid,
        ):
            with self.subTest(response=response):
                api._req = MagicMock(return_value=response)
                with self.assertRaises(ValueError):
                    api.positions()
        for response in ([], valid, [{"symbol": "XYZ", "qty": "-2", "side": "short"}]):
            api._req = MagicMock(return_value=response)
            self.assertEqual(api.positions(), response)

    def test_invalid_fill_prevents_reconciled_inventory_claim(self):
        rows, cov = both_ledgers(self, [
            fill("1", "buy", 1, 100, "2026-12-01T10:00:00Z"),
            fill("2", "sell", "bad", 110, "2026-12-01T11:00:00Z"),
        ], positions=[])
        self.assertFalse(cov["inventory_reconciled"])
        self.assertEqual(cov["invalid_fill_rows"], 1)


if __name__ == "__main__":
    unittest.main()
