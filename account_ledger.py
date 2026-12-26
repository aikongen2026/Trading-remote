"""Read-only account ledger (/api/regnskap): full Alpaca PAPER activity history and a
per-sleeve reconciliation against the account equity change.

Never places or changes orders. Only whitelisted fields are stored or shown (no account
numbers, order ids or keys). The full list is fetched once, later runs fetch only what is new.
Identity checked: equity_now - start - net_deposits = realised + unrealised + fees + dividends
+ interest + other_cash + remainder. The remainder is reported, never hidden.
"""
from __future__ import annotations

import json
import os
import re
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

FILE = "account_ledger.json"
START_AFTER = "2026-02-01T00:00:00Z"
PAGE_SIZE = 100
# Period cutoffs (UTC date): Claude took over 2026-12-11; today's stock engine started 2026-12-18.
PERIODS = (("for_11_des", "0000-00-00"), ("11_til_17_des", "2026-12-11"), ("fra_18_des", "2026-12-18"))
MAX_PAGES_PER_RUN = 40
CACHE_SECONDS = 300
_FIELDS = ("id", "activity_type", "transaction_time", "date", "symbol", "side", "qty", "price",
           "net_amount", "activity_sub_type", "status")
_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def _clean(v: Any) -> str:
    return re.sub(r"[^A-Za-z0-9_:./+ -]", "", str(v))[:60]


def _num(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def sleeve(symbol: str) -> str:
    s = str(symbol or "").upper()
    return "krypto" if "/" in s or (s.endswith("USD") and len(s) > 4) else "aksje"


def _when(row: Dict[str, Any]) -> str:
    return str(row.get("transaction_time") or row.get("date") or "")


def slim(row: Dict[str, Any]) -> Dict[str, Any]:
    return {k: _clean(row[k]) for k in _FIELDS if row.get(k) not in (None, "")}


def load(state_dir: Any) -> Dict[str, Any]:
    try:
        data = json.loads((Path(state_dir) / FILE).read_text(encoding="utf-8"))
        if isinstance(data.get("rows"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {"rows": {}, "complete": False}


def save(state_dir: Any, data: Dict[str, Any]) -> None:
    p = Path(state_dir) / FILE
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, p)


def sync(get_page: Callable[[Dict[str, Any]], List[Dict[str, Any]]], state_dir: Any,
         max_pages: int = MAX_PAGES_PER_RUN) -> Dict[str, Any]:
    """get_page(params) -> list of activities. Fetches oldest first, resuming from the stored cursor."""
    data = load(state_dir)
    rows = data["rows"]
    after = data.get("cursor") or START_AFTER
    token = None
    done = False
    for _ in range(max_pages):
        params: Dict[str, Any] = {"direction": "asc", "page_size": PAGE_SIZE, "after": after}
        if token:
            params["page_token"] = token
        batch = [r for r in get_page(params) if isinstance(r, dict) and r.get("id")]
        for r in batch:
            rows[str(r["id"])] = slim(r)
        if len(batch) < PAGE_SIZE:
            done = True
            break
        token = str(batch[-1]["id"])
    if rows:
        last = max(_when(r) for r in rows.values())
        try:  # re-read one day back next time; duplicates are dropped by id
            dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            data["cursor"] = (dt - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    data["complete"] = done
    data["synced_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    save(state_dir, data)
    return data


def _period(day: str) -> str:
    name = PERIODS[0][0]
    for n, start in PERIODS:
        if day >= start:
            name = n
    return name


def _r(x: float) -> float:
    return round(x, 2)


def _days(a: str, b: str) -> float:
    try:
        return max(0.0, (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days)
    except ValueError:
        return 0.0


def concentration(closed: List[Dict[str, Any]], top: int = 10) -> Dict[str, Any]:
    """Read-only aggregate of closed trades: how much of the result the biggest trades carry."""
    out: Dict[str, Any] = {}
    for dl in ("aksje", "krypto"):
        rows = sorted((c for c in closed if c["del_"] == dl), key=lambda c: -c["pl"])
        if not rows:
            continue
        gross = sum(c["pl"] for c in rows if c["pl"] > 0)
        net = sum(c["pl"] for c in rows)
        fmt = lambda c: dict(symbol=c["symbol"], solgt=c["solgt"], hold_dager=c["hold_dager"],
                             pl=_r(c["pl"]), pl_pst=round(c["pl_pst"], 1))
        month: Dict[str, float] = defaultdict(float)
        sym: Dict[str, float] = defaultdict(float)
        hold = {"0": [0, 0.0], "1-2": [0, 0.0], "3-9": [0, 0.0], "10+": [0, 0.0]}
        for c in rows:
            month[c["solgt"][:7]] += c["pl"]
            sym[c["symbol"]] += c["pl"]
            h = c["hold_dager"]
            k = "0" if h < 1 else "1-2" if h < 3 else "3-9" if h < 10 else "10+"
            hold[k][0] += 1
            hold[k][1] += c["pl"]
        out[dl] = {
            "antall_lukkede": len(rows), "netto_realisert": _r(net), "sum_gevinster": _r(gross),
            "storste_gevinster": [fmt(c) for c in rows[:top]],
            "storste_tap": [fmt(c) for c in rows[-5:][::-1]],
            "topp5_sum": _r(sum(c["pl"] for c in rows[:5])), "topp10_sum": _r(sum(c["pl"] for c in rows[:10])),
            "netto_uten_topp5": _r(net - sum(c["pl"] for c in rows[:5])),
            "netto_uten_topp10": _r(net - sum(c["pl"] for c in rows[:10])),
            "per_maaned": {k: _r(v) for k, v in sorted(month.items())},
            "per_symbol_topp": dict(sorted(((k, _r(v)) for k, v in sym.items()), key=lambda kv: -kv[1])[:10]),
            "per_symbol_bunn": dict(sorted(((k, _r(v)) for k, v in sym.items()), key=lambda kv: kv[1])[:5]),
            "per_holdetid": {k: {"antall": v[0], "pl": _r(v[1])} for k, v in hold.items()},
        }
    return out


def _costs(S: Dict[str, Dict[str, Any]], turnover: Dict[str, float]) -> Dict[str, Any]:
    """Fees actually charged by the broker, per sleeve. Slippage is not in the broker data."""
    out: Dict[str, Any] = {}
    for n, sl in S.items():
        fee = -sl["gebyr"]
        trades = sl["handler_kjop"] + sl["handler_salg"]
        out[n] = {"gebyr_usd": _r(fee), "omsetning_usd": _r(turnover[n]), "antall_utforelser": trades,
                  "gebyr_pst_av_omsetning": round(fee / turnover[n] * 100, 3) if turnover[n] else 0.0,
                  "gebyr_per_utforelse_usd": _r(fee / trades) if trades else 0.0}
    out["merknad"] = "Kun gebyr fra megleren. Prisglidning (slippage) finnes ikke i meglerdata."
    return out


def reconcile(rows: Dict[str, Dict[str, Any]], *, start_equity: float, equity_now: float,
              positions: List[Dict[str, Any]], start_day: str = "") -> Dict[str, Any]:
    """Deposits dated on or before start_day are the opening balance already inside start_equity."""
    acts = sorted(rows.values(), key=_when)
    lots: Dict[str, deque] = defaultdict(deque)
    S = {n: dict(realisert=0.0, urealisert=0.0, gebyr=0.0, utbytte=0.0, handler_kjop=0, handler_salg=0,
                 vinnere=0, tapere=0) for n in ("aksje", "krypto")}
    per = {n: {sl: dict(realisert=0.0, gebyr=0.0, salg=0, vinnere=0, tapere=0) for sl in ('aksje', 'krypto')} for n, _ in PERIODS}
    wl = {sl: dict(win=0.0, loss=0.0) for sl in ('aksje', 'krypto')}
    other = dict(innskudd_netto=0.0, rente=0.0, annet=0.0)
    unmatched: Dict[str, float] = defaultdict(float)
    unsupported = 0
    closed: List[Dict[str, Any]] = []
    turnover = {"aksje": 0.0, "krypto": 0.0}
    journal: List[Dict[str, Any]] = []
    dividends: List[Dict[str, Any]] = []
    for a in acts:
        t = str(a.get("activity_type") or "").upper()
        sym = str(a.get("symbol") or "")
        net = _num(a.get("net_amount")) or 0.0
        if t in ("FILL", "PARTIAL_FILL"):
            q, p = _num(a.get("qty")), _num(a.get("price"))
            side = str(a.get("side") or "").lower()
            if not q or q <= 0 or not p or p <= 0 or not sym:
                unsupported += 1
                continue
            sl = S[sleeve(sym)]
            turnover[sleeve(sym)] += q * p
            entry = dict(dato=_when(a)[:16].replace("T", " "), symbol=sym, del_=sleeve(sym),
                         retning="kjøp" if side == "buy" else "salg", antall=round(q, 6),
                         pris=round(p, 4), verdi=_r(q * p))
            journal.append(entry)
            if side == "buy":
                lots[sym].append([q, p, _when(a)[:10]])
                sl["handler_kjop"] += 1
            elif side == "sell":
                sl["handler_salg"] += 1
                pl = 0.0
                cost_sum = 0.0
                hold_w = 0.0
                qty_sold = q
                while q > 1e-9:
                    if not lots[sym]:
                        unmatched[sym] += q
                        break
                    lot = lots[sym][0]
                    m = min(q, lot[0])
                    pl += m * (p - lot[1])
                    cost_sum += m * lot[1]
                    hold_w += m * _days(lot[2] if len(lot) > 2 else "", _when(a)[:10])
                    lot[0] -= m
                    q -= m
                    if lot[0] <= 1e-9:
                        lots[sym].popleft()
                matched = qty_sold - max(q, 0.0)
                if matched > 1e-9 and cost_sum > 0:
                    entry["resultat_usd"] = _r(pl)
                    entry["holdt_dager"] = round(hold_w / matched, 1)
                    closed.append(dict(symbol=sym, del_=sleeve(sym), solgt=_when(a)[:10],
                                       hold_dager=round(hold_w / matched, 1), pl=pl, pl_pst=pl / cost_sum * 100))
                sl["realisert"] += pl
                pb = per[_period(_when(a)[:10])][sleeve(sym)]
                pb["realisert"] += pl
                pb["salg"] += 1
                pb["vinnere" if pl > 0 else "tapere"] += 1
                wl[sleeve(sym)]["win" if pl > 0 else "loss"] += pl
                sl["vinnere" if pl > 0 else "tapere"] += 1
            else:
                unsupported += 1
        elif t == "CFEE":
            q, p = _num(a.get("qty")), _num(a.get("price"))
            before = S["krypto"]["gebyr"]
            if net != 0:
                S["krypto"]["gebyr"] += net
            elif q and q < 0 and p and p > 0 and sym:  # fee taken in coins: cost of the coins lost
                left, cost = -q, 0.0
                key = next((k for k in lots if k.replace("/", "") == sym.replace("/", "")), sym)
                while left > 1e-12 and lots[key]:
                    lot = lots[key][0]
                    m = min(left, lot[0])
                    cost += m * lot[1]
                    lot[0] -= m
                    left -= m
                    if lot[0] <= 1e-9:
                        lots[key].popleft()
                S["krypto"]["gebyr"] -= cost if cost else -q * p
            per[_period(_when(a)[:10])]["krypto"]["gebyr"] += S["krypto"]["gebyr"] - before
        elif t in ("CSD", "CSR", "JNLC"):
            if start_day and str(a.get("date") or _when(a))[:10] <= start_day:
                continue
            other["innskudd_netto"] += net
        elif t == "CSW":
            other["innskudd_netto"] += -abs(net)
        elif t.startswith("DIV"):
            S[sleeve(sym)]["utbytte"] += net
            dividends.append({"dato": _when(a)[:10], "symbol": sym, "type": t, "netto": _r(net)})
        elif t.startswith("INT"):
            other["rente"] += net
        elif t == "FEE":
            S[sleeve(sym) if sym else "aksje"]["gebyr"] += net
            per[_period(_when(a)[:10])][sleeve(sym) if sym else "aksje"]["gebyr"] += net
        else:
            other["annet"] += net
    for p in positions:
        u = _num(p.get("unrealized_pl"))
        if u is not None:
            S[sleeve(p.get("symbol"))]["urealisert"] += u
    parts = (sum(s["realisert"] + s["urealisert"] + s["gebyr"] + s["utbytte"] for s in S.values())
             + other["rente"] + other["annet"])
    change = equity_now - start_equity - other["innskudd_netto"]
    rest = change - parts
    out_s = {}
    for n, s in S.items():
        netto = s["realisert"] + s["urealisert"] + s["gebyr"] + s["utbytte"]
        out_s[n] = {k: (_r(v) if isinstance(v, float) else v) for k, v in s.items()}
        out_s[n]["netto_etter_kostnader"] = _r(netto)
        out_s[n]["snitt_gevinst"] = _r(wl[n]["win"] / s["vinnere"]) if s["vinnere"] else 0.0
        out_s[n]["snitt_tap"] = _r(wl[n]["loss"] / s["tapere"]) if s["tapere"] else 0.0
    return {"start_equity": _r(start_equity), "equity_naa": _r(equity_now),
            "endring_usd": _r(equity_now - start_equity), "endring_pst": round((equity_now / start_equity - 1) * 100, 2),
            "per_del": out_s,
            "per_periode": {n: {sl: {k: (_r(v) if isinstance(v, float) else v) for k, v in d.items()}
                                for sl, d in sd.items()} for n, sd in per.items()},
            "perioder_fra": dict(PERIODS), "annet": {k: _r(v) for k, v in other.items()},
            "sum_deler": _r(parts), "endring_uten_innskudd": _r(change), "rest": _r(rest),
            "storste_handler": concentration(closed),
            "kostnader": _costs(S, turnover),
            "handelsdagbok": journal[-40:][::-1],
            "utbytte_rader": dividends[-40:][::-1],
            "ikke_matchede_salg": {k: round(v, 6) for k, v in unmatched.items()},
            "ustottede_rader": unsupported, "antall_aktiviteter": len(acts)}


def build(api: Any, state_dir: Any, now: Optional[float] = None) -> Dict[str, Any]:
    base = api.cfg.trading_base

    def get_page(params):
        return api._req("GET", f"{base}/v2/account/activities", params=params)

    out: Dict[str, Any] = {"ok": True, "paper_only": True,
                           "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    try:
        data = sync(get_page, state_dir)
    except Exception as exc:  # class name only: never echo URLs or headers
        data = load(state_dir)
        out["sync_error"] = type(exc).__name__
    out["historikk_komplett"] = bool(data.get("complete"))
    try:
        hist = api.portfolio_history("1A", "1D", continuous=False)
        import alpaca_historikk
        series = alpaca_historikk.equity_series(hist)
        start = series[0][1] if series else 100000.0
        equity_now = float(api._req("GET", f"{base}/v2/account").get("equity"))
        pos = api._req("GET", f"{base}/v2/positions")
        out["avstemming"] = reconcile(data["rows"], start_equity=start, equity_now=equity_now,
                                      positions=[p for p in pos if isinstance(p, dict)],
                                      start_day=series[0][0] if series else "")
        out["fra_dag"] = series[0][0] if series else None
    except Exception as exc:
        out["ok"] = False
        out["error"] = type(exc).__name__
    return out


def cached_build(make_api: Callable[[], Any], state_dir: Any, ttl: float = CACHE_SECONDS) -> Dict[str, Any]:
    if _CACHE["data"] is not None and time.time() - _CACHE["at"] < ttl:
        return _CACHE["data"]
    api = make_api()
    try:
        data = build(api, state_dir)
    finally:
        try:
            api.s.close()
        except Exception:
            pass
    if data.get("ok"):
        _CACHE.update(at=time.time(), data=data)
    return data
