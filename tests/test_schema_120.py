"""Schema 1.2.0 migration, competitor tiers, feature prevalence, and scan history."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import yaml

from competitor_db import PricingDatabase
from product_tracker import ProductTracker, init_product, migrate_product_state, validate_product_state


def _competitor(name: str, tier: str, price: float) -> dict:
    return {
        "name": name,
        "website_url": f"https://{name.lower()}.test",
        "segment_group": "smb",
        "executive_summary": f"{name} summary",
        "product_summary": f"{name} product",
        "value_proposition": "easy",
        "estimated_market_cap": "10 million USD",
        "target_customer": "libraries",
        "size_rank": 1,
        "competitor_tier": tier,
        "tier_basis": "test",
        "source_url": f"https://{name.lower()}.test/pricing",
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


class MigrationTests(unittest.TestCase):
    def test_old_status_and_gate_ids_migrate_without_losing_the_reason(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="leanative-com", name="Leanative", repos_dir=tmp, git_sync=False)
            raw = yaml.safe_load((path / "PROJECT_STATE.yaml").read_text(encoding="utf-8"))
            raw["schema_version"] = "1.1.0"
            raw["status"] = "pending"
            raw["decisions"] = [
                {
                    "decision_id": "gate-0005",
                    "date": "2026-12-31T00:00:00Z",
                    "stage": "02. Market & Competitor Wide Scan",
                    "is_gate": True,
                    "topic": "Decision gate: terminate",
                    "choice": "terminate",
                    "rationale": "no demand",
                    "decided_by": "dave",
                    "quantifiable_impact": "",
                    "decision": "terminate",
                    "decided_at": "2026-12-31T00:00:00Z",
                    "approved_changes": "",
                }
            ]
            (path / "PROJECT_STATE.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["status"], "on_hold")
            self.assertEqual(state["schema_version"], "1.4.0")
            self.assertEqual(state["decisions"][0]["decision_id"], "dec-0001")
            self.assertEqual(state["decisions"][0]["choice"], "kill")
            self.assertEqual(state["decisions"][0]["reason"]["reason_text"], "no demand")
            self.assertEqual(validate_product_state(state), [])

    def test_legacy_pricing_db_keeps_rows_and_gains_new_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "competitor.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE competitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    website_url TEXT NOT NULL DEFAULT '',
                    segment_group TEXT NOT NULL DEFAULT '',
                    executive_summary TEXT NOT NULL DEFAULT '',
                    product_summary TEXT NOT NULL DEFAULT '',
                    value_proposition TEXT NOT NULL DEFAULT '',
                    estimated_market_cap TEXT NOT NULL DEFAULT '',
                    target_customer TEXT NOT NULL DEFAULT '',
                    is_top_3_largest INTEGER NOT NULL DEFAULT 0,
                    size_rank INTEGER,
                    source_url TEXT NOT NULL DEFAULT '',
                    scraped_at TEXT NOT NULL
                );
                CREATE TABLE pricing_scenarios (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    competitor_id INTEGER NOT NULL,
                    scenario_type TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    normalized_amount_usd REAL,
                    billing_interval TEXT,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    scenario_json TEXT NOT NULL DEFAULT '{}',
                    source_url TEXT NOT NULL DEFAULT '',
                    scraped_at TEXT NOT NULL
                );
                CREATE TABLE analysis_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_at TEXT NOT NULL,
                    total_competitors INTEGER NOT NULL,
                    segmented INTEGER NOT NULL DEFAULT 0,
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );
                INSERT INTO competitors (name, scraped_at, estimated_market_cap)
                VALUES ('Alpha', '2026-12-31T00:00:00Z', '50 million');
                INSERT INTO pricing_scenarios (competitor_id, scenario_type, label, normalized_amount_usd, currency, scraped_at)
                VALUES (1, 'recurring', 'Pro', 29, 'USD', '2026-12-31T00:00:00Z');
                """
            )
            conn.commit()
            conn.close()
            db = PricingDatabase(db_path)
            db.init()
            rows = db.list_competitors()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["name"], "Alpha")
            self.assertIsNotNone(rows[0]["scan_id"])
            self.assertEqual(len(db.list_scenarios()), 1)
            db.close()


class ScanAndFeatureTests(unittest.TestCase):
    def test_rerun_keeps_the_previous_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            first = db.ingest_pricing_data({"competitors": [_competitor("Alpha", "large_well_known", 20)]})
            second = db.ingest_pricing_data({"competitors": [_competitor("Bravo", "smaller", 40)]})
            self.assertNotEqual(first["scan_id"], second["scan_id"])
            names = [row["name"] for row in db.list_competitors()]
            self.assertEqual(names, ["Bravo"])
            total = db.connect().execute("SELECT COUNT(*) FROM competitors").fetchone()[0]
            self.assertEqual(total, 2)
            db.close()

    def test_partial_coverage_counts_and_noteworthy_starts_at_30(self) -> None:
        competitors = [_competitor(name, "smaller", 10 + index) for index, name in enumerate(["A", "B", "C", "D"])]
        payload = {
            "competitors": competitors,
            "features": [
                {"feature_key": "booking", "name": "Online booking"},
                {"feature_key": "reviews", "name": "Reviews"},
            ],
            "plan_features": [
                {"competitor": "A", "feature_key": "booking", "coverage": "partial", "owner": "competitor"},
                {"competitor": "B", "feature_key": "booking", "coverage": "full", "owner": "competitor"},
                {"competitor": "C", "feature_key": "booking", "coverage": "none", "owner": "competitor"},
                {"competitor": "D", "feature_key": "booking", "coverage": "unknown", "owner": "competitor"},
                {"competitor": "A", "feature_key": "reviews", "coverage": "none", "owner": "competitor"},
                {"competitor": "B", "feature_key": "reviews", "coverage": "none", "owner": "competitor"},
                {"competitor": "C", "feature_key": "reviews", "coverage": "none", "owner": "competitor"},
                {"feature_key": "booking", "coverage": "none", "owner": "ours"},
                {"feature_key": "reviews", "coverage": "full", "owner": "ours"},
            ],
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            features = {row["feature_key"]: row for row in db.list_features()}
            booking = features["booking"]
            self.assertEqual(booking["competitors_assessed"], 3)
            self.assertEqual(booking["competitors_with_feature"], 2)
            self.assertAlmostEqual(booking["prevalence_pct"], 66.67, places=1)
            self.assertEqual(booking["noteworthy"], 1)
            reviews = features["reviews"]
            self.assertEqual(reviews["noteworthy"], 0)
            summary = db.feature_summary()
            self.assertIn("Online booking", summary["our_offer_unmatched_noteworthy"])
            report = db.render_markdown_report()
            self.assertIn("Noteworthy and widespread features", report)
            self.assertIn("Competitor feature matrix", report)
            self.assertIn("(x)", report)
            self.assertIn("Online booking", report)
            self.assertIn("Review whether to match, differentiate, or avoid.", report)
            self.assertNotIn("must", report.casefold())
            lines = " ".join(db.card_summary_lines())
            self.assertIn("Noteworthy (30%+):", lines)
            self.assertIn("Online booking: 67%", lines)
            self.assertIn("Review whether to match, differentiate, or avoid.", lines)
            self.assertNotIn("Our plan is missing", lines)
            db.close()

    def test_exactly_30_percent_is_noteworthy(self) -> None:
        competitors = [_competitor(f"C{index}", "smaller", 10) for index in range(10)]
        plan_features = []
        for index in range(10):
            plan_features.append(
                {
                    "competitor": f"C{index}",
                    "feature_key": "chat",
                    "coverage": "full" if index < 3 else "none",
                    "owner": "competitor",
                }
            )
        payload = {
            "competitors": competitors,
            "features": [{"feature_key": "chat", "name": "Chat"}],
            "plan_features": plan_features,
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            db.ingest_pricing_data(payload)
            chat = db.list_features()[0]
            self.assertAlmostEqual(chat["prevalence_pct"], 30.0)
            self.assertEqual(chat["noteworthy"], 1)
            self.assertEqual(chat["commonality_class"], "noteworthy")
            db.close()

    def test_caps_drop_extra_competitors_and_report_tier_counts(self) -> None:
        competitors = [_competitor(f"L{index}", "large_well_known", 20) for index in range(3)]
        competitors += [_competitor(f"S{index}", "smaller", 15) for index in range(3)]
        with tempfile.TemporaryDirectory() as tmp:
            db = PricingDatabase(Path(tmp) / "competitor.db")
            db.init()
            import os

            os.environ["COMPETITOR_LARGE_CAP"] = "2"
            os.environ["COMPETITOR_SMALL_CAP"] = "1"
            try:
                counts = db.ingest_pricing_data({"competitors": competitors})
            finally:
                os.environ.pop("COMPETITOR_LARGE_CAP", None)
                os.environ.pop("COMPETITOR_SMALL_CAP", None)
            self.assertEqual(counts["large_well_known"], 2)
            self.assertEqual(counts["smaller"], 1)
            self.assertEqual(counts["dropped"], 3)
            self.assertEqual(counts["competitors"], 3)
            db.close()


class CompetitorRenameTests(unittest.TestCase):
    def test_migrate_renames_pricing_db_with_git_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="leanative-com", name="Leanative", repos_dir=tmp, git_sync=False)
            current = path / "data" / "competitor.db"
            legacy = path / "data" / "pricing.db"
            if current.exists():
                current.rename(legacy)
            self.assertTrue(legacy.is_file())
            tracker = ProductTracker(path, git_sync=False)
            tracker.migrate()
            self.assertTrue((path / "data" / "competitor.db").is_file())
            self.assertFalse((path / "data" / "pricing.db").exists())
            state = tracker.load_state()
            self.assertEqual(state["schema_version"], "1.4.0")
            self.assertIn("noteworthy_features", state["feature_summary"])
            self.assertNotIn("requisite_features", state["feature_summary"])
            tracker.migrate()
            self.assertTrue((path / "data" / "competitor.db").is_file())
            self.assertFalse((path / "data" / "pricing.db").exists())


class StageOutputTests(unittest.TestCase):
    def test_stage_outputs_block_lands_in_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "01. Raw Concept & Thesis",
                "succeeded",
                summary="Thesis drafted.",
                artifact_text=(
                    "SUMMARY: Thesis drafted.\n\n"
                    "```json stage_outputs\n"
                    '{"metrics": [{"name": "waitlist", "value": 12, "unit": "count", "source": "notes", "confidence": "medium"}],'
                    ' "decisions": [], "open_questions": ["Who pays?"]}\n'
                    "```\n"
                ),
                track="A",
            )
            state = tracker.load_state()
            self.assertEqual(state["metrics"]["custom_metrics"][-1]["name"], "waitlist")
            self.assertEqual(state["metrics"]["custom_metrics"][-1]["confidence"], "medium")
            self.assertEqual(state["open_questions"][-1]["question"], "Who pays?")
            self.assertEqual(validate_product_state(state), [])


if __name__ == "__main__":
    unittest.main()
