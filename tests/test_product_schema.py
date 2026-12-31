"""Schema validation for product PROJECT_STATE.yaml and pricing scenario arrays."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from product_tracker import (
    SCHEMA_PATH,
    default_product_state,
    empty_pricing_scenarios,
    load_schema,
    validate_pricing_scenarios,
    validate_product_state,
)

ROOT = Path(__file__).resolve().parents[1]


def sample_scenarios() -> dict:
    return {
        "one_time": [
            {
                "label": "Starter kit",
                "amount": 199,
                "currency": "USD",
                "unit": "license",
                "scope_summary": "One workshop license",
                "credit_or_refund_terms": "30-day refund",
                "features": ["catalog", "checkout"],
            }
        ],
        "recurring": [
            {
                "label": "Pro monthly",
                "amount": 29,
                "currency": "USD",
                "billing_interval": "month",
                "setup_fee": 0,
                "minimum_term_months": 0,
                "features": ["unlimited loans"],
            }
        ],
        "tiered": [
            {
                "label": "Seat bands",
                "billing_model": "volume",
                "billing_interval": "month",
                "currency": "USD",
                "tiers": [
                    {
                        "tier_name": "1-10 seats",
                        "min_qty": 1,
                        "max_qty": 10,
                        "flat_amount": 0,
                        "unit_amount": 12,
                        "unit": "seat",
                        "features": ["shared catalog"],
                    }
                ],
            }
        ],
        "usage_based": [
            {
                "label": "API meter",
                "unit_name": "API call",
                "rate_per_unit": 0.01,
                "currency": "USD",
                "included_units": 1000,
                "base_fee": 10,
                "overage_rate": 0.02,
                "cap_amount": 200,
            }
        ],
        "hybrid": [
            {
                "label": "Setup plus seats",
                "upfront_amount": 500,
                "recurring_amount": 49,
                "billing_interval": "month",
                "usage_unit": "loan",
                "usage_rate": 0.5,
                "currency": "USD",
                "features": ["onboarding"],
            }
        ],
        "freemium_or_trial": [
            {
                "label": "14-day trial",
                "trial_days": 14,
                "free_limits": "1 library, 50 tools",
                "converts_to_amount": 29,
                "billing_interval": "month",
                "currency": "USD",
            }
        ],
        "custom_quote": [
            {
                "label": "Enterprise",
                "starting_at": 999,
                "currency": "USD",
                "pricing_drivers": ["seats", "SLA"],
                "notes": "Sold by annual contract.",
            }
        ],
    }


class SchemaFileTests(unittest.TestCase):
    def test_schema_and_dictionary_exist_and_name_required_sections(self) -> None:
        schema = load_schema()
        self.assertEqual(schema["title"], "Factory Product State Schema")
        product = schema["definitions"]["productState"]
        for field in (
            "schema_version",
            "product_id",
            "slug",
            "name",
            "owner",
            "created_at",
            "updated_at",
            "status",
            "current_track",
            "current_stage",
            "next_gate",
            "blocked_on",
            "github_repo",
            "vikunja_project_id",
            "vikunja_task_id",
            "vikunja_card_url",
            "google_drive_folder_id",
            "prd_path",
            "prd_version",
            "stages",
            "metrics",
            "pricing_scenarios",
            "decisions",
            "open_questions",
            "sync",
        ):
            self.assertIn(field, product["required"])
            self.assertIn(field, product["properties"])
        dictionary = (ROOT / "docs" / "DATA_DICTIONARY.md").read_text(encoding="utf-8")
        self.assertIn("pricing_scenarios", dictionary)
        self.assertIn("one_time", dictionary)
        self.assertIn("custom_quote", dictionary)
        self.assertIn("data/competitor.db", dictionary)
        self.assertTrue(SCHEMA_PATH.is_file())
        loaded = yaml.safe_load(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertIn("pricingDb", loaded["definitions"])


class ProductStateValidationTests(unittest.TestCase):
    def test_default_product_state_matches_the_schema(self) -> None:
        state = default_product_state(slug="tool-library", name="Neighborhood tool library")
        self.assertEqual(validate_product_state(state), [])
        self.assertEqual(state["status"], "in_play")
        self.assertEqual(state["schema_version"], "1.5.0")
        self.assertEqual(state["prd_path"], "docs/PRD.md")
        self.assertIn("02. Market Landscape & Trends", state["stages"])
        self.assertIn("03. Market & Competitor Wide Scan", state["stages"])
        self.assertEqual(state["stages"]["01. Raw Concept & Thesis"]["status"], "not_started")

    def test_missing_required_field_and_bad_status_are_reported(self) -> None:
        state = default_product_state(slug="tool-library", name="Neighborhood tool library")
        del state["product_id"]
        problems = validate_product_state(state)
        self.assertTrue(any("product_id" in item for item in problems))
        state = default_product_state(slug="tool-library", name="Neighborhood tool library")
        state["status"] = "shipping"
        problems = validate_product_state(state)
        self.assertTrue(any("status" in item for item in problems))

    def test_all_seven_pricing_scenario_arrays_validate(self) -> None:
        scenarios = sample_scenarios()
        self.assertEqual(validate_pricing_scenarios(scenarios), [])
        state = default_product_state(slug="tool-library", name="Neighborhood tool library")
        state["pricing_scenarios"] = scenarios
        self.assertEqual(validate_product_state(state), [])

    def test_empty_pricing_arrays_are_valid_and_bad_scenario_is_not(self) -> None:
        self.assertEqual(validate_pricing_scenarios(empty_pricing_scenarios()), [])
        broken = empty_pricing_scenarios()
        broken["recurring"] = [{"label": "Pro"}]
        problems = validate_pricing_scenarios(broken)
        self.assertTrue(problems)
        self.assertTrue(any("amount" in item or "currency" in item for item in problems))

    def test_decision_and_custom_metric_shapes(self) -> None:
        state = default_product_state(slug="tool-library", name="Neighborhood tool library")
        state["decisions"] = [
            {
                "decision_id": "dec-0001",
                "date": "2026-12-31T00:00:00Z",
                "stage": "09. Human Go/No-Go Review Gate",
                "is_gate": True,
                "topic": "Go or no-go",
                "choice": "Go",
                "rationale": "ICP interviews were consistent.",
                "decided_by": "David Austin",
                "quantifiable_impact": "12 interviews completed",
            }
        ]
        state["metrics"]["custom_metrics"] = [
            {
                "name": "waitlist_signups",
                "value": 40,
                "unit": "count",
                "stage": "07. Go-to-Market & Distribution Fit",
                "recorded_at": "2026-12-31T00:00:00Z",
                "source": "landing page",
            }
        ]
        self.assertEqual(validate_product_state(state), [])

    def test_shared_pricing_fields_are_optional_on_every_scenario_type(self) -> None:
        scenarios = sample_scenarios()
        for rows in scenarios.values():
            rows[0]["scenario_id"] = "price-0001"
            rows[0]["billing_unit"] = "flat"
            rows[0]["plan_audience"] = "neighborhood libraries"
            rows[0]["is_estimated"] = False
            rows[0]["features"] = rows[0].get("features") or ["catalog"]
        self.assertEqual(validate_pricing_scenarios(scenarios), [])
        broken = sample_scenarios()
        broken["recurring"][0]["target_segment"] = "smb"
        problems = validate_pricing_scenarios(broken)
        self.assertTrue(any("target_segment" in item for item in problems))


if __name__ == "__main__":
    unittest.main()
