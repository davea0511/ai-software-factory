"""Stage renumber migration, landscape ingest, and bucket dry-run plan."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import yaml

from gatekeeper import TRACKS, stage_key
from landscape_stage import parse_landscape_block
from migrate_track_a_buckets import plan
from product_tracker import ProductTracker, ProductTrackerError, init_product, validate_product_state
from stage_executor import StageJob, build_prompt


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
                    **raw["stages"]["05. ICP & Pain-Point Validation"],
                    "status": "succeeded",
                },
                "04. Unit Economics & Pricing Stress-Test": {
                    **raw["stages"]["06. Unit Economics & Pricing Stress-Test"],
                    "status": "succeeded",
                },
            }
            raw["current_stage"] = "04. Unit Economics & Pricing Stress-Test"
            raw["schema_version"] = "1.4.0"
            (path / "PROJECT_STATE.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
            tracker = ProductTracker(path, git_sync=False)
            tracker.migrate()
            state = tracker.load_state()
            self.assertEqual(state["schema_version"], "1.6.0")
            self.assertEqual(state["stages"]["02. Market Landscape & Trends"]["status"], "not_started")
            self.assertEqual(state["stages"]["03. Market & Competitor Wide Scan"]["summary"], "old scan")
            self.assertEqual(state["stages"]["04. Key Differentiator Stress-Test"]["status"], "not_started")
            self.assertEqual(state["stages"]["05. ICP & Pain-Point Validation"]["status"], "succeeded")
            self.assertEqual(state["stages"]["06. Unit Economics & Pricing Stress-Test"]["status"], "succeeded")
            self.assertEqual(state["current_stage"], "06. Unit Economics & Pricing Stress-Test")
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
            self.assertFalse((path / "docs" / "discovery" / "02.-market-landscape-trends.md").exists())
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

    def test_gemini_synonym_keys_fill_the_report_and_database(self) -> None:
        raw = """SUMMARY: Landscape drafted.

```json landscape_data
{
  "players": [{"name": "Cloudflare", "category": "Platform Owner / Edge Supplier", "trend": "Growing", "confidence": "high", "source_url": "https://example.test/cf", "mystery_note": "left over"}],
  "market_size": {
    "tam": {"value_usd": 53500000000, "label": "Global custom software", "method": "top-down", "is_guess": false, "trend": "Growing", "confidence": "high"},
    "sam": {"value_text": "$1.94B", "method": "segment", "trend": "Growing", "confidence": "low"},
    "som": {"value_usd_range": [250000, 1500000], "is_guess": true, "label": "Year 1-2 guess", "method": "funnel", "trend": "Unknown", "confidence": "low"}
  },
  "demand": [{"factor": "Self-Directed B2B Buying Committees", "type": "driver", "trend": "Growing", "evidence": "buyer research", "confidence": "high", "source_url": "https://example.test/demand"}],
  "technologies": [{"title": "GEO", "type": "related", "effect": "help", "trend": "Growing", "evidence": "study", "confidence": "medium", "source_url": "https://example.test/geo"}],
  "dependencies": [{"factor": "EU AI Act Article 50", "category": "regulatory_legal", "trend": "Growing", "impact": "disclosure duty", "mitigation": "label AI output", "confidence": "high", "source_url": "https://example.test/ai-act"}]
}
```
"""
        with self.assertLogs("landscape_stage", level="WARNING") as captured:
            payload = parse_landscape_block(raw)
        self.assertIsNotNone(payload)
        self.assertTrue(any("mystery_note" in line for line in captured.output))
        self.assertEqual(payload["players"][0]["role"], "Platform Owner / Edge Supplier")
        self.assertEqual(payload["market_size"]["tam"]["value"], "$53,500,000,000")
        self.assertEqual(payload["demand"][0]["name"], "Self-Directed B2B Buying Committees")
        self.assertEqual(payload["dependencies"][0]["kind"], "regulatory_legal")
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "02. Market Landscape & Trends",
                "succeeded",
                summary="Landscape drafted.",
                artifact_text=raw,
                track="A",
            )
            report = (path / "docs" / "discovery" / "02-market-landscape-trends.md").read_text(encoding="utf-8")
            self.assertIn("$53,500,000,000", report)
            self.assertIn("Self-Directed B2B Buying Committees", report)
            self.assertIn("EU AI Act Article 50", report)
            self.assertIn("Platform Owner / Edge Supplier", report)
            self.assertFalse((path / "docs" / "discovery" / "02.-market-landscape-trends.md").exists())
            from competitor_db import PricingDatabase

            db = PricingDatabase(path / "data" / "competitor.db")
            db.init()
            names = [row["name"] for row in db.connect().execute("SELECT name FROM market_factors")]
            self.assertIn("TAM", names)
            self.assertIn("Self-Directed B2B Buying Committees", names)
            roles = [row["role"] for row in db.connect().execute("SELECT role FROM value_chain_players")]
            self.assertEqual(roles[0], "Platform Owner / Edge Supplier")
            db.close()

    def test_reparse_uses_saved_output_and_reports_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            with self.assertRaises(ProductTrackerError) as raised:
                tracker.reparse_landscape()
            self.assertIn("was not saved", str(raised.exception))
            stray = path / "docs" / "discovery" / "02.-market-landscape-trends.md"
            stray.write_text(LANDSCAPE, encoding="utf-8")
            canonical = path / "docs" / "discovery" / "02-market-landscape-trends.md"
            canonical.write_text("# old report\n", encoding="utf-8")
            state = tracker.load_state()
            state["current_stage"] = "06. Unit Economics & Pricing Stress-Test"
            tracker.save_state(state)
            tracker.reparse_landscape()
            report = canonical.read_text(encoding="utf-8")
            self.assertIn("tool sharing", report)
            self.assertFalse(stray.exists())
            self.assertEqual(tracker.load_state()["current_stage"], "06. Unit Economics & Pricing Stress-Test")

    def test_migrate_removes_the_stray_landscape_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            discovery = path / "docs" / "discovery"
            (discovery / "02-market-landscape-trends.md").write_text("# canonical\n", encoding="utf-8")
            (discovery / "02.-market-landscape-trends.md").write_text("raw\n", encoding="utf-8")
            tracker = ProductTracker(path, git_sync=False)
            tracker.migrate()
            self.assertFalse((discovery / "02.-market-landscape-trends.md").exists())
            self.assertTrue((discovery / "02-market-landscape-trends.md").exists())
            tracker.migrate()
            self.assertFalse((discovery / "02.-market-landscape-trends.md").exists())

    def test_landscape_prompt_includes_business_context_and_exact_keys(self) -> None:
        prompt = build_prompt(
            StageJob(1, "IDEA-1", "Neighborhood tool library", "", "A", "02. Market Landscape & Trends"),
            [],
        )
        self.assertIn('"value"', prompt)
        self.assertIn('"role"', prompt)
        self.assertIn('"name"', prompt)
        self.assertIn("Do not rename them", prompt)
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            (path / "docs" / "PRD.md").write_text("# Tool library\n\n## Problem\nNeighbors cannot borrow tools.\n", encoding="utf-8")
            (path / "docs" / "discovery" / "01.-raw-concept-thesis.md").write_text(
                "Thesis: a neighborhood tool library for renters.\n",
                encoding="utf-8",
            )
            tracker = ProductTracker(path, git_sync=False)
            state = tracker.load_state()
            state["description"] = "A shared tool library for one neighborhood."
            state["analysis_focus"] = "Focus on the lending business, not the website."
            state["stages"]["01. Raw Concept & Thesis"]["summary"] = "Renters need shared tools."
            state["stages"]["01. Raw Concept & Thesis"]["artifact_path"] = "docs/discovery/01.-raw-concept-thesis.md"
            tracker.save_state(state)
            from landscape_stage import landscape_business_context

            context = landscape_business_context(tracker)
            self.assertTrue(context.startswith("Analysis focus:"))
            self.assertIn("shared tool library", context)
            self.assertIn("Renters need shared tools.", context)
            self.assertIn("neighborhood tool library for renters", context)
            self.assertIn("Neighbors cannot borrow tools.", context)

    def test_backfill_posts_the_card_summary_without_moving_the_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(
                slug="tool-library",
                name="Neighborhood tool library",
                repos_dir=tmp,
                vikunja_task_id=10,
                git_sync=False,
            )
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "02. Market Landscape & Trends",
                "succeeded",
                summary="Landscape drafted.",
                artifact_text=LANDSCAPE,
                track="A",
            )
            state = tracker.load_state()
            state["current_stage"] = "06. Unit Economics & Pricing Stress-Test"
            tracker.save_state(state)
            posted: list[tuple[int, str]] = []

            class FakeClient:
                enabled = True

                def __init__(self, *_args, **_kwargs):
                    pass

                def add_comment(self, task_id: int, comment: str) -> bool:
                    posted.append((task_id, comment))
                    return True

            import os
            from unittest.mock import patch

            os.environ["VIKUNJA_API_URL"] = "https://vikunja.test"
            os.environ["VIKUNJA_API_TOKEN"] = "token"
            try:
                with patch("gatekeeper.VikunjaClient", FakeClient):
                    tracker.backfill_landscape()
            finally:
                os.environ.pop("VIKUNJA_API_URL", None)
                os.environ.pop("VIKUNJA_API_TOKEN", None)
            self.assertEqual(posted[0][0], 10)
            self.assertIn("Market landscape summary", posted[0][1])
            self.assertIn("tool sharing", posted[0][1])
            self.assertEqual(tracker.load_state()["current_stage"], "06. Unit Economics & Pricing Stress-Test")

    def test_bucket_plan_is_idempotent(self) -> None:
        old = [{"title": "02. Market & Competitor Wide Scan"}]
        self.assertTrue(any(line.startswith("rename") for line in plan(old)))
        new = [{"title": "02. Market Landscape & Trends"}, {"title": "03. Market & Competitor Wide Scan"}]
        self.assertTrue(any("already renamed" in line for line in plan(new)))


if __name__ == "__main__":
    unittest.main()
