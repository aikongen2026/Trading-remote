import tempfile
import unittest

import account_ledger as al


def fill(i, sym, side, q, p, t):
    return {"id": f"id{i}", "activity_type": "FILL", "symbol": sym, "side": side, "qty": str(q),
            "price": str(p), "transaction_time": t, "account_number": "PA999", "order_id": "SECRET"}


ROWS = [fill(1, "AAA", "buy", 10, 10, "2026-03-01T10:00:00Z"),
        fill(2, "AAA", "sell", 10, 11, "2026-03-02T10:00:00Z"),          # +10
        fill(3, "BTC/USD", "buy", 1, 1000, "2026-03-03T10:00:00Z"),
        {"id": "f1", "activity_type": "CFEE", "symbol": "BTC/USD", "qty": "-0.0025", "price": "1000",
         "net_amount": "0", "transaction_time": "2026-03-03T10:00:01Z"},   # coin fee, cost 2.5
        fill(4, "BTC/USD", "sell", 0.9975, 1100, "2026-03-04T10:00:00Z"),  # +99.75
        {"id": "d1", "activity_type": "DIV", "symbol": "AAA", "net_amount": "1.5", "date": "2026-03-05"},
        {"id": "c1", "activity_type": "CSD", "net_amount": "500", "date": "2026-03-06"},
        fill(5, "BBB", "buy", 2, 50, "2026-03-07T10:00:00Z")]


class LedgerTests(unittest.TestCase):
    def test_biggest_trades(self):
        rows = {r["id"]: al.slim(r) for r in ROWS}
        r = al.reconcile(rows, start_equity=100000, equity_now=100000, positions=[])
        a = r["storste_handler"]["aksje"]
        self.assertEqual(a["storste_gevinster"][0]["symbol"], "AAA")
        self.assertEqual(a["storste_gevinster"][0]["hold_dager"], 1.0)
        self.assertEqual(a["topp5_sum"], 10.0)
        self.assertEqual(a["netto_uten_topp5"], 0.0)
        self.assertNotIn("order_id", str(r))

    def test_costs_and_journal(self):
        rows = {r["id"]: al.slim(r) for r in ROWS}
        r = al.reconcile(rows, start_equity=100000, equity_now=100000, positions=[])
        k = r["kostnader"]["krypto"]
        self.assertEqual(k["gebyr_usd"], 2.5)
        self.assertEqual(k["antall_utforelser"], 2)
        self.assertEqual(k["omsetning_usd"], 1000 + 0.9975 * 1100)
        self.assertEqual(r["kostnader"]["aksje"]["gebyr_usd"], 0.0)
        j = r["handelsdagbok"]
        self.assertEqual(j[0]["symbol"], "BBB")  # newest first
        sale = next(e for e in j if e["symbol"] == "AAA" and e["retning"] == "salg")
        self.assertEqual((sale["resultat_usd"], sale["holdt_dager"]), (10.0, 1.0))
        self.assertNotIn("order_id", str(j))

    def test_identity_and_sleeves(self):
        rows = {r["id"]: al.slim(r) for r in ROWS}
        pos = [{"symbol": "BBB", "unrealized_pl": "4"}]
        eq = 100000 + 500 + 10 + 99.75 - 2.5 + 1.5 + 4 + 0.25   # 0.25 unexplained
        r = al.reconcile(rows, start_equity=100000, equity_now=eq, positions=pos)
        self.assertEqual(r["per_del"]["aksje"]["realisert"], 10.0)
        self.assertEqual(r["per_del"]["krypto"]["realisert"], 99.75)
        self.assertEqual(r["per_del"]["krypto"]["gebyr"], -2.5)
        self.assertEqual(r["per_del"]["aksje"]["urealisert"], 4.0)
        self.assertEqual(r["annet"]["innskudd_netto"], 500.0)
        self.assertEqual(r["rest"], 0.25)
        self.assertEqual(r["per_periode"]["for_11_des"]["aksje"]["realisert"], 10.0)
        self.assertEqual(r["per_del"]["aksje"]["snitt_gevinst"], 10.0)
        self.assertEqual(r["per_periode"]["for_11_des"]["krypto"]["gebyr"], -2.5)
        self.assertEqual(r["sum_deler"] + r["rest"], r["endring_uten_innskudd"])

    def test_dividend_rows_are_listed_with_symbol(self):
        rows = {r["id"]: al.slim(r) for r in ROWS}
        r = al.reconcile(rows, start_equity=100000, equity_now=100000, positions=[])
        self.assertEqual(r["utbytte_rader"], [{"dato": "2026-03-05", "symbol": "AAA", "type": "DIV", "netto": 1.5}])
        self.assertEqual(r["per_del"]["aksje"]["utbytte"], 1.5)

    def test_opening_deposit_ignored(self):
        rows = {"c0": al.slim({"id": "c0", "activity_type": "CSD", "net_amount": "100000", "date": "2026-02-13"})}
        r = al.reconcile(rows, start_equity=100000, equity_now=100010, positions=[], start_day="2026-02-13")
        self.assertEqual(r["annet"]["innskudd_netto"], 0.0)
        self.assertEqual(r["rest"], 10.0)

    def test_no_secrets_stored(self):
        text = str([al.slim(r) for r in ROWS])
        for bad in ("PA999", "SECRET", "account_number", "order_id"):
            self.assertNotIn(bad, text)

    def test_sync_incremental_and_resume(self):
        allrows = [fill(i, "AAA", "buy", 1, 1, f"2026-03-01T10:{i % 60:02d}:00Z") for i in range(250)]
        calls = []

        def page(params):
            calls.append(dict(params))
            tok = params.get("page_token")
            start = 0 if not tok else int(tok[2:]) + 1
            return allrows[start:start + 100]
        with tempfile.TemporaryDirectory() as d:
            data = al.sync(page, d, max_pages=2)
            self.assertFalse(data["complete"])
            self.assertEqual(len(data["rows"]), 200)
            data = al.sync(page, d)
            self.assertTrue(data["complete"])
            self.assertEqual(len(al.load(d)["rows"]), 250)   # deduped by id

    def test_unmatched_sell_reported(self):
        rows = {"1": al.slim(fill(1, "ZZZ", "sell", 3, 5, "2026-03-01T10:00:00Z"))}
        r = al.reconcile(rows, start_equity=100, equity_now=100, positions=[])
        self.assertEqual(r["ikke_matchede_salg"], {"ZZZ": 3.0})


if __name__ == "__main__":
    unittest.main()
