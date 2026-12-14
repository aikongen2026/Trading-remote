"""Fail-closed parser for dated metadata on Treasury's official release listing.

No HTTP requests, article bodies, inferred publication times, news scores, or
trading decisions. Tests use synthetic HTML; live markup acceptance must be
verified by the caller before reporting this source as working.
"""
from __future__ import annotations

import calendar
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

TREASURY_LISTING_URL = "https://home.treasury.gov/news/press-releases"
MAX_HTML_BYTES = 512 * 1024
MAX_RECORDS = 20
_MONTHS = {name.casefold(): number for number, name in enumerate(calendar.month_name) if name}
_DATE = re.compile(r"(" + "|".join(calendar.month_name[1:]) + r")\s+(\d{1,2}),\s+(\d{4})", re.IGNORECASE)
_RELEASE_PATH = re.compile(r"^/news/press-releases/([a-z]{1,8}[0-9]{1,8})/?$", re.IGNORECASE)
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_IGNORE = {"script", "style", "noscript", "template", "svg", "nav", "footer", "aside", "form", "select"}
_CONTAINERS = {"article", "section", "div", "li", "tr", "td"}
_RECORD_BOUNDARIES = {"article", "li", "tr"}


def _plain(value):
    return re.sub(r"\s+", " ", value).strip()


def _release_url(href):
    try:
        parsed = urlsplit(urljoin(TREASURY_LISTING_URL, str(href or "")))
        if (parsed.scheme != "https" or parsed.hostname != "home.treasury.gov"
                or parsed.username or parsed.password or parsed.port not in {None, 443}
                or parsed.query or not _RELEASE_PATH.fullmatch(parsed.path)):
            return ""
        return "https://home.treasury.gov" + parsed.path.rstrip("/")
    except (TypeError, ValueError):
        return ""


USGS_LISTING_URL = "https://www.usgs.gov/news/news-releases/national-news-releases"
USGS_FEED_URL = "https://www.usgs.gov/news/national-news-release/feed"

def _usgs_release_url(href):
    try:
        parsed=urlsplit(urljoin(USGS_LISTING_URL,str(href or "")))
        if (parsed.scheme!="https" or parsed.hostname!="www.usgs.gov" or
            parsed.username or parsed.password or parsed.port not in {None,443} or
            parsed.query or parsed.fragment or not re.fullmatch(
                r"/news/national-news-release/[a-z0-9][a-z0-9-]{1,220}/?",parsed.path)):
            return ""
        return "https://www.usgs.gov"+parsed.path.rstrip("/")
    except (ValueError,TypeError):
        return ""


class _ListingParser(HTMLParser):
    def __init__(self, today, limit, release_url=_release_url, source_name="US Treasury"):
        super().__init__(convert_charrefs=True)
        self.release_url=release_url
        self.source_name=source_name
        self.today = today
        self.limit = limit
        self.stack = []
        self.serial = 0
        self.pending = None
        self.anchor = None
        self.rows = {}
        self.conflicts = set()
        self.candidates = 0

    def _hidden(self):
        return bool(self.stack and self.stack[-1]["hidden"])

    def _path(self):
        return tuple((node["id"], node["tag"]) for node in self.stack)

    def _consider_date(self, value, path):
        match = _DATE.fullmatch(_plain(value))
        if not match:
            return
        # An invalid/future visible date invalidates an earlier pending date.
        self.pending = None
        try:
            published = date(int(match[3]), _MONTHS[match[1].casefold()], int(match[2]))
        except ValueError:
            return
        if published <= self.today:
            self.pending = {"date": published.isoformat(), "path": path,
                            "gap": 0, "serial": self.serial}

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        attributes = dict(attrs)
        self.serial += 1
        if len(self.stack) >= 100:
            raise ValueError("TREASURY_MARKUP_DEPTH_BUDGET")
        hidden = (self._hidden() or tag in _IGNORE or "hidden" in attributes
                  or str(attributes.get("aria-hidden", "")).casefold() == "true"
                  or re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", str(attributes.get("style", "")), re.IGNORECASE) is not None)
        if not hidden and tag in _RECORD_BOUNDARIES:
            self.pending = None
        if tag not in _VOID:
            self.stack.append({"tag": tag, "id": self.serial, "text": "", "hidden": hidden})
        if hidden:
            return
        if tag == "a":
            if self.anchor is not None:
                # Nested anchors are malformed; don't guess which title belongs.
                self.pending = None
            href = attributes.get("href", "")
            self.anchor = {"url": self.release_url(href), "text": "", "path": self._path(),
                           "date": dict(self.pending) if self.pending else None}

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.casefold() not in _VOID:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self._hidden():
            return
        text = _plain(data)
        if not text:
            return
        for node in self.stack:
            if not node["hidden"]:
                node["text"] = (node["text"] + " " + text)[-600:]
        if self.anchor is not None:
            self.anchor["text"] = (self.anchor["text"] + " " + text)[:600]
        else:
            self._consider_date(text, self._path())
        if self.pending and not _DATE.fullmatch(text):
            self.pending["gap"] += len(text)
            if self.pending["gap"] > 120:
                self.pending = None

    def _finish_anchor(self):
        anchor, self.anchor = self.anchor, None
        if not anchor or not anchor["url"]:
            return
        # A date is consumed by one release. It never spills into an undated
        # subsequent release, even if that following anchor shares a wrapper.
        self.pending = None
        publication = anchor["date"]
        title = _plain(anchor["text"])
        if (not publication or publication["gap"] > 120
                or self.serial - publication["serial"] > 24 or not title
                or len(title) > 300 or _DATE.fullmatch(title)
                or title.casefold() in {"read more", "continue reading", "more", "view", "click here"}):
            return
        shared = set(publication["path"]) & set(anchor["path"])
        if not any(tag in _CONTAINERS for _, tag in shared):
            return
        row = {"title": title, "url": anchor["url"], "published_at": publication["date"],
               "publication_precision": "DATE", "source": self.source_name, "role": "CONTEXT_ONLY"}
        self.candidates += 1
        if self.candidates > 200:
            raise ValueError("TREASURY_RECORD_BUDGET")
        previous = self.rows.get(row["url"])
        if row["url"] in self.conflicts:
            return
        if previous and previous != row:
            self.conflicts.add(row["url"])
            self.rows.pop(row["url"])
            return
        self.rows[row["url"]] = row

    def handle_endtag(self, tag):
        tag = tag.casefold()
        index = next((i for i in range(len(self.stack) - 1, -1, -1) if self.stack[i]["tag"] == tag), None)
        if index is None:
            return
        node = self.stack[index]
        if not node["hidden"]:
            if tag == "a":
                self._finish_anchor()
            elif self.anchor is None:
                self._consider_date(node["text"], self._path())
            if tag in _RECORD_BOUNDARIES:
                self.pending = None
        del self.stack[index:]


def _parse_listing(body, now=None, limit=20, *, release_url, source_name):
    """Return dated title/link metadata or raise when the listing is unverified.

    Only a nearby, complete visible English date preceding a canonical Treasury
    release anchor in a shared content container is accepted. CSS classes are
    irrelevant. DATE precision is retained; midnight is never fabricated.
    """
    if isinstance(body, bytes):
        if len(body) > MAX_HTML_BYTES:
            raise ValueError("TREASURY_RESPONSE_BUDGET")
        body = body.decode("utf-8-sig")
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError("TREASURY_RESPONSE_BUDGET")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    parser = _ListingParser(today, max(1, min(MAX_RECORDS, int(limit))),release_url,source_name)
    parser.feed(body)
    parser.close()
    rows = sorted(parser.rows.values(), key=lambda row: (row["published_at"], row["url"]), reverse=True)
    if not rows:
        raise ValueError("TREASURY_LISTING_UNVERIFIED")
    return rows[:parser.limit]


def parse_treasury_listing(body,now=None,limit=20):
    return _parse_listing(body,now,limit,release_url=_release_url,source_name="US Treasury")


class _UsgsTeaserParser(HTMLParser):
    """USGS listing teasers: the release link comes BEFORE its date.

    Each teaser container holds one canonical release link, one <time> whose
    visible English date must agree with its datetime attribute (New York
    calendar day), and one title heading. Anything ambiguous is dropped.
    """
    def __init__(self, today):
        super().__init__(convert_charrefs=True)
        self.today = today
        self.depth = 0
        self.teaser = None
        self.capture = None
        self.rows = {}
        self.conflicts = set()
        self.candidates = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        attributes = dict(attrs)
        classes = str(attributes.get("class") or "").split()
        if tag in _VOID:
            return
        self.depth += 1
        if self.depth > 200:
            raise ValueError("TREASURY_MARKUP_DEPTH_BUDGET")
        if self.teaser is None:
            if tag == "div" and "c-usgs-teaser" in classes:
                self.teaser = {"depth": self.depth, "urls": set(), "times": [], "titles": []}
            return
        if tag == "a":
            url = _usgs_release_url(attributes.get("href", ""))
            if url:
                self.teaser["urls"].add(url)
        elif tag == "time":
            self.capture = {"kind": "time", "depth": self.depth, "text": "",
                            "datetime": str(attributes.get("datetime") or "")}
        elif tag in {"h2", "h3", "h4"} and "d-title" in classes:
            self.capture = {"kind": "title", "depth": self.depth, "text": ""}

    def handle_data(self, data):
        if self.capture is not None:
            self.capture["text"] = (self.capture["text"] + " " + data)[:600]

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if tag in _VOID or self.depth == 0:
            return
        if self.capture is not None and self.capture["depth"] == self.depth:
            capture, self.capture = self.capture, None
            if self.teaser is not None:
                key = "times" if capture["kind"] == "time" else "titles"
                self.teaser[key].append(capture)
        if self.teaser is not None and self.teaser["depth"] == self.depth:
            teaser, self.teaser = self.teaser, None
            self._finish(teaser)
        self.depth -= 1

    def _finish(self, teaser):
        if len(teaser["urls"]) != 1 or len(teaser["times"]) != 1 or len(teaser["titles"]) != 1:
            return
        stamp = teaser["times"][0]
        match = _DATE.fullmatch(_plain(stamp["text"]))
        if not match:
            return
        try:
            shown = date(int(match[3]), _MONTHS[match[1].casefold()], int(match[2]))
            at = datetime.fromisoformat(stamp["datetime"].replace("Z", "+00:00"))
        except (ValueError, KeyError):
            return
        if at.tzinfo is None or at.astimezone(ZoneInfo("America/New_York")).date() != shown:
            return
        if shown > self.today:
            return
        title = _plain(teaser["titles"][0]["text"])
        if not title or len(title) > 300 or _DATE.fullmatch(title):
            return
        url = next(iter(teaser["urls"]))
        row = {"title": title, "url": url, "published_at": shown.isoformat(),
               "publication_precision": "DATE", "source": "USGS", "role": "CONTEXT_ONLY"}
        self.candidates += 1
        if self.candidates > 200:
            raise ValueError("TREASURY_RECORD_BUDGET")
        if url in self.conflicts:
            return
        previous = self.rows.get(url)
        if previous and previous != row:
            self.conflicts.add(url)
            self.rows.pop(url)
            return
        self.rows[url] = row


def parse_usgs_listing(body,now=None,limit=20):
    """Official USGS listing metadata only. No synthesized publication time.

    The current USGS layout puts each release link BEFORE its date inside a
    teaser, so teasers are read first: the generic date-then-link reader could
    pair one teaser's date with the next teaser's link. The generic reader is
    only a fallback for an older layout without teasers.
    """
    if isinstance(body, bytes):
        if len(body) > MAX_HTML_BYTES:
            raise ValueError("TREASURY_RESPONSE_BUDGET")
        body = body.decode("utf-8-sig")
    if not isinstance(body, str) or len(body.encode("utf-8")) > MAX_HTML_BYTES:
        raise ValueError("TREASURY_RESPONSE_BUDGET")
    if "c-usgs-teaser" not in body:
        return _parse_listing(body,now,limit,release_url=_usgs_release_url,source_name="USGS")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    parser = _UsgsTeaserParser(now.astimezone(ZoneInfo("America/New_York")).date())
    parser.feed(body)
    parser.close()
    rows = sorted(parser.rows.values(), key=lambda row: (row["published_at"], row["url"]), reverse=True)
    if not rows:
        raise ValueError("TREASURY_LISTING_UNVERIFIED")
    return rows[:max(1, min(MAX_RECORDS, int(limit)))]


def parse_usgs_feed(body,now=None,limit=20):
    """Official publisher RSS fallback; retain conservative calendar dates.

    Never use update time as publication time, article text or off-origin
    links. An RSS failure is still an unavailable source, not empty success.
    """
    if isinstance(body,str):
        body=body.encode('utf-8')
    if not isinstance(body,bytes) or len(body)>MAX_HTML_BYTES:
        raise ValueError('USGS_FEED_RESPONSE_BUDGET')
    if b'<!DOCTYPE' in body.upper() or b'<!ENTITY' in body.upper():
        raise ValueError('USGS_FEED_INVALID_XML')
    try:
        root=ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError('USGS_FEED_INVALID_XML') from exc
    def tag(node):
        return node.tag.split('}')[-1].lower()
    if tag(root) not in {'rss','rdf','feed'}:
        raise ValueError('USGS_FEED_INVALID_XML')
    now=now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError('USGS_FEED_UNVERIFIED')
    zone=ZoneInfo('America/New_York')
    today=now.astimezone(zone).date()
    rows={}
    conflicts=set()
    seen=0
    for node in root.iter():
        if tag(node) not in {'item','entry'}:
            continue
        seen+=1
        if seen>200:
            raise ValueError('USGS_FEED_RESPONSE_BUDGET')
        def values(*keys):
            return [_plain(''.join(c.itertext())) for c in node if tag(c) in keys]
        titles=values('title')
        publications=values('pubdate','published','date')
        links=[_usgs_release_url((c.text or '').strip() or c.get('href',''))
               for c in node if tag(c)=='link' and c.get('rel','alternate')=='alternate']
        links=set(filter(None,links))
        if len(titles)!=1 or len(publications)!=1 or len(links)!=1:
            continue
        title=_plain(re.sub(r'<[^>]+>',' ',titles[0]))
        if not 1<=len(title)<=300 or title.casefold() in {'read more','read article','more'}:
            continue
        raw=publications[0]
        try:
            if re.fullmatch(r'\d{4}-\d{2}-\d{2}',raw):
                day=date.fromisoformat(raw)
            else:
                try:
                    at=datetime.fromisoformat(raw.replace('Z','+00:00'))
                except ValueError:
                    at=parsedate_to_datetime(raw)
                if at is None or at.tzinfo is None or at>now:
                    continue
                day=at.astimezone(zone).date()
        except (ValueError,TypeError,OverflowError,OSError):
            continue
        if day>today:
            continue
        url=next(iter(links))
        row={'title':title,'url':url,'published_at':day.isoformat(),
             'publication_precision':'DATE','source':'USGS','role':'CONTEXT_ONLY'}
        if url in conflicts:
            continue
        if url in rows and rows[url]!=row:
            conflicts.add(url)
            rows.pop(url,None)
            continue
        rows[url]=row
    if not rows:
        raise ValueError('USGS_FEED_UNVERIFIED')
    return sorted(rows.values(),key=lambda row:(row['published_at'],row['url']),reverse=True)[:max(1,min(MAX_RECORDS,int(limit)))]
