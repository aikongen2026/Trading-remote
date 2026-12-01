"""Synthetic HTML fixtures only; these are not captured Treasury live markup."""
import unittest
from datetime import UTC, datetime

from treasury_source import MAX_HTML_BYTES, parse_treasury_listing


class TreasurySourceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 17, tzinfo=UTC)

    @staticmethod
    def release(identifier="sb0700", published="November 30, 2026", title="Treasury publishes a dated statement", href=None):
        href = href or "/news/press-releases/" + identifier
        return f'<article><div><time>{published}</time><h3><a href="{href}">{title}</a></h3></div></article>'

    def parse(self, body, **kwargs):
        return parse_treasury_listing(body, now=self.now, **kwargs)

    def test_only_metadata_and_date_precision_are_returned(self):
        rows = self.parse(self.release(title="Treasury announces a statement &amp; readout"))
        self.assertEqual(rows, [{"title": "Treasury announces a statement & readout",
                                "url": "https://home.treasury.gov/news/press-releases/sb0700",
                                "published_at": "2026-11-30", "publication_precision": "DATE",
                                "source": "US Treasury", "role": "CONTEXT_ONLY"}])
        self.assertNotIn("T", rows[0]["published_at"])

    def test_category_anchor_and_nested_title_do_not_break_association(self):
        body = ('<div><div>November 30, 2026 <a href="/news/readouts">Readouts</a></div>'
                '<h3><a href="https://home.treasury.gov/news/press-releases/sb0700/">'
                'READOUT: <strong>Secretary meeting</strong> with officials</a></h3></div>')
        row = self.parse(body)[0]
        self.assertEqual(row["published_at"], "2026-11-30")
        self.assertEqual(row["title"], "READOUT: Secretary meeting with officials")

    def test_date_cannot_be_reused_for_an_undated_following_release(self):
        body = ('<div><time>November 30, 2026</time><a href="/news/press-releases/sb0700">Dated statement</a>'
                '<a href="/news/press-releases/sb0701">Undated statement</a></div>')
        rows = self.parse(body)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["url"].endswith("sb0700"))

    def test_invalid_and_future_dates_are_rejected(self):
        for published in ("February 30, 2026", "December 2, 2026", "soon", "2026-11-30"):
            with self.subTest(published=published), self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.parse(self.release(published=published))

    def test_offhost_credentialed_query_and_nonrelease_links_are_rejected(self):
        for href in ("https://evil.example/news/press-releases/sb0700",
                     "https://home.treasury.gov.evil.example/news/press-releases/sb0700",
                     "https://user:pass@home.treasury.gov/news/press-releases/sb0700",
                     "/news/press-releases/sb0700?redirect=https://evil.example",
                     "/news/press-releases", "/news/press-releases/rss", "javascript:alert(1)"):
            with self.subTest(href=href), self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.parse(self.release(href=href))

    def test_hidden_navigation_and_script_dates_cannot_supply_publication_date(self):
        for prefix in ('<script>November 30, 2026</script>', '<nav>November 30, 2026</nav>',
                       '<div hidden>November 30, 2026</div>', '<div aria-hidden="true">November 30, 2026</div>',
                       '<span style="display:none">November 30, 2026</span>'):
            body = '<div>' + prefix + '<a href="/news/press-releases/sb0700">Undated statement</a></div>'
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.parse(body)

    def test_distant_dates_and_separate_records_are_not_borrowed(self):
        bodies = [
            '<div>November 30, 2026<p>' + 'Unrelated paragraph. ' * 12 + '</p><a href="/news/press-releases/sb0700">Statement</a></div>',
            '<main><div>November 30, 2026</div><div><a href="/news/press-releases/sb0700">Statement</a></div></main>',
            '<div><article>November 30, 2026</article><article><a href="/news/press-releases/sb0700">Statement</a></article></div>',
        ]
        for body in bodies:
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.parse(body)

    def test_newest_records_are_selected_with_bounded_count(self):
        body = ''.join(self.release(identifier=f"sb{700 + day}", published=f"November {day}, 2026") for day in range(1, 31))
        rows = self.parse(body, limit=500)
        self.assertEqual(len(rows), 20)
        self.assertEqual(rows[0]["published_at"], "2026-11-30")
        self.assertEqual(len(self.parse(body, limit=3)), 3)

    def test_oversize_response_and_title_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "RESPONSE_BUDGET"):
            self.parse(b'x' * (MAX_HTML_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            self.parse(self.release(title="x" * 301))

    def test_duplicate_release_links_do_not_duplicate_records_or_keep_conflicts(self):
        same = self.release()
        self.assertEqual(len(self.parse(same + same)), 1)
        conflicting = self.release(title="Another unrelated headline with the same release URL")
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            self.parse(same + conflicting)

    def test_empty_or_changed_markup_is_not_a_successful_empty_source(self):
        for body in ("", "<html><body>Access denied</body></html>", self.release(title="")):
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, "UNVERIFIED"):
                self.parse(body)

    def test_future_day_is_evaluated_in_treasurys_timezone(self):
        with self.assertRaisesRegex(ValueError, "UNVERIFIED"):
            parse_treasury_listing(self.release(published="December 1, 2026"), now=datetime(2026, 12, 1, 2, tzinfo=UTC))


if __name__ == "__main__":
    unittest.main()
