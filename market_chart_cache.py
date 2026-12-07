"""Read-only, bounded reuse of the engine's already collected minute bars."""
from trade_health import canonical_bars
from resource_policy import stream_origin_matches


def engine_chart_bars(intelligence, symbol):
    if intelligence is None:
        return {}
    crypto = '/' in str(symbol)
    feed = 'crypto' if crypto else str(getattr(intelligence.cfg, 'stock_feed', '')).lower()
    if feed not in {'iex', 'sip', 'crypto'}:
        return {}
    reader = getattr(intelligence, 'chart_crypto_bars' if crypto else 'chart_stock_bars', None)
    cached = reader(symbol) if callable(reader) else {}
    # Only the explicit minute/feed snapshot may be shared with a chart.
    known = (isinstance(cached, dict) and cached.get('interval') == '1m'
             and cached.get('feed') == feed and isinstance(cached.get('bars'), list))
    rows = cached['bars'][-600:] if known else []
    key = str(symbol).upper().replace('/', '').replace('-', '')
    with intelligence.lock:
        stream = [dict(row) for row in intelligence.stream_bar_history.get(key, ())
                  if stream_origin_matches(row, feed=feed, market='CRYPTO' if crypto else 'STOCK')][-600:]
    rows = canonical_bars(rows + stream, 600)
    return {'source': 'alpaca_' + feed + ('_bot_cache' if known else '_stream'),
            'feed': feed, 'interval': '1m', 'complete_history': False, 'bars': rows}
