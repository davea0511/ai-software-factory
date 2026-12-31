"""Competitor pricing ingestion, stats, segment splits, and featured selection."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from competitor_db import PricingDatabase, parse_pricing_data_block, stats_from_values


def competitor(
    name: str,
    *,
    price: float,
    size_rank: int,
    segment: str,
    top3: bool = False,
) -> dict:
    return {
        "name": name,
        "website_url": f"https://{name.lower().replace(' ', '')}.test",
        "segment_group": segment,
        "executive_summary": f"{name} sells library software.",
        "product_summary": f"{name} catalog",
        "value_proposition": f"{name} is easy to start.",
        "estimated_market_cap": f"{size_rank}00 million USD",
        "target_customer": "neighborhood libraries",
        "is_top_3_largest": top3,
        "size_rank": size_rank,
        "source_url": f"https://{name.lower().replace(' ', '')}.test/pricing",
        "pricing_scenarios": [
            {
                "scenario_type": "recurring",
                "label": "Standard",
                "normalized_amount_usd": price,
                "billing_interval": "month",
                "currency": "USD",
                "scenario": {
                    "label": "Standard",
                    "amount": price,
                    "currency": "USD",
                    "billing_interval": "month",
                    "setup_fee": 0,
                    "minimum_term_months": 0,
                    "features": ["catalog"],
                },
            }
        ],
    }


class PricingStatsTests(unittest.TestCase):
    def test_count_low_high_mean_median(self) -> None:
        stats = stats_from_values(4, [10, 20, 30, 40])
        self.assertEqual(stats.count, 4)
        self.assertEqual(stats.priced_count, 4)
        self.assertEqual(stats.low, 10)
        self.assertEqual(stats.high, 40)
        self.assertEqual(stats.mean, 25)
        self.assertEqual(stats.median, 25)

    def test_ingest_computes_overall_stats_and_featured_set(self) -> None:
        payload = {
            "competitors": [
                competitor("Alpha", price=80, size_rank=1, segment="enterprise", top3=True),
                competitor("Bravo", price=60, size_rank=2, segment="enterprise", top3=True),
                competitor("Charlie", price=40, size_rank=3, segment="smb", top3=True),
                competitor("Delta", price=10, size_rank=4, segment="smb"),
                competitor("Echo", price=120, size_rank=5, segment="enterprise"),
                competitor("Foxtrot", price=25, size_rank=6, segment="smb"),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            counts = db.ingest_pricing_data(payload)
            self.assertEqual(counts["competitors"], 6)
            self.assertEqual(counts["scenarios"], 6)
            stats = db.compute_stats()
            self.assertEqual(stats.count, 6)
            self.assertEqual(stats.low, 10)
            self.assertEqual(stats.high, 120)
            self.assertEqual(stats.mean, (80 + 60 + 40 + 10 + 120 + 25) / 6)
            self.assertEqual(stats.median, 50)
            featured = db.select_featured_competitors()
            names = [item.name for item in featured]
            self.assertLessEqual(len(featured), 5)
            self.assertIn("Alpha", names)
            self.assertIn("Bravo", names)
            self.assertIn("Charlie", names)
            self.assertIn("Echo", names)
            self.assertIn("Delta", names)
            echo = next(item for item in featured if item.name == "Echo")
            self.assertIn("highest price", echo.reasons)
            self.assertEqual(echo.price_usd, 120)
            self.assertTrue(echo.executive_summary)
            self.assertTrue(echo.value_proposition)
            self.assertTrue(echo.estimated_market_cap)
            self.assertTrue(echo.target_customer)
            db.close()

    def test_featured_selection_deduplicates_when_largest_is_also_high_or_low(self) -> None:
        payload = {
            "competitors": [
                competitor("GiantCheap", price=5, size_rank=1, segment="all", top3=True),
                competitor("Mid", price=20, size_rank=2, segment="all", top3=True),
                competitor("GiantDear", price=90, size_rank=3, segment="all", top3=True),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            featured = db.select_featured_competitors()
            names = [item.name for item in featured]
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(set(names), {"GiantCheap", "Mid", "GiantDear"})
            cheap = next(item for item in featured if item.name == "GiantCheap")
            dear = next(item for item in featured if item.name == "GiantDear")
            self.assertIn("lowest price", cheap.reasons)
            self.assertIn("highest price", dear.reasons)
            db.close()


class SegmentSplitTests(unittest.TestCase):
    def test_tight_segment_groups_split_the_report(self) -> None:
        payload = {
            "competitors": [
                competitor("EntA", price=100, size_rank=1, segment="enterprise", top3=True),
                competitor("EntB", price=110, size_rank=2, segment="enterprise", top3=True),
                competitor("EntC", price=105, size_rank=3, segment="enterprise", top3=True),
                competitor("SmbA", price=10, size_rank=4, segment="smb"),
                competitor("SmbB", price=12, size_rank=5, segment="smb"),
                competitor("SmbC", price=11, size_rank=6, segment="smb"),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            split, detail = db.should_split_by_segment()
            self.assertTrue(split, detail)
            analysis = db.analyze()
            self.assertTrue(analysis.segmented)
            self.assertEqual({item.name for item in analysis.segments}, {"enterprise", "smb"})
            report = db.render_markdown_report(analysis)
            self.assertIn("Competitors analyzed (N): 6", report)
            self.assertIn("Segment: enterprise", report)
            self.assertIn("Segment: smb", report)
            self.assertIn("Estimated market cap:", report)
            db.record_analysis_run(analysis)
            row = db.connect().execute("SELECT total_competitors, segmented FROM analysis_runs").fetchone()
            self.assertEqual(row["total_competitors"], 6)
            self.assertEqual(row["segmented"], 1)
            db.close()

    def test_mixed_prices_inside_each_group_do_not_split(self) -> None:
        payload = {
            "competitors": [
                competitor("EntA", price=10, size_rank=1, segment="enterprise", top3=True),
                competitor("EntB", price=100, size_rank=2, segment="enterprise", top3=True),
                competitor("SmbA", price=15, size_rank=3, segment="smb", top3=True),
                competitor("SmbB", price=95, size_rank=4, segment="smb"),
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            split, detail = db.should_split_by_segment()
            self.assertFalse(split, detail)
            report = db.render_markdown_report()
            self.assertNotIn("Segment: enterprise", report)
            self.assertIn("| Median |", report)
            db.close()


class PricingBasisAndSizeTests(unittest.TestCase):
    def test_one_time_and_recurring_prices_are_never_mixed(self) -> None:
        payload = {
            "competitors": [
                {
                    **competitor("MonthlyCo", price=99, size_rank=1, segment="saas", top3=True),
                },
                {
                    "name": "ProjectCo",
                    "website_url": "https://projectco.test",
                    "segment_group": "agency",
                    "executive_summary": "ProjectCo sells fixed projects.",
                    "product_summary": "Project build",
                    "value_proposition": "Done for you",
                    "estimated_market_cap": "Unknown",
                    "target_customer": "small libraries",
                    "size_rank": 2,
                    "source_url": "https://projectco.test/pricing",
                    "pricing_scenarios": [
                        {
                            "scenario_type": "one_time",
                            "label": "Project",
                            "normalized_amount_usd": 13000,
                            "currency": "USD",
                            "scenario": {
                                "label": "Project",
                                "amount": 13000,
                                "currency": "USD",
                                "unit": "project",
                                "scope_summary": "One build",
                                "credit_or_refund_terms": "none",
                                "features": [],
                            },
                        }
                    ],
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            monthly = db.compute_stats(basis="recurring_monthly")
            one_time = db.compute_stats(basis="one_time")
            self.assertEqual(monthly.low, 99)
            self.assertEqual(monthly.high, 99)
            self.assertEqual(one_time.low, 13000)
            self.assertEqual(one_time.high, 13000)
            report = db.render_markdown_report()
            self.assertIn("Recurring monthly prices", report)
            self.assertIn("One-time prices", report)
            self.assertIn("$99.00", report)
            self.assertIn("$13,000.00", report)
            self.assertNotIn("Price distribution across all competitors", report)
            db.close()

    def test_unknown_size_does_not_label_alphabetical_largest(self) -> None:
        payload = {
            "competitors": [
                {
                    **competitor("Zulu", price=80, size_rank=1, segment="smb"),
                    "size_rank": None,
                    "estimated_market_cap": "Unknown",
                    "is_top_3_largest": False,
                },
                {
                    **competitor("Alpha", price=10, size_rank=2, segment="smb"),
                    "size_rank": None,
                    "estimated_market_cap": "Unknown",
                    "is_top_3_largest": False,
                },
                {
                    **competitor("Mid", price=40, size_rank=3, segment="smb"),
                    "size_rank": None,
                    "estimated_market_cap": "",
                    "is_top_3_largest": False,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            analysis = db.analyze()
            self.assertTrue(analysis.size_unknown)
            featured = analysis.featured
            self.assertTrue(featured)
            for item in featured:
                self.assertNotIn("largest company", item.reasons)
            names = [item.name for item in featured]
            self.assertIn("Zulu", names)
            self.assertIn("Alpha", names)
            report = db.render_markdown_report(analysis)
            self.assertIn("Company size is unknown", report)
            self.assertIn("No competitor is labeled largest", report)
            db.close()


class PricingDataParseTests(unittest.TestCase):
    def test_fenced_pricing_data_block_is_parsed_and_invalid_block_is_ignored(self) -> None:
        text = (
            "SUMMARY: Scan complete.\n\n"
            "```json pricing_data\n"
            '{"competitors": [{"name": "Alpha", "pricing_scenarios": []}]}\n'
            "```\n"
        )
        parsed = parse_pricing_data_block(text)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["competitors"][0]["name"], "Alpha")
        self.assertIsNone(parse_pricing_data_block("SUMMARY: no json here"))
        self.assertIsNone(parse_pricing_data_block("```json pricing_data\n{not json\n```"))


if __name__ == "__main__":
    unittest.main()
