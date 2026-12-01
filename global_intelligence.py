"""Bounded V5 world-event hypotheses. No broker access, paid feeds or order calls.

Only publisher-provided government feeds are enabled by default. Commercial
publishers require an existing licensed feed; GDELT supplies metadata, not text.
Corroboration counts independent origins, never repeated headlines or URLs.
"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

UTC = timezone.utc
HORIZONS = (5, 15, 60, 240, 1440)
WORLD_INTERVAL = 600
# Public publisher RSS endpoints; retain headlines/links, never scrape articles.
PUBLIC_FEEDS = {
    "fed_speeches": "https://www.federalreserve.gov/feeds/speeches.xml",
    "fed_all": "https://www.federalreserve.gov/feeds/press_all.xml",
    "ecb_world": "https://www.ecb.europa.eu/rss/press.html",
    "treasury": "https://home.treasury.gov/news/press-releases/rss",
    "noaa": "https://www.noaa.gov/rss.xml",
    "usgs": "https://www.usgs.gov/news/national-news-release/feed",
    "boe": "https://www.bankofengland.co.uk/rss/news",
    "rba": "https://www.rba.gov.au/rss/rss-cb-media-releases.xml",
    "statcan": "https://www150.statcan.gc.ca/n1/rss/dai-quo/0-eng.atom",
}
SOURCE_REGISTER = {
    "Reuters": "LICENSE_REQUIRED: existing Alpaca/GDELT metadata only",
    "Bloomberg": "LICENSE_REQUIRED: metadata only",
    "AP": "LICENSE_REQUIRED: metadata only",
    "FT": "LICENSE_REQUIRED: metadata only",
    "WSJ": "LICENSE_REQUIRED: metadata only",
    "BBC": "RIGHTS_UNVERIFIED: metadata only",
    "CNBC": "RIGHTS_UNVERIFIED: metadata only",
    "Al Jazeera": "RIGHTS_UNVERIFIED: metadata only",
    "Nikkei": "RIGHTS_UNVERIFIED: metadata only",
    "SCMP": "RIGHTS_UNVERIFIED: metadata only",
    "Guardian": "RIGHTS_UNVERIFIED: metadata only",
    "MarketWatch": "RIGHTS_UNVERIFIED: metadata only",
    "CoinDesk": "RIGHTS_UNVERIFIED: existing Alpaca/GDELT metadata only",
    "Cointelegraph": "RIGHTS_UNVERIFIED: metadata only",
    "DN": "RIGHTS_UNVERIFIED: metadata only",
    "E24": "RIGHTS_UNVERIFIED: metadata only",
    "OPEC": "NO_VERIFIED_FEED: metadata only",
    "IEA": "NO_VERIFIED_FEED: metadata only",
    "UKMTO": "NO_VERIFIED_FEED: metadata only",
    "IMF": "NO_VERIFIED_FEED: metadata only",
    "Euronext": "LICENSE_UNVERIFIED: metadata only",
    "OFAC": "NO_VERIFIED_FEED: Treasury context only",
}
# A fund return is not a spot/futures quote, yield, VIX level or crack spread.
PROXIES = {
    "USO": ("WTI", "oil futures fund; roll/tracking risk"),
    "BNO": ("Brent", "oil futures fund; roll/tracking risk"),
    "UNG": ("Natural gas", "gas futures fund; roll/tracking risk"),
    "GLD": ("Gold", "gold fund"), "SLV": ("Silver", "silver fund"),
    "CPER": ("Copper", "copper futures fund"),
    "UUP": ("USD", "currency fund, not DXY index"),
    "VIXY": ("Volatility", "volatility futures fund, not spot VIX"),
    "TLT": ("Rates", "long duration bond fund, not 10Y yield"),
    "XLE": ("Energy", "equity sector, not crude"),
    "SPY": ("Market", "equity fund"), "QQQ": ("Technology", "equity fund"),
    "SMH": ("Semiconductors", "equity fund, not SOXX"),
}


def dt(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def terms(text, words):
    return any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in words)


def classify(text):
    """Conservative title-level hypothesis; negation scoped to a clause.

    Unsupported languages/ambiguous geopolitical mentions stay unconfirmed.
    Peace and resumed supply supersede war keywords in the same story.
    """
    text = text.lower()
    clauses = re.split(r"[.;!?]|\bbut\b|\bhowever\b", text)
    def affirmed(words):
        return any(terms(c, words) and not terms(c, (
            "no", "not", "denies", "denied", "false", "unconfirmed", "rumor", "rumour",
            "unlikely", "failed", "fails", "without", "ingen", "ikke")) for c in clauses)
    kind, confidence, impacts = "context", 0.25, {}
    if affirmed(("ceasefire", "truce", "peace deal", "våpenhvile")):
        kind, confidence = "deescalation", 0.7
        impacts = {"ENERGY": -8, "AIRLINES": 8, "DEFENSE": -4}
    elif affirmed(("output increase", "production increase", "supply restored", "pipeline reopened")):
        kind, confidence = "supply_increase", 0.7
        impacts = {"ENERGY": -8, "AIRLINES": 6}
    elif affirmed(("production cut", "output cut", "supply disruption", "pipeline shutdown", "tanker attack", "oil shortage", "supply cut")):
        kind, confidence = "supply_decrease", 0.7
        impacts = {"ENERGY": 10, "AIRLINES": -8}
    elif affirmed(("diesel shortage", "refinery outage", "refinery shutdown")):
        kind, confidence = "refining_disruption", 0.6
        # Refinery owners may be the affected party. Never infer positive margins.
        impacts = {"AIRLINES": -6}
    elif affirmed(("oil demand falls", "weak oil demand", "demand slowdown", "recession")):
        kind, confidence = "demand_decrease", 0.65
        impacts = {"ENERGY": -10, "MATERIALS": -6}
    elif affirmed(("oil demand rises", "oil demand growth", "strong oil demand")):
        kind, confidence = "demand_increase", 0.65
        impacts = {"ENERGY": 8}
    elif affirmed(("rate cut", "cuts rates")):
        kind, confidence = "easing", 0.65
        impacts = {"TECH": 6, "RATES": 5, "BANKS": -2, "CRYPTO": 3}
    elif affirmed(("rate hike", "raises rates", "inflation higher than expected")):
        kind, confidence = "tightening", 0.65
        impacts = {"TECH": -6, "RATES": -5, "CRYPTO": -5}
    elif affirmed(("chip export ban", "export controls", "tariff increase")):
        kind, confidence = "trade_restriction", 0.6
        impacts = {"TECH": -8, "CONSUMER_DISCRETIONARY": -5}
    elif affirmed(("defense spending increase", "defence budget increase")):
        kind, confidence = "defense_spending", 0.65
        impacts = {"DEFENSE": 8}
    elif affirmed(("bank failure", "bank run", "bank crisis")):
        kind, confidence = "bank_stress", 0.7
        impacts = {"BANKS": -10, "GOLD": 5, "CRYPTO": -3}
    elif affirmed(("crypto hack", "exchange hacked", "stablecoin depeg", "crypto ban")):
        kind, confidence = "crypto_risk", 0.75
        impacts = {"CRYPTO": -12}
    elif affirmed(("bitcoin etf approved", "ethereum etf approved", "crypto etf approval")):
        kind, confidence = "crypto_adoption", 0.65
        impacts = {"CRYPTO": 8}
    elif affirmed(("missile strike", "invasion", "airstrike", "military attack")):
        kind, confidence = "escalation", 0.6
        impacts = {"AIRLINES": -5, "DEFENSE": 5, "CRYPTO": -3}
    return {"kind": kind, "confidence": confidence, "impacts": impacts,
            "risk": 65 if kind in {"supply_decrease", "bank_stress", "escalation", "crypto_risk"} else 15 if kind == "deescalation" else 25 if impacts else 0}


def origin(source, url):
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    aliases = {"fed_all": "federalreserve.gov", "fed_speeches": "federalreserve.gov", "fed": "federalreserve.gov"}
    return aliases.get(source, host or source.lower())


def cluster_events(items, now=None):
    """Bounded similarity clusters; same-kind stories need entity/token overlap.

    Corroboration is a heuristic, not a claim that news has been verified true.
    Syndicated attribution (Reuters/AP) is counted as its original publisher.
    """
    now = now or datetime.now(UTC)
    clusters = []
    for item in items[:600]:
        published = dt(item.get("ts"))
        if published is None or not 0 <= (now-published).total_seconds() <= 86400:
            continue
        event = classify(item.get("headline", ""))
        tokens = set(re.findall(r"\b[a-z]{3,}\b", item.get("headline", "").lower())) - {"the", "and", "for", "says", "after", "with", "from", "news", "amid"}
        target = None
        for c in clusters:
            union = tokens | c["tokens"]
            if c["kind"] == event["kind"] and union and len(tokens & c["tokens"])/len(union) >= 0.45 and abs((published-dt(c["published_at"])).total_seconds()) < 21600:
                target = c
                break
        publisher = origin(item.get("source", ""), item.get("url", ""))
        attribution = (item.get("headline", "") + " " + item.get("summary", "")).lower()
        for agency in ("reuters", "associated press"):
            if agency in attribution:
                publisher = agency
        if target:
            target["origins"].add(publisher)
            target["copies"] += 1
            continue
        clusters.append({**event, "tokens": tokens, "origins": {publisher}, "copies": 1,
                         "published_at": published.isoformat(), "received_at": item.get("received_at"),
                         "first_market_observation": item.get("market_observation") or {},
                         "headline": item.get("headline", "")[:300], "url": item.get("url", ""),
                         "id": hashlib.sha256((event["kind"]+" ".join(sorted(tokens))).encode()).hexdigest()[:20]})
    output = []
    for c in clusters:
        age = (now-dt(c["published_at"])).total_seconds()
        c["freshness"] = round(math.exp(-math.log(2)*age/10800), 4)
        c["independent_sources"] = len(c["origins"])
        c["corroborated"] = len(c["origins"]) >= 2
        c["origins"] = sorted(c["origins"])
        c.pop("tokens")
        output.append(c)
    return output[:80]


def world_snapshot(items, returns, market_asof, source_health, now=None, market_times=None):
    now = now or datetime.now(UTC)
    events = cluster_events(items, now)
    stamp = dt(market_asof)
    market_fresh = stamp is not None and 0 <= (now-stamp).total_seconds() <= 900
    def data_fresh(symbol):
        at = dt(market_times.get(symbol)) if market_times is not None else stamp
        return bool(at and 0 <= (now-at).total_seconds() <= 900)
    def asof(symbol):
        return market_times.get(symbol) if market_times is not None else market_asof
    sectors = {g: {"hypothesis": 0.0, "reaction": returns.get(etf) if data_fresh(etf) else None,
                   "benchmark": etf, "market_asof": asof(etf)}
               for g, etf in {"ENERGY":"XLE", "TECH":"XLK", "BANKS":"XLF", "AIRLINES":"XLI", "DEFENSE":"XLI", "MATERIALS":"XLB", "CONSUMER_DISCRETIONARY":"XLY", "RATES":"TLT", "GOLD":"GLD"}.items()}
    for e in events:
        for g, impact in e["impacts"].items():
            if g in sectors:
                sectors[g]["hypothesis"] += impact * e["freshness"] * e["confidence"] * (1 if e["corroborated"] else 0.25)
    for row in sectors.values():
        row["hypothesis"] = round(max(-20, min(20, row["hypothesis"])), 3)
        row["reaction_confirmed"] = row["reaction"] is not None and row["hypothesis"]*row["reaction"] > 0 and abs(row["reaction"]) >= 0.001
    return {"version": "5.0", "mode": "PAPER/SIM", "asof": now.isoformat(), "interval_sec": WORLD_INTERVAL,
            "market_asof": market_asof, "market_fresh": market_fresh,
            "events": events[:30], "sectors": sectors,
            "proxies": {s: {"underlying": label, "data_label": note, "kind": "ETF_PROXY", "return": returns.get(s) if data_fresh(s) else None, "asof": asof(s)}
                        for s, (label, note) in PROXIES.items()},
            "unavailable": {"ULSD": "NO_LICENSED_QUOTE", "10Y_YIELD": "NO_DIRECT_QUOTE", "DXY": "PROXY_ONLY", "VIX": "PROXY_ONLY", "crack_spread": "NOT_INFERRED"},
            "crypto": {"events": [e for e in events if "CRYPTO" in e["impacts"]][:10], "note": "Independent crypto quotes/spread/cost/risk gates required"},
            "source_health": dict(source_health), "source_register": SOURCE_REGISTER,
            "note": "Hypotheses; reaction is contemporaneous association, not proof of causation or profit."}


def event_route(world, group, now=None):
    now = now or datetime.now(UTC)
    at = dt(world.get("asof"))
    sector = world.get("sectors", {}).get(group, {})
    reaction_at = dt(sector.get("market_asof"))
    reaction_fresh = reaction_at and 0 <= (now-reaction_at).total_seconds() <= 900
    confirmed = any(e.get("corroborated") and e.get("confidence", 0) >= 0.6 and e.get("freshness", 0) >= 0.5 and e.get("impacts", {}).get(group, 0) > 0 for e in world.get("events", []))
    allowed = bool(at and 0 <= (now-at).total_seconds() <= 1200 and reaction_fresh and sector.get("reaction_confirmed") and sector.get("hypothesis", 0) > 0 and confirmed)
    return {"eligible": allowed, "reason": "CORROBORATED_REACTION" if allowed else "WAIT_EVIDENCE", "group": group, "asof": world.get("asof")}
