"""Differentiator stage parsing, storage, gate commands, and bucket plan."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from decision_gate import parse_gate_command
from differentiator_stage import parse_differentiator_block
from gatekeeper import TRACKS, stage_key
from migrate_track_a_buckets import plan
from product_tracker import ProductTracker, init_product


WRITEUP = """SUMMARY: Differentiator check drafted.

```json differentiator_data
{
  "differentiators": [{"differentiator_id": "diff-001", "title": "Human review gate", "category": "novel_delivery_or_ux", "impact": "high", "recommendation": "keep", "trend_check": "Growing"}],
  "assumptions": [{"assumption": "Buyers prefer a human review step", "differentiator": "diff-001", "status": "unknown", "evidence": "no study yet", "confidence": "low", "test": "read public reviews"}],
  "analogs": [{"case": "Example case", "differentiator": "diff-001", "result": "paid off", "lesson": "review reduced rework", "source": "https://example.test/case"}],
  "mvp_proposals": [{"mvp_id": "mvp-001", "differentiator": "diff-001", "assumption": "asm-001", "scope": "ten customers", "metric": "six keep the review step", "time": "2 weeks", "cost": "$200", "market": "one city"}]
}
```
"""


class DifferentiatorTests(unittest.TestCase):
    def test_stage_sits_after_the_competitor_scan(self) -> None:
        self.assertEqual(TRACKS["A"][3], "04. Key Differentiator Stress-Test")
        self.assertEqual(stage_key("04. Key Differentiator Stress-Test"), "differentiator")
        self.assertEqual(TRACKS["A"][4], "05. ICP & Pain-Point Validation")

    def test_synonym_keys_fill_report_and_database(self) -> None:
        payload = parse_differentiator_block(WRITEUP)
        self.assertEqual(payload["differentiators"][0]["name"], "Human review gate")
        self.assertEqual(payload["assumptions"][0]["statement"], "Buyers prefer a human review step")
        self.assertEqual(payload["mvp_proposals"][0]["id"], "mvp-001")
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "04. Key Differentiator Stress-Test",
                "succeeded",
                summary="Differentiator check drafted.",
                artifact_text=WRITEUP,
                track="A",
            )
            report = (path / "docs" / "discovery" / "04-key-differentiator-stress-test.md").read_text(encoding="utf-8")
            self.assertIn("Human review gate", report)
            self.assertIn("Buyers prefer a human review step", report)
            self.assertIn("mvp-001", report)
            from competitor_db import PricingDatabase

            db = PricingDatabase(path / "data" / "competitor.db")
            db.init()
            lines = " ".join(db.differentiator_card_lines())
            self.assertIn("Human review gate", lines)
            self.assertIn("mvp-001", lines)
            db.close()

    def test_gate_commands_parse_adopt_and_spawn(self) -> None:
        adopt = parse_gate_command("/gate adopt diff-001 keep the review step")
        self.assertEqual(adopt.action, "adopt")
        self.assertIn("diff-001", adopt.notes)
        spawn = parse_gate_command("/gate spawn-mvp mvp-001 test it in one city")
        self.assertEqual(spawn.action, "spawn-mvp")

    def test_bucket_plan_inserts_the_new_stage(self) -> None:
        lines = plan([{"title": "04. ICP & Pain-Point Validation"}, {"title": "05. Unit Economics & Pricing Stress-Test"}])
        self.assertTrue(any("04. Key Differentiator Stress-Test" in line for line in lines))
        self.assertTrue(any(line.startswith("rename 05. Unit Economics") for line in lines))


if __name__ == "__main__":
    unittest.main()
