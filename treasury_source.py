"""Fail-closed parser for dated metadata on Treasury's official release listing.

No HTTP requests, article bodies, inferred publication times, news scores, or
trading decisions. Tests use synthetic HTML; live markup acceptance must be
verified by the caller before reporting this source as working.
"""
from __future__ import annotations

import calendar
import re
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


def parse_usgs_listing(body,now=None,limit=20):
    """Official USGS listing metadata only. No synthesized publication time."""
    return _parse_listing(body,now,limit,release_url=_usgs_release_url,source_name="USGS")
