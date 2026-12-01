"""Regression coverage for provenance, source independence and world relevance."""
import unittest
from datetime import UTC, datetime, timedelta

from global_intelligence import (
    canonical_url,
    classify,
    cluster_events,
    event_route,
    world_snapshot,
)


class WorldEventIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 17, tzinfo=UTC)

    def item(self, title="OPEC announces oil production cut", url="https://a.example/news/1", minutes=0, **extra):
        return {"headline": title, "url": url, "source": "test",
                "ts": (self.now - timedelta(minutes=minutes)).isoformat(), **extra}

    def snapshot(self, rows, returns=None, **kwargs):
        return world_snapshot(rows, {"XLE": .01} if returns is None else returns,
                              self.now.isoformat(), {}, self.now, **kwargs)

    def independent(self):
        return [self.item(), self.item("OPEC ministers approve oil production cut", "https://b.example/news/2")]

    def test_conflicting_article_url_is_quarantined_from_direction_and_links(self):
        url = "https://avanza.se/placera/telegram/one-article"
        world = self.snapshot([self.item(url=url), self.item("Embracer acquires gaming studio", url)])
        self.assertEqual(world["coverage"]["url_conflicts"], 1)
        self.assertEqual(world["coverage"]["quarantined_events"], 2)
        for event in world["events"]:
            self.assertEqual(event["evidence_status"], "URL_CONFLICT")
            self.assertEqual(event["url"], "")
            self.assertFalse(event["usable_evidence"])
            self.assertFalse(event["impacts"])
            self.assertFalse(event["corroborated"])
            self.assertTrue(all(not article["url"] for article in event["source_articles"]))
        self.assertEqual(world["sectors"]["ENERGY"]["evidence_status"], "NO_EVENT_EVIDENCE")
        self.assertFalse(event_route(world, "ENERGY", self.now)["eligible"])

    def test_tracking_alias_conflicts_but_article_ids_stay_distinct(self):
        original = "https://www.example.com/news?id=100&utm_source=email#section"
        alias = "http://example.com/news?fbclid=tracking&id=100"
        self.assertEqual(canonical_url(original), canonical_url(alias))
        self.assertNotEqual(canonical_url(original), canonical_url("https://example.com/news?id=101"))
        rows = [self.item(url=original), self.item("Embracer acquires gaming studio", alias)]
        self.assertEqual(self.snapshot(rows)["coverage"]["url_conflicts"], 1)

    def test_exact_headline_copies_do_not_manufacture_independence(self):
        world = self.snapshot([self.item(), self.item(url="https://b.example/news/2")])
        event = world["events"][0]
        self.assertEqual(event["copies"], 2)
        self.assertEqual(event["independent_sources"], 1)
        self.assertEqual(len(event["publisher_origins"]), 2)
        self.assertFalse(world["sectors"]["ENERGY"]["reaction_confirmed"])
        self.assertFalse(event_route(world, "ENERGY", self.now)["eligible"])

    def test_original_wire_and_attributed_copy_are_one_family(self):
        rows = [self.item(url="https://www.reuters.com/world/opec-cut"),
                self.item("Reuters: OPEC ministers approve oil production cut", "https://b.example/reprint")]
        event = cluster_events(rows, self.now)[0]
        self.assertEqual(event["origins"], ["reuters"])
        self.assertFalse(event["corroborated"])

    def test_publisher_subdomains_are_not_independent(self):
        rows = [self.item(url="https://news.example.com/news/1"),
                self.item("OPEC ministers approve oil production cut", "https://finance.example.com/news/2")]
        self.assertEqual(cluster_events(rows, self.now)[0]["independent_sources"], 1)

    def test_distinct_reporting_is_corroborated_but_missing_market_data_blocks_route(self):
        world = self.snapshot(self.independent())
        self.assertEqual(world["events"][0]["independent_sources"], 2)
        self.assertTrue(event_route(world, "ENERGY", self.now)["eligible"])
        no_price = self.snapshot(self.independent(), returns={})
        self.assertIsNone(no_price["sectors"]["ENERGY"]["reaction"])
        self.assertFalse(event_route(no_price, "ENERGY", self.now)["eligible"])

    def test_official_primary_is_labelled_without_automatic_confirmation(self):
        world = self.snapshot([self.item("Federal Reserve cuts rates", "https://www.federalreserve.gov/newsevents/release.htm")], returns={"XLK": .01})
        event = world["events"][0]
        self.assertEqual(event["source_types"], {"OFFICIAL_PRIMARY": 1})
        self.assertEqual(world["coverage"]["primary_events"], 1)
        self.assertFalse(event["corroborated"])
        self.assertFalse(world["sectors"]["TECH"]["reaction_confirmed"])

    def test_fresh_world_event_survives_company_news_flood_and_input_reordering(self):
        companies = [self.item(f"Company {i} publishes quarterly report", f"https://a.example/company/{i}") for i in range(100)]
        rows = companies + [self.item(minutes=50), self.item("OPEC ministers approve oil production cut", "https://b.example/news/2", minutes=49)]
        world = self.snapshot(rows)
        self.assertEqual(world["events"][0]["kind"], "supply_decrease")
        self.assertEqual(world["events"], self.snapshot(list(reversed(rows)))["events"])
        self.assertEqual(world["coverage"]["unique_events"], 101)
        self.assertEqual(world["coverage"]["relevant_events"], 1)
        self.assertEqual(world["coverage"]["displayed_events"], 30)
        self.assertTrue(world["coverage"]["truncated"])

    def test_negated_forecast_and_failed_events_do_not_get_direction(self):
        for headline in (
            "OPEC may announce oil production cut", "OPEC considers oil production cut",
            "Fed rate cut expected next month", "Markets price in Fed rate cut",
            "Ceasefire talks resume", "Ceasefire violated by new attack",
            "Ceasefire breached in overnight attack", "Ceasefire expires after deadline",
            "Ceasefire at risk", "Economy avoids recession", "Recession risks ease",
            "Will OPEC announce oil production cut?", "Oil refinery outage resolved",
            "Tesla announces production cut", "Retail bank cuts rates on mortgages",
        ):
            with self.subTest(headline=headline):
                self.assertFalse(classify(headline)["impacts"])
        self.assertEqual(classify("US inflation higher than expected")["kind"], "tightening")
        self.assertEqual(classify("Federal Reserve cuts rates")["kind"], "easing")

    def test_conflicting_actual_narratives_are_not_directional(self):
        event = classify("OPEC announces oil production cut; oil demand falls")
        self.assertEqual(event["claim_status"], "CONFLICTING_CLAIMS")
        self.assertFalse(event["impacts"])

    def test_known_distinct_actors_are_not_merged_as_corroboration(self):
        rows = [self.item("Iran announces oil production cut"),
                self.item("Russia announces oil production cut", "https://b.example/news/2")]
        self.assertEqual(len(cluster_events(rows, self.now)), 2)

    def test_missing_or_ambiguous_actor_never_enables_fuzzy_corroboration(self):
        cases = (
            ("Bank of England cuts rates", "Bank of Japan cuts rates", "TECH", "XLK"),
            ("Norway announces oil production cut", "Brazil announces oil production cut", "ENERGY", "XLE"),
            ("Iran announces oil production cut", "Country announces oil production cut", "ENERGY", "XLE"),
            ("Iran announces oil production cut", "Iran and Russia announce oil production cut", "ENERGY", "XLE"),
            ("Country announces oil production cut after Iran meeting",
             "Country confirms oil production cut after Iran meeting", "ENERGY", "XLE"),
        )
        for first, second, group, benchmark in cases:
            with self.subTest(first=first, second=second):
                rows = [self.item(first), self.item(second, "https://b.example/news/2")]
                world = self.snapshot(rows, returns={benchmark: .02})
                self.assertEqual(len(world["events"]), 2)
                self.assertTrue(all(e["independent_sources"] == 1 for e in world["events"]))
                self.assertTrue(all(not e["corroborated"] for e in world["events"]))
                self.assertFalse(world["sectors"][group]["reaction_confirmed"])
                self.assertFalse(event_route(world, group, self.now)["eligible"])

    def test_unsupported_actor_copies_stay_one_family_and_opec_still_corroborates(self):
        headline = "Norway announces oil production cut"
        copies = [self.item(headline), self.item(headline, "https://b.example/news/2")]
        event = cluster_events(copies, self.now)[0]
        self.assertEqual(event["copies"], 2)
        self.assertEqual(event["independent_sources"], 1)
        self.assertFalse(event["corroborated"])
        world = self.snapshot(self.independent())
        self.assertEqual(len(world["events"]), 1)
        self.assertEqual(world["events"][0]["independent_sources"], 2)
        self.assertTrue(event_route(world, "ENERGY", self.now)["eligible"])

    def test_known_actor_coordinated_with_unsupported_actor_is_ambiguous(self):
        cases = [("Iran announces oil production cut", f"Iran {joiner} Norway announce oil production cut", "ENERGY", "XLE")
                 for joiner in ("and", "&", "or", "with", "plus", "+", ",", "alongside")]
        cases.append(("Bank of England announces rate cut", "Bank of England and Bank of Japan announce rate cut", "TECH", "XLK"))
        for first, coordinated, group, benchmark in cases:
            with self.subTest(coordinated=coordinated):
                world = self.snapshot([self.item(first), self.item(coordinated, "https://b.example/news/2")],
                                      returns={benchmark: .02})
                self.assertEqual(len(world["events"]), 2)
                self.assertTrue(all(not event["corroborated"] for event in world["events"]))
                self.assertFalse(event_route(world, group, self.now)["eligible"])

    def test_no_evidence_is_distinct_from_neutral_and_proxy_cannot_confirm_subsector(self):
        empty = self.snapshot([], returns={"XLE": .02})
        self.assertEqual(empty["sectors"]["ENERGY"]["evidence_status"], "NO_EVENT_EVIDENCE")
        self.assertFalse(empty["sectors"]["ENERGY"]["reaction_confirmed"])
        rows = [self.item("Iran announces ceasefire deal"),
                self.item("Iran confirms ceasefire deal", "https://b.example/news/2")]
        world = self.snapshot(rows, returns={"XLI": .02})
        self.assertEqual(world["sectors"]["AIRLINES"]["benchmark_scope"], "BROAD_INDUSTRIAL_PROXY")
        self.assertFalse(world["sectors"]["AIRLINES"]["reaction_confirmed"])
        self.assertFalse(event_route(world, "AIRLINES", self.now)["eligible"])

    def test_actual_return_period_is_preserved_without_inventing_missing_duration(self):
        measured = {"start": "2026-12-01T16:00:00+00:00", "end": self.now.isoformat(), "minutes": 60, "bars": 13}
        world = self.snapshot(self.independent(), market_windows={"XLE": measured})
        self.assertEqual(world["sectors"]["ENERGY"]["reaction_period"], "60 min")
        self.assertEqual(world["sectors"]["ENERGY"]["reaction_window"], measured)
        self.assertEqual(world["proxies"]["XLE"]["return_window"], measured)
        self.assertIn("ukjent", world["sectors"]["TECH"]["reaction_period"])

    def test_invalid_future_and_stale_items_are_counted_as_discarded(self):
        world = self.snapshot([self.item(ts="invalid"), self.item(minutes=-5), self.item(minutes=1500)])
        self.assertFalse(world["events"])
        self.assertEqual(world["coverage"]["discarded_items"], 3)


if __name__ == "__main__":
    unittest.main()
