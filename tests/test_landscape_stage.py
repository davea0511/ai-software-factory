"""Stage renumber migration, landscape ingest, and bucket dry-run plan."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from gatekeeper import TRACKS, stage_key
from migrate_track_a_buckets import plan
from product_tracker import ProductTracker, init_product, validate_product_state


LANDSCAPE = """SUMMARY: Landscape drafted.

```json landscape_data
{
  "players": [{"name": "Parts Co", "role": "supplier", "classification": "supplier", "trend": "Stable", "confidence": "medium", "source_url": "https://parts.test"}],
  "market_size": {
    "tam": {"value": "$1B", "method": "top-down", "sources": "industry report", "trend": "Growing", "confidence": "medium"},
    "sam": {"value": "$100M", "method": "segment", "sources": "industry report", "trend": "Growing", "confidence": "low"},
    "som": {"value": "$5M", "method": "share", "sources": "plan", "trend": "Unknown", "confidence": "low", "guess": "early"}
  },
  "demand": [{"name": "tool sharing", "kind": "driver", "trend": "Growing", "evidence": "search interest", "confidence": "medium", "source_url": "https://example.test"}],
  "technologies": [{"name": "lockers", "kind": "related", "effect": "help", "trend": "Growing", "evidence": "vendor pages", "confidence": "medium", "source_url": "https://example.test"}],
  "dependencies": [{"name": "city permits", "kind": "regulatory", "trend": "Stable", "impact": "delay launch", "mitigation": "apply early", "confidence": "high", "source_url": "https://example.test"}]
}
```
"""


class LandscapeTests(unittest.TestCase):
    def test_stage_keys_ignore_the_number_prefix(self) -> None:
        self.assertEqual(stage_key("02. Market Landscape & Trends"), "market_landscape")
        self.assertEqual(stage_key("03. Market & Competitor Wide Scan"), "competitor_scan")
        self.assertEqual(TRACKS["A"][1], "02. Market Landscape & Trends")

    def test_migrate_remaps_old_titles_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="leanative-com", name="Leanative", repos_dir=tmp, git_sync=False)
            raw = yaml.safe_load((path / "PROJECT_STATE.yaml").read_text(encoding="utf-8"))
            raw["stages"] = {
                "01. Raw Concept & Thesis": raw["stages"]["01. Raw Concept & Thesis"],
                "02. Market & Competitor Wide Scan": {
                    **raw["stages"]["03. Market & Competitor Wide Scan"],
                    "status": "succeeded",
                    "summary": "old scan",
                },
                "03. ICP & Pain-Point Validation": {
                    **raw["stages"]["04. ICP & Pain-Point Validation"],
                    "status": "succeeded",
                },
                "04. Unit Economics & Pricing Stress-Test": {
                    **raw["stages"]["05. Unit Economics & Pricing Stress-Test"],
                    "status": "succeeded",
                },
            }
            raw["current_stage"] = "04. Unit Economics & Pricing Stress-Test"
            raw["schema_version"] = "1.4.0"
            (path / "PROJECT_STATE.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
            tracker = ProductTracker(path, git_sync=False)
            tracker.migrate()
            state = tracker.load_state()
            self.assertEqual(state["schema_version"], "1.5.0")
            self.assertEqual(state["stages"]["02. Market Landscape & Trends"]["status"], "not_started")
            self.assertEqual(state["stages"]["03. Market & Competitor Wide Scan"]["summary"], "old scan")
            self.assertEqual(state["stages"]["05. Unit Economics & Pricing Stress-Test"]["status"], "succeeded")
            self.assertEqual(state["current_stage"], "05. Unit Economics & Pricing Stress-Test")
            self.assertNotIn("02. Market & Competitor Wide Scan", state["stages"])
            tracker.migrate()
            again = tracker.load_state()
            self.assertEqual(again["stages"]["03. Market & Competitor Wide Scan"]["summary"], "old scan")
            self.assertEqual(validate_product_state(again), [])

    def test_landscape_writeup_stores_factors_and_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "02. Market Landscape & Trends",
                "succeeded",
                summary="Landscape drafted.",
                artifact_text=LANDSCAPE,
                track="A",
            )
            report = (path / "docs" / "discovery" / "02-market-landscape-trends.md").read_text(encoding="utf-8")
            self.assertIn("## Market size", report)
            self.assertIn("TAM", report)
            self.assertIn("city permits", report)
            from competitor_db import PricingDatabase

            db = PricingDatabase(path / "data" / "competitor.db")
            db.init()
            lines = " ".join(db.landscape_card_lines())
            self.assertIn("TAM", lines)
            self.assertIn("tool sharing", lines)
            self.assertIn("city permits", lines)
            players = list(db.connect().execute("SELECT name FROM value_chain_players"))
            self.assertEqual(players[0]["name"], "Parts Co")
            db.close()

    def test_bucket_plan_is_idempotent(self) -> None:
        old = [{"title": "02. Market & Competitor Wide Scan"}]
        self.assertTrue(any(line.startswith("rename") for line in plan(old)))
        new = [{"title": "02. Market Landscape & Trends"}, {"title": "03. Market & Competitor Wide Scan"}]
        self.assertTrue(any("already renamed" in line for line in plan(new)))


if __name__ == "__main__":
    unittest.main()
