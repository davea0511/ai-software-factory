"""Product tracker init, logging, STATUS.md, Git commits, and push resilience."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from gatekeeper import Settings
from product_tracker import (
    ProductTracker,
    init_product,
    load_factory_env,
    main,
    maybe_track_stage_event,
    tracking_configured,
    validate_product_state,
)
from stage_executor import StageJob, build_prompt
from tests.support import git_stdout, git_subjects, temporary_env


PRICING_WRITEUP = """# IDEA-0011 — 02. Market & Competitor Wide Scan

SUMMARY: Scan complete.

```json pricing_data
{
  "competitors": [
    {
      "name": "Alpha",
      "website_url": "https://alpha.test",
      "segment_group": "smb",
      "executive_summary": "Alpha sells catalog software.",
      "product_summary": "Alpha catalog",
      "value_proposition": "Fast setup",
      "estimated_market_cap": "50 million USD",
      "target_customer": "small libraries",
      "size_rank": 1,
      "is_top_3_largest": true,
      "source_url": "https://alpha.test/pricing",
      "pricing_scenarios": [
        {
          "scenario_type": "recurring",
          "label": "Pro",
          "normalized_amount_usd": 29,
          "billing_interval": "month",
          "currency": "USD",
          "scenario": {
            "label": "Pro",
            "amount": 29,
            "currency": "USD",
            "billing_interval": "month",
            "setup_fee": 0,
            "minimum_term_months": 0,
            "features": ["catalog"]
          }
        }
      ]
    }
  ]
}
```
"""


class ProductInitTests(unittest.TestCase):
    def test_init_creates_the_six_expected_files_and_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(
                slug="tool-library",
                name="Neighborhood tool library",
                repos_dir=tmp,
                vikunja_project_id=3,
                vikunja_task_id=11,
                git_sync=False,
            )
            self.assertTrue((path / "PROJECT_STATE.yaml").is_file())
            self.assertTrue((path / "ACTIVITY_LOG.md").is_file())
            self.assertTrue((path / "STATUS.md").is_file())
            self.assertTrue((path / "docs" / "PRD.md").is_file())
            self.assertTrue((path / "docs" / "discovery" / ".gitkeep").is_file())
            self.assertTrue((path / "data" / "competitor.db").is_file())
            tracker = ProductTracker(path, git_sync=False)
            state = tracker.load_state()
            self.assertEqual(validate_product_state(state), [])
            self.assertEqual(state["vikunja_task_id"], 11)
            self.assertIn("created product tool-library", (path / "ACTIVITY_LOG.md").read_text(encoding="utf-8"))
            self.assertIn("Neighborhood tool library", (path / "STATUS.md").read_text(encoding="utf-8"))
            self.assertTrue((path / ".git").exists())
            self.assertTrue(git_subjects(path))

    def test_record_action_appends_log_and_regenerates_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_action("prd_updated", "rewrote the problem statement")
            log = (path / "ACTIVITY_LOG.md").read_text(encoding="utf-8")
            self.assertIn("prd_updated", log)
            self.assertIn("rewrote the problem statement", log)
            status = (path / "STATUS.md").read_text(encoding="utf-8")
            self.assertIn("Current stage:", status)
            self.assertGreaterEqual(len(git_subjects(path)), 2)

    def test_record_stage_and_decision_update_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "02. Market & Competitor Wide Scan",
                "succeeded",
                summary="Scan complete.",
                artifact_text=PRICING_WRITEUP,
                track="A",
                source_count=2,
            )
            state = tracker.load_state()
            entry = state["stages"]["02. Market & Competitor Wide Scan"]
            self.assertEqual(entry["status"], "succeeded")
            self.assertEqual(entry["summary"], "Scan complete.")
            self.assertTrue((path / "docs" / "discovery" / "02.-market-&-competitor-wide-scan.md").is_file() or any(
                item.name.endswith(".md") for item in (path / "docs" / "discovery").iterdir()
            ))
            self.assertTrue((path / "docs" / "discovery" / "02-competitive-pricing.md").is_file())
            tracker.record_decision(
                topic="Price band",
                choice="Stay under $40",
                rationale="SMB median is near $29.",
                decided_by="David Austin",
                stage="04. Unit Economics & Pricing Stress-Test",
                quantifiable_impact="target price 29 USD",
            )
            state = tracker.load_state()
            self.assertEqual(state["decisions"][0]["decision_id"], "dec-0001")
            self.assertIn("Stay under $40", (path / "STATUS.md").read_text(encoding="utf-8"))


class GitSyncTests(unittest.TestCase):
    def test_local_commit_happens_when_sync_is_off_and_pending_push_is_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertTrue(state["sync"]["pending_push"])
            self.assertIsNone(state["sync"]["last_commit_sha"])
            subjects = git_subjects(path)
            self.assertEqual(len(subjects), 1)
            self.assertTrue(subjects[0].startswith("product:"))

    def test_push_failure_sets_pending_push_and_does_not_raise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            subprocess.run(
                ["git", "remote", "add", "origin", str(Path(tmp) / "missing-remote.git")],
                cwd=path,
                check=True,
                capture_output=True,
                text=True,
            )
            tracker = ProductTracker(path, git_sync=True)
            state = tracker.record_action("retry_push", "github is down")
            self.assertTrue(state["sync"]["pending_push"])
            self.assertTrue((path / "PROJECT_STATE.yaml").is_file())
            self.assertIn("retry_push", (path / "ACTIVITY_LOG.md").read_text(encoding="utf-8"))

    def test_cli_init_and_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_env = str(Path(tmp) / "missing.env")
            code = main(
                [
                    "--env-file",
                    missing_env,
                    "--repos-dir",
                    tmp,
                    "init",
                    "--slug",
                    "cli-product",
                    "--name",
                    "CLI Product",
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue((Path(tmp) / "cli-product" / "PROJECT_STATE.yaml").is_file())
            code = main(["--env-file", missing_env, "--repos-dir", tmp, "record-action", "--slug", "cli-product", "--action", "note", "--detail", "ok"])
            self.assertEqual(code, 0)
            code = main(["--env-file", missing_env, "--repos-dir", tmp, "sync", "--slug", "cli-product"])
            self.assertEqual(code, 0)


class TrackerWiringTests(unittest.TestCase):
    def test_tracking_stays_off_without_repo_settings(self) -> None:
        with temporary_env(PRODUCT_REPOS_DIR=None, PRODUCT_REPO_MAP=None):
            self.assertFalse(tracking_configured())
            settings = Settings()
            self.assertEqual(settings.product_repos_dir, "")
            self.assertFalse(settings.product_git_sync)
            maybe_track_stage_event(
                task_id=11,
                identifier="IDEA-0011",
                title="Neighborhood tool library",
                track="A",
                stage="02. Market & Competitor Wide Scan",
                status="succeeded",
                settings=settings,
            )

    def test_stage_event_creates_product_repo_when_repos_dir_is_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(product_repos_dir=tmp, product_git_sync=False)
            maybe_track_stage_event(
                task_id=11,
                identifier="IDEA-0011",
                title="Neighborhood tool library",
                track="A",
                stage="02. Market & Competitor Wide Scan",
                status="succeeded",
                summary="Scan complete.",
                artifact_text=PRICING_WRITEUP,
                source_count=1,
                settings=settings,
            )
            repo = Path(tmp) / "idea-0011"
            self.assertTrue((repo / "PROJECT_STATE.yaml").is_file())
            self.assertTrue((repo / "data" / "competitor.db").is_file())
            self.assertTrue((repo / "docs" / "discovery" / "02-competitive-pricing.md").is_file())

    def test_stage_02_prompt_asks_for_n_stats_featured_competitors_and_pricing_data(self) -> None:
        prompt = build_prompt(
            StageJob(1, "IDEA-1", "Neighborhood tool library", "", "A", "02. Market & Competitor Wide Scan"),
            [],
        )
        self.assertIn("Scan the market and competitors", prompt)
        self.assertIn("competitors analyzed as N", prompt)
        self.assertIn("low, high, mean, and median", prompt)
        self.assertIn("3 largest companies", prompt)
        self.assertIn("highest-priced competitor", prompt)
        self.assertIn("lowest-priced competitor", prompt)
        self.assertIn("estimated market cap", prompt)
        self.assertIn("estimated revenue", prompt)
        self.assertIn("employee count", prompt)
        self.assertIn("size unknown", prompt)
        self.assertIn("Never mix one-time", prompt)
        self.assertIn("pricing_data", prompt)
        self.assertIn("```json pricing_data", prompt)
        prd = build_prompt(
            StageJob(2, "FEAT-2", "Health check", "", "B", "02. Modular PRD Drafting"),
            [],
        )
        self.assertNotIn("```json pricing_data", prd)


class TrackerBugfixTests(unittest.TestCase):
    def test_cli_loads_env_file_without_overriding_existing_vars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "factory.env"
            env_file.write_text(
                "PRODUCT_REPOS_DIR=" + tmp + "\nPRODUCT_GIT_SYNC=true\nKEEP_ME=from-file\n",
                encoding="utf-8",
            )
            with temporary_env(PRODUCT_REPOS_DIR=None, PRODUCT_GIT_SYNC=None, KEEP_ME="already-set"):
                loaded = load_factory_env(env_file)
                self.assertEqual(loaded, env_file)
                self.assertEqual(__import__("os").environ["PRODUCT_REPOS_DIR"], tmp)
                self.assertEqual(__import__("os").environ["PRODUCT_GIT_SYNC"], "true")
                self.assertEqual(__import__("os").environ["KEEP_ME"], "already-set")
                code = main(
                    [
                        "--env-file",
                        str(env_file),
                        "init",
                        "--slug",
                        "env-product",
                        "--name",
                        "Env Product",
                    ]
                )
                self.assertEqual(code, 0)
                self.assertTrue((Path(tmp) / "env-product" / "PROJECT_STATE.yaml").is_file())

    def test_successful_push_leaves_head_equal_to_origin_and_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            remote = Path(tmp) / "remote.git"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True, text=True)
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=path, check=True, capture_output=True, text=True)
            tracker = ProductTracker(path, git_sync=True)
            state = tracker.record_action("note", "ready to push")
            self.assertFalse(state["sync"]["pending_push"])
            self.assertTrue(state["sync"]["last_synced_at"])
            local = git_stdout(path, "rev-parse", "HEAD")
            remote_head = git_stdout(path, "rev-parse", "origin/main")
            self.assertEqual(local, remote_head)
            status = subprocess.run(["git", "status", "--porcelain"], cwd=path, check=True, capture_output=True, text=True)
            self.assertEqual(status.stdout.strip(), "")
            self.assertEqual(state["sync"]["last_commit_sha"], git_stdout(path, "rev-parse", "HEAD~1"))
            self.assertNotEqual(state["sync"]["last_commit_sha"], local)

    def test_one_commit_per_action_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            before = len(git_subjects(path))
            tracker.record_action("prd_updated", "rewrote the problem statement")
            self.assertEqual(len(git_subjects(path)), before + 1)
            artifacts = Path(tmp) / "artifacts"
            artifacts.mkdir()
            (artifacts / "02.md").write_text(PRICING_WRITEUP, encoding="utf-8")
            from product_tracker import backfill_product

            backfill_product(slug="tool-library", artifacts_dir=artifacts, identifier="IDEA-0011", repos_dir=tmp, git_sync=False)
            self.assertEqual(len(git_subjects(path)), before + 2)

    def test_repeated_stage_reruns_are_both_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.record_stage(
                "02. Market & Competitor Wide Scan",
                "succeeded",
                summary="Scan complete.",
                artifact_text=PRICING_WRITEUP,
                track="A",
                event_key="stage-run:11:succeeded",
            )
            tracker.record_stage(
                "02. Market & Competitor Wide Scan",
                "succeeded",
                summary="Scan complete.",
                artifact_text=PRICING_WRITEUP,
                track="A",
                event_key="stage-run:12:succeeded",
            )
            log = (path / "ACTIVITY_LOG.md").read_text(encoding="utf-8")
            self.assertEqual(log.count("02. Market & Competitor Wide Scan succeeded"), 2)
            self.assertEqual(log.count("ingested 1 competitors and 1 scenarios"), 2)

    def test_retried_identical_event_key_is_logged_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = init_product(slug="tool-library", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            tracker = ProductTracker(path, git_sync=False)
            tracker.append_activity("stage", "02. Market & Competitor Wide Scan succeeded", event_key="stage-run:11:succeeded")
            tracker.append_activity("stage", "02. Market & Competitor Wide Scan succeeded", event_key="stage-run:11:succeeded")
            tracker.ingest_stage_pricing(PRICING_WRITEUP, event_key="stage-run:11:succeeded")
            tracker.ingest_stage_pricing(PRICING_WRITEUP, event_key="stage-run:11:succeeded")
            tracker.append_activity("note", "no key")
            tracker.append_activity("note", "no key")
            log = (path / "ACTIVITY_LOG.md").read_text(encoding="utf-8")
            self.assertEqual(log.count("key=stage-run:11:succeeded"), 1)
            self.assertEqual(log.count("ingested 1 competitors and 1 scenarios"), 1)
            self.assertEqual(log.count("| note | no key"), 2)


if __name__ == "__main__":
    unittest.main()
