"""Feature trend lookup, card summary grouping, and the competitor matrix."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from competitor_db import PricingDatabase
from feature_trends import analyze_feature_trends


def _payload() -> dict:
    competitors = []
    for index, name in enumerate(["Alpha", "Bravo", "Charlie"]):
        competitors.append(
            {
                "name": name,
                "website_url": f"https://{name.lower()}.test",
                "segment_group": "smb",
                "executive_summary": name,
                "product_summary": name,
                "value_proposition": name,
                "estimated_market_cap": "10 million",
                "target_customer": "libraries",
                "size_rank": index + 1,
                "competitor_tier": "smaller",
                "source_url": f"https://{name.lower()}.test/pricing",
                "pricing_scenarios": [],
            }
        )
    return {
        "competitors": competitors,
        "features": [
            {"feature_key": "booking", "name": "Online booking", "description": "Book a tool online."},
            {"feature_key": "reviews", "name": "Reviews", "description": "Member reviews."},
        ],
        "plan_features": [
            {"competitor": "Alpha", "feature_key": "booking", "coverage": "full", "owner": "competitor"},
            {"competitor": "Bravo", "feature_key": "booking", "coverage": "partial", "owner": "competitor"},
            {"competitor": "Charlie", "feature_key": "booking", "coverage": "none", "owner": "competitor"},
            {"competitor": "Alpha", "feature_key": "reviews", "coverage": "full", "owner": "competitor"},
            {"competitor": "Bravo", "feature_key": "reviews", "coverage": "full", "owner": "competitor"},
            {"competitor": "Charlie", "feature_key": "reviews", "coverage": "full", "owner": "competitor"},
        ],
    }


class FakeGemini:
    configured = True

    def generate(self, prompt: str, *, web_search: bool = False):
        from stage_executor import GeminiResult

        return GeminiResult(
            True,
            '{"trend": "Growing", "evidence": "Recent pages mention the feature more often."}',
            "",
            "gemini-4-hydrogen",
        )


class TrendTests(unittest.TestCase):
    def test_card_groups_and_sorts_features_and_matrix_marks_partial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(_payload())
            lines = db.card_summary_lines()
            text = "\n".join(lines)
            self.assertIn("Widespread (80%+):", text)
            self.assertIn("Reviews: 100%", text)
            self.assertIn("Noteworthy (30%+):", text)
            self.assertIn("Online booking: 67%", text)
            self.assertLess(text.index("Widespread"), text.index("Noteworthy"))
            report = db.render_markdown_report()
            self.assertIn("| Feature | Description | Commonality % | Tier | Trend | Trend evidence |", report)
            self.assertIn("| Alpha | small |", report)
            self.assertIn("(x)", report)
            self.assertIn("| Commonality % |", report)
            db.close()

    def test_trend_lookup_uses_mocks_and_reuses_a_cached_result(self) -> None:
        calls: list[str] = []

        def fetch(url: str, timeout: float) -> str:
            calls.append(url)
            if "cdx/search" in url:
                stamp = "20240101000000" if "from=2024" in url or "from=2023" in url else "20260101000000"
                return json.dumps(
                    [
                        ["timestamp", "original", "statuscode"],
                        [stamp, "https://alpha.test/pricing", "200"],
                    ]
                )
            if "2024" in url or "2023" in url:
                return "pricing page without the feature"
            return "Online booking is available"

        previous = os.environ.get("FEATURE_TREND_LOOKUP")
        os.environ["FEATURE_TREND_LOOKUP"] = "true"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db = PricingDatabase(Path(tmp) / "competitor.db")
                db.init()
                db.ingest_pricing_data(_payload())
                first = analyze_feature_trends(
                    db,
                    gemini=FakeGemini(),
                    fetch=fetch,
                    trends_fetch=lambda name: "Google Trends skipped in test.",
                )
                self.assertGreaterEqual(first["checked"], 1)
                booking = next(row for row in db.list_features() if row["feature_key"] == "booking")
                self.assertEqual(booking["trend"], "Growing")
                self.assertIn("Recent pages", booking["trend_evidence"])
                self.assertTrue(calls)
                call_count = len(calls)
                db.ingest_pricing_data(_payload())
                second = analyze_feature_trends(
                    db,
                    gemini=FakeGemini(),
                    fetch=fetch,
                    trends_fetch=lambda name: "Google Trends skipped in test.",
                )
                self.assertGreaterEqual(second["cached"], 1)
                self.assertEqual(len(calls), call_count)
                db.close()
        finally:
            if previous is None:
                os.environ["FEATURE_TREND_LOOKUP"] = "false"
            else:
                os.environ["FEATURE_TREND_LOOKUP"] = previous


if __name__ == "__main__":
    unittest.main()
