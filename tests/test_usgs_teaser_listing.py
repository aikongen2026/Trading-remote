"""Current USGS listing: release link before its date inside each teaser."""
import unittest
from datetime import UTC, datetime

from treasury_source import parse_usgs_listing

TEASER = """
<div class="node node--type--news node--view-mode--teaser c-usgs-teaser">
  <a href="/news/national-news-release/{slug}" class="d-link"><span class="usa-sr-only">{title}</span></a>
  <div class="d-title-info">
    <div class="d-info"><time datetime="{stamp}">{shown}</time></div>
    <h4 class="d-title">  {title}
</h4>
  </div>
</div>"""


def page(*teasers):
    return "<html><body><div class='views-view-grid'>" + "".join(teasers) + "</div></body></html>"


NOW = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)


class UsgsTeaserListingTests(unittest.TestCase):
    def test_teasers_parse_with_calendar_date(self):
        body = page(
            TEASER.format(slug="world-capacity-critical-minerals", title="USGS Projects Capacity",
                          stamp="2026-11-12T15:57:52Z", shown="November 12, 2026"),
            TEASER.format(slug="awards-states-data", title="USGS Awards $1.7 Million",
                          stamp="2026-11-09T20:55:56Z", shown="November 9, 2026"))
        rows = parse_usgs_listing(body, now=NOW)
        self.assertEqual([r["published_at"] for r in rows], ["2026-11-12", "2026-11-09"])
        self.assertEqual(rows[0]["url"],
                         "https://www.usgs.gov/news/national-news-release/world-capacity-critical-minerals")
        self.assertEqual(rows[0]["title"], "USGS Projects Capacity")
        self.assertEqual(rows[0]["role"], "CONTEXT_ONLY")

    def test_disagreeing_or_future_dates_and_offsite_links_are_dropped(self):
        body = page(
            TEASER.format(slug="mismatch", title="A", stamp="2026-11-12T15:57:52Z", shown="November 10, 2026"),
            TEASER.format(slug="future", title="B", stamp="2026-12-20T15:00:00Z", shown="December 20, 2026"),
            TEASER.replace('href="/news/', 'href="https://evil.test/news/').format(
                slug="offsite", title="C", stamp="2026-11-12T15:57:52Z", shown="November 12, 2026"))
        with self.assertRaisesRegex(ValueError, "TREASURY_LISTING_UNVERIFIED"):
            parse_usgs_listing(body, now=NOW)


if __name__ == "__main__":
    unittest.main()
