"""Bounded V5 world-event hypotheses. No broker access, paid feeds or order calls.

Official feeds and verified public publisher RSS supply bounded metadata.
Commercial full-text feeds require an existing license; no article scraping.
Corroboration counts independent origins, never repeated headlines or URLs.
"""
from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

HORIZONS = (5, 15, 60, 240, 1440)
WORLD_INTERVAL = 600
# Public publisher RSS endpoints; retain headlines/links, never scrape articles.
PUBLIC_FEEDS = {
    "guardian_world": "https://www.theguardian.com/world/rss",
    "guardian_business": "https://www.theguardian.com/business/rss",
    "dw_world": "https://rss.dw.com/rdf/rss-en-all",
    "fed_speeches": "https://www.federalreserve.gov/feeds/speeches.xml",
    "fed_all": "https://www.federalreserve.gov/feeds/press_all.xml",
    "ecb_world": "https://www.ecb.europa.eu/rss/press.html",
    "treasury": "https://home.treasury.gov/news/press-releases",
    "noaa": "https://www.noaa.gov/rss.xml",
    # The RSS endpoint returned non-XML in production. Use the official
    # dated listing as context only until exact-time RSS is available.
    "usgs": "https://www.usgs.gov/news/news-releases/national-news-releases",
    "boe": "https://www.bankofengland.co.uk/rss/news",
    "rba": "https://www.rba.gov.au/rss/rss-cb-media-releases.xml",
    "statcan": "https://www150.statcan.gc.ca/n1/rss/dai-quo/0-eng.atom",
}
PUBLIC_METADATA_SOURCES = frozenset({"guardian_world", "guardian_business", "dw_world"})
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
    "Guardian": "PUBLIC_RSS_METADATA: personal PAPER/SIM; headlines and links only",
    "DW": "PUBLIC_RSS_METADATA: headlines and links only",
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
        result = datetime.fromisoformat(str(value))
        return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)
    except (ValueError, TypeError):
        return None


def terms(text, words):
    return any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in words)


def classify(text):
    """Title-level hypotheses only; forecasts and uncertain claims have no direction.

    Lexical matching cannot establish truth, causation, or tradable profits. Scope
    uncertainty to clauses and fail closed on conflicting directional narratives.
    """
    text = str(text or "").casefold()
    clauses = re.split(r"[.;!?]|\bbut\b|\bhowever\b", text)
    uncertain = (
        "no", "not", "never", "denies", "denied", "false", "unconfirmed",
        "rumor", "rumour", "unlikely", "failed", "fails", "without", "ingen", "ikke",
        "may", "might", "could", "would", "will", "expected", "expectations",
        "forecast", "forecasts", "forecasting", "predicts", "prediction", "potential",
        "possible", "possibility", "risk", "risks", "fears", "fear", "worries",
        "concerns", "threat", "threatens", "threatened", "warns", "warning",
        "talks", "negotiations", "hopes", "hope", "seeks", "proposal", "proposed",
        "proposes", "considers", "considering", "discusses", "plans", "planning",
        "bets", "priced in", "prices in", "price in", "rules out", "ruled out", "avoids",
        "averted", "averts", "ends", "ended", "collapses", "collapsed", "violated",
        "violates", "breaks down", "at risk", "rejects", "rejected", "cancels",
        "cancelled", "delayed", "resolved", "prevented", "avoided", "scenario",
        "breached", "breaches", "crumbles", "crumbling", "falters", "expires", "expiry", "breaks",
        "next month", "next year", "set to", "poised to", "last year", "retrospective",
    )

    def affirmed(words):
        if "?" in text:
            return False
        for clause in clauses:
            for word in words:
                pattern = r"\b" + re.escape(word) + r"\b"
                if re.search(pattern, clause) and not terms(re.sub(pattern, "", clause), uncertain):
                    return True
        return False

    rules = (
        ("deescalation", .7, {"ENERGY": -8, "AIRLINES": 8, "DEFENSE": -4},
         ("ceasefire", "truce", "peace deal", "våpenhvile")),
        ("supply_increase", .7, {"ENERGY": -8, "AIRLINES": 6},
         ("output increase", "production increase", "supply restored", "pipeline reopened")),
        ("supply_decrease", .7, {"ENERGY": 10, "AIRLINES": -8},
         ("production cut", "output cut", "supply disruption", "pipeline shutdown", "tanker attack", "oil shortage", "supply cut")),
        ("refining_disruption", .6, {"AIRLINES": -6},
         ("diesel shortage", "refinery outage", "refinery shutdown")),
        ("demand_decrease", .65, {"ENERGY": -10, "MATERIALS": -6},
         ("oil demand falls", "weak oil demand", "demand slowdown", "recession")),
        ("demand_increase", .65, {"ENERGY": 8},
         ("oil demand rises", "oil demand growth", "strong oil demand")),
        ("easing", .65, {"TECH": 6, "RATES": 5, "BANKS": -2, "CRYPTO": 3},
         ("rate cut", "cuts rates")),
        ("tightening", .65, {"TECH": -6, "RATES": -5, "CRYPTO": -5},
         ("rate hike", "raises rates", "inflation higher than expected")),
        ("trade_restriction", .6, {"TECH": -8, "CONSUMER_DISCRETIONARY": -5},
         ("chip export ban", "export controls", "tariff increase")),
        ("defense_spending", .65, {"DEFENSE": 8},
         ("defense spending increase", "defence budget increase")),
        ("bank_stress", .7, {"BANKS": -10, "GOLD": 5, "CRYPTO": -3},
         ("bank failure", "bank run", "bank crisis")),
        ("crypto_risk", .75, {"CRYPTO": -12},
         ("crypto hack", "exchange hacked", "stablecoin depeg", "crypto ban")),
        ("crypto_adoption", .65, {"CRYPTO": 8},
         ("bitcoin etf approved", "ethereum etf approved", "crypto etf approval")),
        ("escalation", .6, {"AIRLINES": -5, "DEFENSE": 5, "CRYPTO": -3},
         ("missile strike", "invasion", "airstrike", "military attack")),
    )
    matches = [r for r in rules if affirmed(r[3])]
    # A factory's output cut is not evidence about oil supply; a lender's loan
    # rate is not a monetary-policy decision for every market sector.
    energy_context = terms(text, ("oil", "crude", "opec", "gas", "petroleum", "pipeline", "lng", "tanker", "refinery"))
    policy_context = terms(text, ("federal reserve", "fed", "fomc", "ecb", "central bank", "bank of england", "bank of japan", "rba", "boe", "inflation higher than expected"))
    matches = [r for r in matches if not (
        r[0] in {"supply_increase", "supply_decrease"} and not energy_context
        or r[0] in {"easing", "tightening"} and not policy_context
    )]
    directions = defaultdict(set)
    for _, _, impacts, _ in matches:
        for sector, impact in impacts.items():
            directions[sector].add(1 if impact > 0 else -1)
    conflicting = any(len(signs) > 1 for signs in directions.values())
    if matches and not conflicting:
        kind, confidence, impacts, _ = matches[0]
    else:
        kind, confidence, impacts = "context", .25, {}
    return {
        "kind": kind, "confidence": confidence, "impacts": impacts,
        "claim_status": "CONFLICTING_CLAIMS" if conflicting else "TITLE_HYPOTHESIS" if impacts else "NO_DIRECTIONAL_CLAIM",
        "risk": 65 if kind in {"supply_decrease", "bank_stress", "escalation", "crypto_risk"} else 15 if kind == "deescalation" else 25 if impacts else 0,
    }


def canonical_url(url):
    """Article identity, retaining semantic query parameters such as article IDs."""
    try:
        part = urlsplit(str(url or "").strip())
        if part.scheme.lower() not in {"http", "https"} or not part.hostname:
            return ""
        host = part.hostname.lower().removeprefix("www.")
        port = part.port
        if port and port not in {80, 443}:
            host += ":" + str(port)
        query = [(k, v) for k, v in parse_qsl(part.query, keep_blank_values=True)
                 if not k.casefold().startswith("utm_") and k.casefold() not in {
                     "fbclid", "gclid", "dclid", "mc_cid", "mc_eid", "igshid"}]
        return urlunsplit(("https", host, part.path.rstrip("/") or "/", urlencode(sorted(query)), ""))
    except (ValueError, TypeError):
        return ""


def origin(source, url):
    """Publisher family, not transport (RSS/GDELT/Alpaca) or subdomain."""
    host = urlsplit(canonical_url(url)).hostname or ""
    fallback = str(source or "").casefold().removeprefix("gdelt:")
    aliases = {"fed_all": "federalreserve.gov", "fed_speeches": "federalreserve.gov", "fed": "federalreserve.gov"}
    if not host:
        host = aliases.get(fallback, fallback)
    families = {
        "reuters.com": "reuters", "apnews.com": "associated press", "ap.org": "associated press",
        "bbc.com": "bbc", "bbc.co.uk": "bbc", "theguardian.com": "theguardian.com",
    }
    for domain, family in families.items():
        if host == domain or host.endswith("." + domain):
            return family
    pieces = host.split(".")
    public_suffixes = {"co.uk", "gov.uk", "com.au", "gov.au", "gc.ca", "gov.cn"}
    keep = 3 if ".".join(pieces[-2:]) in public_suffixes else 2
    return ".".join(pieces[-keep:]) if len(pieces) > keep else host


OFFICIAL_DOMAINS = {
    "federalreserve.gov", "ecb.europa.eu", "treasury.gov", "noaa.gov", "usgs.gov",
    "bankofengland.co.uk", "rba.gov.au", "statcan.gc.ca", "bls.gov", "sec.gov",
    "eia.gov", "imf.org", "oecd.org", "opec.org", "iea.org", "bea.gov",
}
ESTABLISHED_DOMAINS = {
    "reuters.com", "apnews.com", "ap.org", "bbc.com", "bbc.co.uk", "theguardian.com",
    "ft.com", "wsj.com", "bloomberg.com", "cnbc.com", "marketwatch.com", "dw.com",
    "france24.com", "aljazeera.com", "coindesk.com", "nikkei.com", "scmp.com",
}
STOPWORDS = {"the", "and", "for", "says", "after", "with", "from", "news", "amid", "that", "this", "into", "over", "its", "are", "has", "have"}


def _tokens(headline):
    return set(re.findall(r"\b[^\W\d_]{3,}\b", str(headline).casefold())) - STOPWORDS


def _similar(left, right):
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _title_key(headline):
    return re.sub(r"[^\w]+", " ", str(headline).casefold()).strip()


def _entities(headline):
    """Return a single explicit supported subject, never an inferred actor.

    This is an allowlist, not general named-entity recognition. An unsupported
    subject, a background mention, or multiple actors leaves identity unknown;
    unknown identity must not corroborate a similar-looking different story.
    """
    text = headline.casefold()
    text = re.sub(r"^(?:reuters|associated press|ap)\b\s*[:|\-–—]?\s*", "", text).strip()
    actors = {"opec": ("opec",), "fed": ("fed", "federal reserve", "fomc"),
              "ecb": ("ecb", "european central bank"), "boe": ("boe", "bank of england"),
              "iran": ("iran",), "russia": ("russia",), "ukraine": ("ukraine",),
              "china": ("china",), "israel": ("israel",), "taiwan": ("taiwan",)}
    mentions = {actor for actor, words in actors.items() if terms(text, words)}
    if len(mentions) != 1:
        return set()
    subject = next(iter(mentions))
    for alias in actors[subject]:
        match = re.match(r"^(?:the\s+)?" + re.escape(alias) + r"\b", text)
        if match:
            # The second actor may be outside the allowlist. Explicit subject
            # coordination therefore remains ambiguous even with one known name.
            remainder = text[match.end():].lstrip()
            if re.match(r"^(?:[,&+/]|(?:and|or|with|plus|alongside|together\s+with|as\s+well\s+as)\b)", remainder):
                return set()
            return {subject}
    return set()


def _source_type(url):
    host = urlsplit(canonical_url(url)).hostname or ""
    if any(host == d or host.endswith("." + d) for d in OFFICIAL_DOMAINS):
        return "OFFICIAL_PRIMARY"
    if any(host == d or host.endswith("." + d) for d in ESTABLISHED_DOMAINS):
        return "ESTABLISHED_PUBLISHER"
    return "OTHER_PUBLISHER" if host else "UNKNOWN"


def _topic(headline, event):
    text = headline.casefold()
    if event["kind"] != "context":
        return "world_event", 1.0
    themes = (
        ("geopolitics", ("ukraine", "iran", "gaza", "israel", "hormuz", "red sea", "missile", "airstrike", "ceasefire", "military", "sanctions", "våpenhvile", "krig")),
        ("macro", ("federal reserve", "fomc", "central bank", "interest rate", "inflation", "recession", "payrolls", "unemployment", "gdp", "ecb", "bank of england", "monetary policy", "economic outlook", "rente", "inflasjon")),
        ("energy_supply", ("opec", "crude oil", "oil supply", "oil demand", "oil prices", "refinery", "pipeline", "lng", "brent", "wti", "natural gas", "oljepris")),
        ("trade", ("tariffs", "trade war", "export ban", "export controls", "shipping disruption", "supply chain")),
        ("financial_stability", ("bank run", "bank failure", "financial crisis", "financial stability", "liquidity crisis", "stablecoin", "crypto hack")),
        ("major_disruption", ("hurricane", "earthquake", "port closure", "shipping lane", "pandemic")),
    )
    for topic, keywords in themes:
        if terms(text, keywords):
            return topic, .8
    return "company_or_other_context", .1


def _cluster(items, now):
    prepared = []
    input_count = len(items)
    for item in items[:600]:
        published = dt(item.get("ts"))
        headline = str(item.get("headline") or "").strip()
        if published is None or not headline or not 0 <= (now - published).total_seconds() <= 86400:
            continue
        prepared.append({"item": item, "published": published, "headline": headline,
                         "tokens": _tokens(headline), "title_key": _title_key(headline),
                         "url_key": canonical_url(item.get("url")), "entities": _entities(headline)})
    by_url = defaultdict(list)
    for row in prepared:
        if row["url_key"]:
            by_url[row["url_key"]].append(row)
    conflicts = {url for url, rows in by_url.items() if any(
        _similar(rows[0]["tokens"], row["tokens"]) < .2
        and row["title_key"] != rows[0]["title_key"] for row in rows[1:]
    )}
    clusters = []
    # Deterministic ordering; feed arrival order cannot decide headline prominence.
    for row in sorted(prepared, key=lambda r: (r["published"], r["title_key"], r["url_key"])):
        item, published, headline = row["item"], row["published"], row["headline"]
        event = classify(headline)
        conflict = row["url_key"] in conflicts
        usable = bool(row["url_key"]) and not conflict
        if not usable:
            event = {**event, "impacts": {}, "confidence": 0.0, "risk": 0}
        publisher = origin(item.get("source", ""), item.get("url", ""))
        attribution = (str(item.get("source") or "") + " " + headline + " " + str(item.get("summary") or "")).casefold()
        if re.search(r"\breuters\b", attribution):
            publisher = "reuters"
        elif re.search(r"\bassociated press\b|\(ap\)", attribution) or str(item.get("source") or "").casefold() in {"ap", "ap news"}:
            publisher = "associated press"
        source_type = _source_type(item.get("url"))
        target = next((c for c in clusters if c["kind"] == event["kind"] and c["usable_evidence"] == usable
                       and (row["title_key"] in c["title_keys"] or (
                           c["kind"] != "context"
                           # Missing/ambiguous actor identity is never a wildcard.
                           # Similar vocabulary alone cannot establish one event.
                           and bool(row["entities"])
                           and row["entities"] == c["entities"]
                           and
                           _similar(row["tokens"], c["tokens"]) >= .45
                           and (published - dt(c["published_at"])).total_seconds() < 21600))), None)
        article = {"headline": headline[:300], "url": "" if conflict else row["url_key"],
                   "publisher": publisher, "source_type": source_type,
                   "published_at": published.isoformat()}
        if target is None:
            topic, relevance = _topic(headline, event)
            target = {**event, "tokens": row["tokens"], "entities": row["entities"], "title_keys": set(),
                      "title_origins": defaultdict(set), "publisher_types": {}, "article_keys": set(),
                      "copies": 0, "published_at": published.isoformat(), "last_reported_at": published.isoformat(),
                      "received_at": item.get("received_at"),
                      "first_market_observation": item.get("market_observation") or {},
                      "headline": headline[:300], "url": article["url"], "source_articles": [],
                      "usable_evidence": usable, "url_conflict": conflict, "topic": topic,
                      "world_relevance": relevance if usable else 0.0,
                      "id": hashlib.sha256((event["kind"] + " ".join(sorted(row["tokens"]))).encode()).hexdigest()[:20]}
            clusters.append(target)
        target["copies"] += 1
        target["last_reported_at"] = published.isoformat()
        target["title_keys"].add(row["title_key"])
        target["title_origins"][row["title_key"]].add(publisher)
        target["publisher_types"][publisher] = source_type
        article_key = (row["url_key"], row["title_key"])
        if article_key not in target["article_keys"]:
            target["article_keys"].add(article_key)
            if len(target["source_articles"]) < 6 and not any(a["publisher"] == publisher for a in target["source_articles"]):
                target["source_articles"].append(article)
    for c in clusters:
        parents = {p: p for p in c["publisher_types"]}

        def root(p, parents=parents):
            while parents[p] != p:
                p = parents[p]
            return p

        # Same text on multiple domains is one evidence family. This also keeps
        # an original agency and its syndicated copies from manufacturing support.
        for publishers in c["title_origins"].values():
            ordered = sorted(publishers)
            for publisher in ordered[1:]:
                parents[root(publisher)] = root(ordered[0])
        c["publisher_origins"] = sorted(parents)
        c["origins"] = sorted({root(p) for p in parents})
        c["independent_sources"] = len(c["origins"]) if c["usable_evidence"] else 0
        c["primary_sources"] = sum(t == "OFFICIAL_PRIMARY" for t in c["publisher_types"].values())
        c["source_types"] = {t: sum(v == t for v in c["publisher_types"].values()) for t in sorted(set(c["publisher_types"].values()))}
        c["corroborated"] = c["independent_sources"] >= 2
        c["freshness"] = round(math.exp(-math.log(2) * (now - dt(c["published_at"])).total_seconds() / 10800), 4)
        c["evidence_status"] = ("URL_CONFLICT" if c["url_conflict"] else "MISSING_PROVENANCE" if not c["usable_evidence"]
                                else "CONTEXT_ONLY" if not c["impacts"] else "CORROBORATED_HYPOTHESIS" if c["corroborated"]
                                else "SINGLE_ORIGIN_HYPOTHESIS")
        c["relevance"] = round(c["world_relevance"] * (.35 + .65 * c["freshness"])
                               + .05 * bool(c["corroborated"]) + .03 * bool(c["primary_sources"]), 4)
        for key in ("tokens", "entities", "title_keys", "title_origins", "publisher_types", "article_keys"):
            c.pop(key)
    clusters.sort(key=lambda c: (c["relevance"], c["freshness"], c["risk"], c["id"]), reverse=True)
    coverage = {"window_hours": 24, "input_items": input_count, "scanned_items": min(input_count, 600),
                "eligible_items": len(prepared), "unique_events": len(clusters),
                "relevant_events": sum(c["world_relevance"] >= .8 for c in clusters),
                "directional_events": sum(bool(c["impacts"]) for c in clusters),
                "primary_events": sum(bool(c["primary_sources"]) for c in clusters),
                "corroborated_events": sum(c["corroborated"] for c in clusters),
                "url_conflicts": len(conflicts), "quarantined_events": sum(not c["usable_evidence"] for c in clusters),
                "discarded_items": min(input_count, 600) - len(prepared),
                "truncated": input_count > 600 or len(clusters) > 80}
    return clusters[:80], coverage


def cluster_events(items, now=None):
    """Bounded event hypotheses ranked by world relevance, then freshness.

    Separate publisher families and nonidentical reporting provide heuristic
    corroboration, never proof of independence or truth. Metadata only is retained.
    """
    return _cluster(items, now or datetime.now(UTC))[0]


def world_snapshot(items, returns, market_asof, source_health, now=None, market_times=None, market_windows=None):
    now = now or datetime.now(UTC)
    events, coverage = _cluster(items, now)
    stamp = dt(market_asof)
    market_fresh = stamp is not None and 0 <= (now - stamp).total_seconds() <= 900

    def asof(symbol):
        return market_times.get(symbol) if market_times is not None else market_asof

    def reaction(symbol):
        at = dt(asof(symbol))
        value = returns.get(symbol)
        return value if (at and 0 <= (now - at).total_seconds() <= 900
                         and isinstance(value, (float, int)) and math.isfinite(value)) else None

    def window(symbol):
        value = dict((market_windows or {}).get(symbol) or {})
        minutes = value.get("minutes")
        known = isinstance(minutes, (int, float)) and math.isfinite(minutes) and minutes > 0
        return (f"{minutes:g} min" if known else "Inntil 13 fullførte 5-minuttersbarer; tidsrom ukjent"), value

    sectors = {}
    for group, etf in {"ENERGY": "XLE", "TECH": "XLK", "BANKS": "XLF", "AIRLINES": "XLI", "DEFENSE": "XLI", "MATERIALS": "XLB", "CONSUMER_DISCRETIONARY": "XLY", "RATES": "TLT", "GOLD": "GLD"}.items():
        relevant = [e for e in events if e["impacts"].get(group) and e["usable_evidence"]]
        hypothesis = sum(e["impacts"][group] * e["freshness"] * e["confidence"] * (1 if e["corroborated"] else .25) for e in relevant)
        confirmed = [e for e in relevant if e["corroborated"] and e["confidence"] >= .6 and e["freshness"] >= .5]
        move = reaction(etf)
        period, measured_window = window(etf)
        broad = group in {"AIRLINES", "DEFENSE"}
        alignment = bool(move is not None and hypothesis * move > 0 and abs(move) >= .001)
        confirmed_direction = any(e["impacts"][group] * hypothesis > 0 for e in confirmed)
        mixed = len({1 if e["impacts"][group] > 0 else -1 for e in relevant}) > 1
        sectors[group] = {
            "hypothesis": round(max(-20, min(20, hypothesis)), 3), "reaction": move,
            "benchmark": etf, "benchmark_scope": "BROAD_INDUSTRIAL_PROXY" if broad else "SECTOR_OR_ASSET_PROXY",
            "market_asof": asof(etf), "reaction_period": period, "reaction_window": measured_window,
            "evidence_events": len(relevant), "corroborated_events": len(confirmed),
            "evidence_status": "NO_EVENT_EVIDENCE" if not relevant else "MIXED_EVIDENCE" if mixed or abs(hypothesis) < .001 else "CORROBORATED_HYPOTHESIS" if confirmed else "UNCONFIRMED_HYPOTHESIS",
            "market_alignment": alignment,
            "reaction_confirmed": bool(alignment and confirmed_direction and not broad),
        }
    displayed = events[:30]
    coverage.update({"displayed_events": len(displayed), "retained_events": len(events),
                     "displayed_relevant_events": sum(e["world_relevance"] >= .8 for e in displayed),
                     "truncated": coverage["truncated"] or len(events) > 30})
    return {
        "version": "5.1", "mode": "PAPER/SIM", "asof": now.isoformat(), "interval_sec": WORLD_INTERVAL,
        "market_asof": market_asof, "market_fresh": market_fresh, "coverage": coverage,
        "events": displayed, "sectors": sectors,
        "proxies": {s: {"underlying": label, "data_label": note, "kind": "ETF_PROXY", "return": reaction(s),
                         "asof": asof(s), "return_period": window(s)[0], "return_window": window(s)[1]}
                    for s, (label, note) in PROXIES.items()},
        "unavailable": {"ULSD": "NO_LICENSED_QUOTE", "10Y_YIELD": "NO_DIRECT_QUOTE", "DXY": "PROXY_ONLY", "VIX": "PROXY_ONLY", "crack_spread": "NOT_INFERRED"},
        "crypto": {"events": [e for e in events if "CRYPTO" in e["impacts"]][:10], "note": "Independent crypto quotes/spread/cost/risk gates required"},
        "source_health": dict(source_health), "source_register": SOURCE_REGISTER,
        "note": "Title-level hypotheses. Different publishers are heuristic corroboration, not verified independence. Price alignment is not proof of causation or profit; missing evidence is not neutral evidence.",
    }


def event_route(world, group, now=None):
    now = now or datetime.now(UTC)
    at = dt(world.get("asof"))
    sector = world.get("sectors", {}).get(group, {})
    reaction_at = dt(sector.get("market_asof"))
    reaction_fresh = reaction_at and 0 <= (now - reaction_at).total_seconds() <= 900
    confirmed = any(e.get("usable_evidence", True) and e.get("corroborated") and e.get("confidence", 0) >= .6 and e.get("freshness", 0) >= .5 and e.get("impacts", {}).get(group, 0) > 0 for e in world.get("events", []))
    allowed = bool(at and 0 <= (now - at).total_seconds() <= 1200 and reaction_fresh and sector.get("reaction_confirmed") and sector.get("hypothesis", 0) > 0 and confirmed)
    return {"eligible": allowed, "reason": "CORROBORATED_REACTION" if allowed else "WAIT_EVIDENCE", "group": group, "asof": world.get("asof")}
