"""Read-only, gross USD results from confirmed Alpaca account activities.

The visible window is seven days, while the caller supplies a wider, complete
history and a reconciled position snapshot. Unknown opening inventory is never
assigned the price of a later purchase. No trading decisions or HTTP calls.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
import json
import math
import re
from zoneinfo import ZoneInfo

WINDOW_DAYS = 7
HISTORY_DAYS = 35
MAX_ACTIVITY_ROWS = 50000
MAX_SYMBOLS = 2000
# These activities may change quantity, identifiers, or the price basis. Their
# exact adjustments are intentionally not guessed by this display calculator.
BASIS_EVENTS = frozenset({
    "SPLIT", "SPIN", "MA", "NC", "REO", "REORG", "ACATS", "JNLS", "FOPT",
    "OCT", "OPASN", "OPEXC", "OPTRD", "OPCA", "CORR", "ALLOC", "CFEE",
    "SDIV", "STOCK_DIVIDEND", "SC", "SSO", "SSP", "OPEXP", "OPXRC",
})
CASH_EVENTS = frozenset({
    "DIV", "DIVCGL", "DIVCGS", "DIVNRA", "DIVROC", "DIVTXEX", "DIVFT",
    "DIVTW", "DIVWH", "INT", "INTNRA", "INTWH", "CSD", "CSR", "CSW", "JNLC",
    "FEE", "PTR", "PTC", "PASS_THRU_CHARGE", "PASS_THRU_REBATE",
    "TRANS", "ACATC", "DIVFEE", "INTTW", "CGD",
})
ZERO = Decimal("0")
EPSILON = Decimal("0.000000001")


def canonical_symbol(value):
    """Match the dashboard's slash/no-slash Alpaca crypto aliases."""
    text = str(value or "").strip().upper().replace("/", "")
    return text if re.fullmatch(r"[A-Z0-9._-]{1,30}", text) else ""


def _date(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _number(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _output(value):
    number = float(value.quantize(Decimal("0.000001")))
    return number if math.isfinite(number) else None


def _cash_activity(row, kind):
    """Recognize documented money movements without treating entitlement as stock.

    Alpaca's account-activities NTA example has DIV qty=2, net_amount=1.02,
    per_share_amount=.51. That qty counts shares contributing to a payment;
    it is not an inventory adjustment. These optional numeric fields can be
    absent, but an explicit stock-adjustment subtype always takes precedence.
    Reference: https://docs.alpaca.markets/us/docs/account-activities
    """
    subtype = str(row.get("activity_sub_type") or "").strip().upper()
    if kind not in CASH_EVENTS or subtype in BASIS_EVENTS or _number(row.get("net_amount")) is None:
        return False
    for field in ("qty", "per_share_amount"):
        raw = row.get(field)
        if raw is not None and raw != "" and _number(raw) is None:
            return False
    return True


SHORT_SIDES=frozenset({"sell_short","sell_short_exempt"})


def cash_crypto_fee(row):
    """Recognize only a posted, explicit USD cash debit, not a coin fee.

    Alpaca charges crypto fees in the received asset; USD-spot sales can
    incur USD cash fees. A coin-quantity deduction can also carry currency
    USD and a reference price, so currency alone never proves cash-only.
    Gross trade P/L excludes cash fees, without allocating them to symbols.
    https://docs.alpaca.markets/us/docs/crypto-fees
    """
    if (not isinstance(row,dict)
            or str(row.get("activity_type") or row.get("type") or "").upper()!="CFEE"
            or not row.get("id") or row.get("symbol") not in (None,"")
            or str(row.get("currency") or "").upper()!="USD"
            or str(row.get("status") or "").lower()!="executed"
            or str(row.get("asset_class") or "").lower() not in ("","crypto")
            or str(row.get("activity_sub_type") or "").strip().upper() in BASIS_EVENTS-{"CFEE"}):
        return False
    amount=_number(row.get("net_amount"))
    if amount is None or amount>=ZERO:
        return False
    for key in ("qty","price"):
        if row.get(key) not in (None,"") and _number(row.get(key))!=ZERO:
            return False
    if _date(row.get("transaction_time") or row.get("created_at")) is None:
        try:
            datetime.fromisoformat(str(row.get("date")))
        except (TypeError,ValueError):
            return False
    return True


_ADJ_LOGGED = [0]


def _log_adjustment(kind, row):
    """Diagnostic only: which structural checks an unrecognised symbol-bearing
    activity fails. Logs field presence/shape, never amounts, ids or prices."""
    if _ADJ_LOGGED[0] >= 12:
        return
    _ADJ_LOGGED[0] += 1
    try:
        def has(k):
            return row.get(k) not in (None, "")
        info = {"kind": kind, "sub": str(row.get("activity_sub_type") or "")[:12],
                "status": str(row.get("status") or "")[:12],
                "currency": str(row.get("currency") or "")[:4],
                "price_currency": str(row.get("price_currency") or "")[:4],
                "asset_class": str(row.get("asset_class") or "")[:10],
                "has": [k for k in ("id", "qty", "price", "net_amount", "created_at",
                                    "transaction_time", "date", "order_id", "description") if has(k)],
                "qty_sign": (_number(row.get("qty")) or ZERO) < ZERO,
                "net_zero": _number(row.get("net_amount")) == ZERO,
                "symbol_shape": "slash" if "/" in str(row.get("symbol") or "") else "compact"}
        stamp, d = _date(row.get("created_at")), None
        try:
            d = datetime.fromisoformat(str(row.get("date"))).date()
        except (TypeError, ValueError):
            pass
        info["day_minus_created"] = (d - stamp.date()).days if stamp and d else None
        tt = _date(row.get("transaction_time"))
        info["tt_equals_created"] = (tt == stamp) if tt and stamp else None
        info["coin_fee_ok"] = coin_crypto_fee(row) is not None
        print("PNL_ADJ_DIAG " + json.dumps(info, sort_keys=True), flush=True)
    except Exception:
        pass


def _fee_days(stamp):
    """Accepted CFEE `date` values for a creation time. Alpaca dates the row in
    US/Eastern, so a fee created shortly after 00:00 UTC carries the previous UTC date."""
    days = set()
    for moment in (stamp, stamp.astimezone(ZoneInfo("America/New_York"))):
        days.update((moment.date(), moment.date() + timedelta(days=1)))
    return days


def _log_lot_ambiguity(symbol, fee_stamp, fee_price, order_id, candidates, buys):
    """Diagnostic only (no ids, no amounts): why a coin fee found no unique lot."""
    if _ADJ_LOGGED[0] >= 24:
        return
    _ADJ_LOGGED[0] += 1
    try:
        same_day = [k for k in buys if k[0] == fee_stamp.date()]
        info = {"symbol": symbol, "n_candidates": len(candidates), "order_id_on_fee": bool(order_id),
                "buy_buckets_same_day": len(same_day),
                "price_matches_any_buy": any(k[1] == fee_price for k in same_day),
                "price_matches_unlinked": (fee_stamp.date(), fee_price, "") in buys,
                "buy_dates": sorted({str(k[0]) for k in buys}),
                "fee_date": str(fee_stamp.date()),
                "first_candidate_after_fee": bool(candidates) and candidates[0][0] > fee_stamp,
                "secs_fee_minus_first": (round((fee_stamp - candidates[0][0]).total_seconds())
                                         if candidates else None),
                "second_candidate_not_after_fee": len(candidates) > 1 and candidates[1][0] <= fee_stamp,
                "buy_prices_same_day": sorted({str(k[1]) for k in same_day})[:6],
                "fee_price": str(fee_price)}
        print("PNL_LOT_DIAG " + json.dumps(info, sort_keys=True), flush=True)
    except Exception:
        pass


def coin_crypto_fee(row):
    """Strict observed USD-spot coin deduction; not a cash fee or fill.

    Alpaca fees are charged in the received asset. Legacy CFEE rows use a
    compact symbol, a negative quantity, a positive price, zero cash amount
    and a creation timestamp distinct from the settlement date. Matching the
    acquired lot is a separate, conservative step; no rate is estimated.
    """
    if (not isinstance(row, dict)
            or str(row.get("activity_type") or row.get("type") or "").upper() != "CFEE"
            or not row.get("id") or str(row.get("status") or "").lower() != "executed"
            or str(row.get("currency") or "").upper() != "USD"
            or str(row.get("price_currency") or "USD").upper() != "USD"
            or str(row.get("asset_class") or "").lower() not in ("", "crypto")
            or str(row.get("activity_sub_type") or "").strip().upper() in BASIS_EVENTS-{"CFEE"}):
        return None
    symbol = canonical_symbol(row.get("symbol"))
    raw = str(row.get("symbol") or "").upper()
    if (not symbol or not symbol.endswith("USD") or len(symbol) <= 3
            or ("/" in raw and raw.count("/") != 1)
            or ("/" in raw and not raw.endswith("/USD"))
            or (str(row.get("asset_class") or "").lower() != "crypto"
                and row.get("description") != "Coin Pair Transaction Fee (Non USD)")):
        return None
    qty, price, amount = (_number(row.get(key)) for key in ("qty", "price", "net_amount"))
    stamp = _date(row.get("created_at"))
    try:
        day = datetime.fromisoformat(str(row.get("date"))).date()
    except (TypeError, ValueError):
        return None
    if (qty is None or qty >= ZERO or price is None or price <= ZERO
            or amount != ZERO or stamp is None
            or day not in _fee_days(stamp)):
        return None
    if row.get("transaction_time") not in (None, ""):
        if _date(row.get("transaction_time")) != stamp:
            return None
    return symbol, -qty, price, stamp


def _confirmed_usd_crypto_fill(row, symbol, instruments):
    """A USD suffix alone is not proof of a crypto instrument."""
    raw = str(row.get("symbol") or "").strip().upper()
    kind = str(row.get("asset_class") or "").lower()
    if (_unsupported_instrument(row, symbol) or kind not in ("", "crypto")
            or any(str(row.get(field) or "USD").upper() != "USD"
                   for field in ("currency", "price_currency"))
            or not symbol.endswith("USD") or len(symbol) <= 3):
        return False
    if "/" in raw and (raw.count("/") != 1 or not raw.endswith("/USD")):
        return False
    identity = str(row.get("order_id") or "")
    if identity and identity in instruments:
        return instruments[identity] == (symbol, "crypto")
    return kind == "crypto" or raw.endswith("/USD")


def _unsupported_instrument(row, symbol):
    asset_class = str(row.get("asset_class") or "").lower()
    currency = str(row.get("currency") or row.get("price_currency") or "USD").upper()
    # Option fills require a contract multiplier and are outside this stock /
    # USD-crypto column. Never silently treat a contract as a single share.
    return (asset_class not in {"", "us_equity", "crypto"} or currency != "USD"
            or re.search(r"\d{6}[CP]\d{8}$", symbol) is not None)


def _empty(asof, history_since, reason):
    return {"state": "UNAVAILABLE", "reason": reason, "window_days": WINDOW_DAYS,
            "realized_asof": asof.isoformat() if asof else None,
            "history_since": history_since.isoformat() if history_since else None,
            "basis": "FIFO_GROSS_USD", "currency": "USD", "symbols": {}}


def position_quantities(positions):
    """Return canonical signed quantities, or None for an incomplete snapshot."""
    if not isinstance(positions, list) or len(positions) > MAX_SYMBOLS:
        return None
    result = {}
    for position in positions:
        if not isinstance(position, dict):
            return None
        symbol = canonical_symbol(position.get("symbol"))
        qty = _number(position.get("qty"))
        if not symbol or qty is None or symbol in result:
            return None
        side = str(position.get("side") or "").lower()
        if side == "short" and qty > 0:
            qty = -qty
        if side == "long" and qty < 0:
            return None
        result[symbol] = qty
    return result


def _order_instruments(orders):
    """Use already fetched broker metadata, including nested bracket legs.

    A conflicting ID is not classification evidence. Limit work even for
    malformed nested responses; an absent mapping never proves equity.
    """
    result = {}
    if not isinstance(orders, list) or len(orders) >= MAX_ACTIVITY_ROWS:
        return result
    pending = deque(orders)
    count = 0
    while pending:
        row = pending.popleft()
        count += 1
        if count >= MAX_ACTIVITY_ROWS:
            return {}
        if not isinstance(row, dict):
            continue
        identity = str(row.get("id") or "")
        if identity:
            evidence = (canonical_symbol(row.get("symbol")),
                        str(row.get("asset_class") or "").lower())
            if identity in result and result[identity] != evidence:
                result[identity] = None
            else:
                result[identity] = evidence
        legs = row.get("legs")
        if isinstance(legs, list):
            if count + len(pending) + len(legs) >= MAX_ACTIVITY_ROWS:
                return {}
            pending.extend(legs)
    return result


def _confirmed_equity_fill(row, symbol, instruments):
    """Do not infer an asset class from a ticker spelling or watchlist."""
    kind = str(row.get("asset_class") or "").lower()
    identity = str(row.get("order_id") or "")
    if "/" in str(row.get("symbol") or "") or kind not in {"", "us_equity"}:
        return False
    if identity and identity in instruments:
        return instruments[identity] == (symbol, "us_equity")
    return kind == "us_equity"


def build_realized_report(activities, positions, *, asof, history_since,
                          history_complete=True, positions_reconciled=True,
                          orders=None, include_sales=False):
    """Freeze seven-day realized gross P/L with explicit missing-basis states.

    ``positions_reconciled`` means the caller verified that quantities describe
    the same cutoff as the supplied complete activity history. A stale or racing
    snapshot must pass False. An empty, complete positions list means flat; None
    means unavailable. Fees, cash dividends and deposits are not trading gains.
    Documented, confirmed equity short lots can be matched; unknown short
    cost basis and corporate/quantity adjustments remain explicit unknowns.
    An unallocated crypto fee cannot affect verified USD equity inventory,
    but may affect any crypto or unclassified instrument. Do not infer its
    amount, currency, symbol, timing or net P/L. The report is still gross.
    """
    asof, history_since = _date(asof), _date(history_since)
    if not asof or not history_since or history_since > asof - timedelta(days=HISTORY_DAYS):
        return _empty(asof, history_since, "HISTORY_WINDOW_INCOMPLETE")
    if not history_complete:
        return _empty(asof, history_since, "HISTORY_UNAVAILABLE")
    if not positions_reconciled:
        return _empty(asof, history_since, "POSITIONS_NOT_RECONCILED")
    quantities = position_quantities(positions)
    if quantities is None:
        return _empty(asof, history_since, "POSITIONS_UNAVAILABLE")
    if not isinstance(activities, list) or len(activities) >= MAX_ACTIVITY_ROWS:
        return _empty(asof, history_since, "ACTIVITY_BUDGET_OR_SHAPE")

    window_start = asof - timedelta(days=WINDOW_DAYS)
    valid = defaultdict(list)
    reasons = defaultdict(set)
    net = defaultdict(lambda: ZERO)
    symbols = set(quantities)
    # Only needed to isolate a documented crypto-only event with no symbol.
    # Source: https://docs.alpaca.markets/us/docs/crypto-trading
    has_unscoped_crypto_fee = any(
        isinstance(row, dict)
        and str(row.get("activity_type") or row.get("type") or "").upper() == "CFEE"
        and not canonical_symbol(row.get("symbol"))
        and not cash_crypto_fee(row)
        for row in activities
    )
    short_symbols={canonical_symbol(row.get("symbol")) for row in activities
                   if isinstance(row,dict)
                   and str(row.get("activity_type") or row.get("type") or "").upper()=="FILL"
                   and str(row.get("side") or "").lower() in SHORT_SIDES
                   and canonical_symbol(row.get("symbol"))}
    fee_symbols = {fee[0] for row in activities if (fee := coin_crypto_fee(row)) is not None}
    instruments = _order_instruments(orders) if has_unscoped_crypto_fee or short_symbols or fee_symbols else {}
    confirmed_equities = set()
    uncertain_instruments = set()
    for position in positions:
        symbol = canonical_symbol(position.get("symbol"))
        if has_unscoped_crypto_fee:
            if (str(position.get("asset_class") or "").lower() == "us_equity"
                    and "/" not in str(position.get("symbol") or "")):
                confirmed_equities.add(symbol)
            else:
                uncertain_instruments.add(symbol)
        if _unsupported_instrument(position, symbol):
            reasons[symbol].add("UNSUPPORTED_INSTRUMENT_OR_CURRENCY")
    seen = {}
    duplicates = 0
    unscoped_error = False
    unscoped_counts = defaultdict(int)
    unallocated_crypto_fees = 0
    cash_crypto_fee_ids=set()
    fee_seen = {}
    coin_fees = defaultdict(list)
    crypto_fills = {}
    uncertain_crypto = set()
    for row in activities:
        if not isinstance(row, dict):
            unscoped_error = True
            unscoped_counts['malformed_row'] += 1
            continue
        symbol = canonical_symbol(row.get("symbol"))
        kind = str(row.get("activity_type") or row.get("type") or "").upper()
        stamp = _date(row.get("transaction_time") if kind == "FILL" else
                      row.get("transaction_time") or row.get("created_at") or row.get("date"))
        # Non-trade account activity dates are day-only. Preserve that date
        # without ever using it as a fill timestamp.
        if stamp is None and kind != "FILL":
            try:
                day = datetime.fromisoformat(str(row.get("date"))).date()
                if not history_since.date() <= day <= asof.date():
                    continue
            except (TypeError, ValueError):
                pass
        elif stamp is not None and not history_since <= stamp <= asof:
            continue
        if kind != "FILL":
            if kind == "CFEE" and row.get("id"):
                identity = str(row["id"])
                if identity in fee_seen:
                    original = fee_seen[identity]
                    if original != row:
                        for affected in (symbol, canonical_symbol(original.get("symbol"))):
                            if affected:
                                symbols.add(affected)
                                reasons[affected].add("CONFLICTING_CRYPTO_FEE_ID")
                        if not symbol or not canonical_symbol(original.get("symbol")):
                            unallocated_crypto_fees += 1
                            unscoped_counts["CFEE"] += 1
                    continue
                fee_seen[identity] = row
            if cash_crypto_fee(row):
                cash_crypto_fee_ids.add(str(row["id"]))
                continue
            if _cash_activity(row, kind):
                continue
            fee = coin_crypto_fee(row)
            if fee is not None:
                fee_symbol, fee_qty, fee_price, fee_stamp = fee
                symbols.add(fee_symbol)
                # A posting after the report cutoff is not evidence as of cutoff.
                if fee_stamp > asof:
                    reasons[fee_symbol].add("CRYPTO_FEE_CUTOFF_UNCERTAIN")
                else:
                    coin_fees[fee_symbol].append((fee_qty, fee_price, fee_stamp,
                                                  str(row.get("order_id") or "")))
                continue
            if symbol:
                symbols.add(symbol)
                reasons[symbol].add("QUANTITY_OR_BASIS_ADJUSTMENT")
                _log_adjustment(kind, row)
            elif (kind == "CFEE"
                  and str(row.get("asset_class") or "").lower() in {"", "crypto"}
                  and str(row.get("activity_sub_type") or "").strip().upper()
                  not in (BASIS_EVENTS - {"CFEE"})):
                # CFEE can reduce received crypto units, and is sometimes
                # posted later. Without a symbol it cannot be matched safely.
                # It is NOT a cash-only fee and must not be dropped globally.
                unallocated_crypto_fees += 1
                unscoped_counts["CFEE"] += 1
            else:
                # Unknown activity codes must not silently hide an account-wide
                # basis adjustment. New harmless cash codes can be added only
                # after their semantics have been verified.
                unscoped_error = True
                # Only documented, fixed activity codes; unknown provider
                # strings are never logged (they can contain private data).
                code = kind if kind in (CASH_EVENTS | BASIS_EVENTS | {'JNL','CIL','MEM','DTCS','DVF','ECEXP','EXTRD','FIMAT','FXCNV','FXTRD','INVPNL','OPCSH','SEG','SUB','VOF','WH'}) else 'unknown_activity_code'
                unscoped_counts[code] += 1
            continue
        identity = str(row.get("id") or "")
        side = str(row.get("side") or "").lower()
        qty, price = _number(row.get("qty")), _number(row.get("price"))
        if symbol:
            symbols.add(symbol)
            if has_unscoped_crypto_fee:
                if _confirmed_equity_fill(row, symbol, instruments):
                    confirmed_equities.add(symbol)
                else:
                    uncertain_instruments.add(symbol)
            if _unsupported_instrument(row, symbol):
                reasons[symbol].add("UNSUPPORTED_INSTRUMENT_OR_CURRENCY")
            execution_flags = {str(row.get(field) or "").strip().lower()
                               for field in ("execution_type", "type", "event")}
            if execution_flags & {"trade_bust", "trade_correct", "bust", "correction"}:
                reasons[symbol].add("EXECUTION_CORRECTION_UNRESOLVED")
        # Every leg of a short inventory must have consistent equity provenance.
        if symbol in short_symbols and not _confirmed_equity_fill(row,symbol,instruments):
            reasons[symbol].add("SHORT_BASIS_UNSUPPORTED")
            continue
        if not symbol or not identity or stamp is None or side not in ({"buy","sell"}|SHORT_SIDES) or qty is None or price is None or qty <= 0 or price <= 0:
            if symbol:
                reasons[symbol].add("INVALID_FILL")
            else:
                unscoped_error = True
                unscoped_counts['unscoped_fill'] += 1
            continue
        signature = (symbol, stamp, side, qty, price)
        confirmed_crypto = symbol in fee_symbols and _confirmed_usd_crypto_fill(row, symbol, instruments)
        if symbol in fee_symbols:
            # Identical economics do not make contradictory acquisition
            # provenance interchangeable. Keep the decision order-independent.
            signature += (str(row.get("order_id") or ""),
                          str(row.get("asset_class") or "").lower(),
                          str(row.get("currency") or "").upper(),
                          str(row.get("price_currency") or "").upper(),
                          confirmed_crypto)
        if identity in seen:
            duplicates += 1
            if seen[identity] != signature:
                reasons[symbol].add("CONFLICTING_FILL_ID")
                reasons[seen[identity][0]].add("CONFLICTING_FILL_ID")
            continue
        seen[identity] = signature
        if symbol in fee_symbols:
            if confirmed_crypto:
                crypto_fills[identity] = str(row.get("order_id") or "")
            else:
                uncertain_crypto.add(symbol)
        valid[symbol].append((stamp, identity, side, qty, price))
        net[symbol] += qty if side == "buy" else -qty
    if unscoped_error or len(symbols) > MAX_SYMBOLS:
        return {**_empty(asof, history_since, "UNSCOPED_OR_EXCESS_ACTIVITY"),
                'unscoped_activity_counts': dict(unscoped_counts),
                'excess_symbols': len(symbols) > MAX_SYMBOLS}

    result = _empty(asof, history_since, "")
    result.update(state="OK", reason=None, duplicate_fill_ids=duplicates,
                  cash_crypto_fee_count=len(cash_crypto_fee_ids))
    if include_sales:
        result["sales"] = {}
    if unallocated_crypto_fees:
        result.update(reason="CRYPTO_FEE_SCOPE_INCOMPLETE",
                      unscoped_activity_counts=dict(unscoped_counts))
    for symbol in sorted(symbols):
        if unallocated_crypto_fees and (symbol not in confirmed_equities
                                        or symbol in uncertain_instruments):
            reasons[symbol].add("UNALLOCATED_CRYPTO_FEE")
        rows = sorted(valid[symbol], key=lambda r: (r[0], r[1]))
        # One timestamp with opposite sides has no trustworthy FIFO sequence.
        # IDs provide deterministic output but are not asserted to be sequence IDs.
        directions = defaultdict(set)
        for stamp, _, side, _, _ in rows:
            directions[stamp].add(side)
        if any(len(sides) > 1 for sides in directions.values()):
            reasons[symbol].add("AMBIGUOUS_FILL_ORDER")
        # A coin fee reduces the acquired lot, not the oldest unrelated
        # inventory. Only a unique, consistent same-day earlier buy with the
        # exact documented price (and order ID if supplied) is eligible.
        # Multiple candidates, missing provenance, and impossible inventory
        # remain incomplete. Do not infer a fee rate or a missing activity.
        if coin_fees[symbol]:
            # Rows are chronologically sorted. Store only the first two
            # candidates in each bucket: a fee can have zero, one, or at least
            # two earlier acquisitions. A later candidate cannot resolve an
            # earlier ambiguity. Order-specific and unlinked lookups are O(1).
            buys = defaultdict(list)
            for stamp, identity, side, qty, price in rows:
                if side == "buy" and identity in crypto_fills:
                    candidate = (stamp, identity, qty)
                    # Alpaca quotes the fee reference price truncated to cents
                    # (4.61846 -> 4.61), so also index the truncated price. Ties
                    # still produce two candidates and stay ambiguous.
                    cents = price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
                    for key in {(stamp.date(), price, ""), (stamp.date(), cents, ""),
                                (stamp.date(), price, crypto_fills[identity]),
                                (stamp.date(), cents, crypto_fills[identity])}:
                        bucket = buys[key]
                        if len(bucket) < 2 and (not bucket or bucket[-1] != candidate):
                            bucket.append(candidate)
            deductions = defaultdict(lambda: ZERO)
            if symbol in uncertain_crypto:
                reasons[symbol].add("CRYPTO_FEE_INSTRUMENT_UNCERTAIN")
            for fee_qty, fee_price, fee_stamp, order_id in coin_fees[symbol]:
                candidates = buys.get((fee_stamp.date(), fee_price, order_id), ())
                if (not candidates or candidates[0][0] > fee_stamp
                        or (len(candidates) > 1 and candidates[1][0] <= fee_stamp)):
                    reasons[symbol].add("CRYPTO_FEE_LOT_AMBIGUOUS")
                    _log_lot_ambiguity(symbol, fee_stamp, fee_price, order_id, candidates, buys)
                    continue
                _, identity, qty = candidates[0]
                if deductions[identity] + fee_qty >= qty:
                    reasons[symbol].add("CRYPTO_FEE_QUANTITY_INVALID")
                    continue
                deductions[identity] += fee_qty
            if not reasons[symbol]:
                rows = [(stamp, identity, side, qty-deductions[identity], price)
                        for stamp, identity, side, qty, price in rows]
                net[symbol] -= sum(deductions.values(), ZERO)
        opening = quantities.get(symbol, ZERO) - net[symbol]
        if coin_fees[symbol] and opening < -EPSILON:
            reasons[symbol].add("CRYPTO_FEE_INVENTORY_MISMATCH")
        lots = deque()
        short_lots = deque()
        if opening > EPSILON:
            lots.append([opening, None])
        elif opening < -EPSILON:
            short_lots.append([-opening,None])
        gross = ZERO
        missing = ZERO
        closed_count = 0
        matched_qty = ZERO
        last_exit = None
        sales = deque(maxlen=120)
        for stamp, identity, side, qty, price in rows:
            in_window = stamp >= window_start
            if side == "buy":
                covered=ZERO
                while qty>EPSILON and short_lots:
                    lot=short_lots[0]
                    take=min(qty,lot[0])
                    covered+=take
                    qty-=take
                    lot[0]-=take
                    if in_window:
                        if lot[1] is None:
                            missing+=take
                            reasons[symbol].add("SHORT_BASIS_UNSUPPORTED")
                        else:
                            gross+=(lot[1]-price)*take
                            matched_qty+=take
                    if lot[0]<=EPSILON:
                        short_lots.popleft()
                if covered>EPSILON and in_window:
                    closed_count+=1
                    last_exit=stamp.isoformat()
                if qty > EPSILON:
                    lots.append([qty, price])
                continue
            if side in SHORT_SIDES:
                # Explicit equity short sale opens a short lot; it cannot
                # silently liquidate a long lot. Keep inconsistent inventory
                # unknown, and never insert covers into the long exit audit.
                if lots:
                    reasons[symbol].add("SHORT_BASIS_UNSUPPORTED")
                    continue
                short_lots.append([qty,price])
                continue
            remain = qty
            closed = ZERO
            gross_before, missing_before = gross, missing
            while remain > EPSILON and lots:
                lot = lots[0]
                take = min(remain, lot[0])
                closed += take
                if in_window:
                    if lot[1] is None:
                        missing += take
                    else:
                        gross += (price - lot[1]) * take
                        matched_qty += take
                lot[0] -= take
                remain -= take
                if lot[0] <= EPSILON:
                    lots.popleft()
            if in_window and closed > EPSILON:
                closed_count += 1
                last_exit = stamp.isoformat()
            if remain > EPSILON:
                short_lots.append([remain,None])
                if coin_fees[symbol]:
                    reasons[symbol].add("CRYPTO_FEE_INVENTORY_MISMATCH")
                if in_window:
                    reasons[symbol].add("SHORT_BASIS_UNSUPPORTED")
            if (include_sales and in_window and closed == qty and remain <= EPSILON
                    and missing == missing_before):
                sales.append((identity, {"symbol":symbol, "qty":float(qty),
                    "price":float(price), "fill_time":stamp.isoformat(),
                    "gross_usd":_output(gross-gross_before)}))
        if missing > EPSILON:
            reasons[symbol].add("MISSING_OPENING_COST_BASIS")
        row = {"realized_state": "INCOMPLETE" if reasons[symbol] else "OK" if closed_count else "NO_CLOSED_TRADES",
               "realized_gross_usd": None if reasons[symbol] or not closed_count else _output(gross),
               "realized_reason": ",".join(sorted(reasons[symbol])) or None,
               "closed_count": closed_count, "matched_qty": _output(matched_qty),
               "missing_basis_qty": _output(missing), "window_days": WINDOW_DAYS,
               "realized_asof": asof.isoformat(), "last_exit_at": last_exit,
               "currency": "USD", "basis": "FIFO_GROSS_USD"}
        result["symbols"][symbol] = row
        # Never present a precise partial result for an uncertain symbol.
        if include_sales and row["realized_state"]=="OK":
            for identity, sale in sales:
                if len(result["sales"])>=5000:
                    break
                result["sales"][identity]=sale
    return result
