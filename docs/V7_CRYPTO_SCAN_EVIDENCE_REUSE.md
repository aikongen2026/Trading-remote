# Reusing existing crypto REST scanner evidence

The existing half-hour USD scanner retrieves historical one-minute bars for
the scanned catalog and previously retained only its frozen summaries.
Preserve already-fetched completed observations for the seven existing core
pairs in the existing research archive's crypto_rest_backfill source,
which represents the same Alpaca US historical REST endpoint.

The reuse runs after the prospective window is frozen, published and its
optional catalog context has been handled. Recheck the existing shared
heavy-work admission. Each symbol is bounded to 122 raw rows inside the
61-minute scan window; normalized OHLCV observations are validated individually,
and distinct revisions are inserted without overwriting earlier observations.
Zero-volume observations remain evidence, not proof of executable liquidity.
No missing candle is synthesized; malformed selected input is not silently
repaired. Archive failures cannot invalidate the existing frozen window.
No additional provider requests, worker, trading symbols or authority.

The existing recorded-plan reader already uses this explicitly sourced
archive, requiring a complete corroborated positive-volume minute path.
The change therefore enables reuse of future scans at the next normal
guarded model refresh, without changing the locked evaluation schedule or
requiring a forced training round. It does not establish any particular
production recovery count, profitability or new crypto trade eligibility.
