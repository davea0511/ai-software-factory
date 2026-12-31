"""End-of-phase decision gate: memo, parsing, four decisions, and state."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from decision_gate import (
    GateDecision,
    after_track_a_stage,
    handle_gate_decision,
    parse_gate_command,
    parse_gate_labels,
)
from gatekeeper import Settings, VikunjaClient
from product_tracker import ProductTracker, init_product, validate_product_state
from stage_executor import GeminiClient, StageJob


class FakeGemini(GeminiClient):
    def __init__(self, text: str):
        super().__init__("unit-gemini-key")
        self.text = text
        self.prompts: list[str] = []

    def generate(self, prompt: str, *, web_search: bool = False):
        from stage_executor import GeminiResult

        self.prompts.append(prompt)
        return GeminiResult(True, self.text, "", "gemini-4-hydrogen")


def _task(task_id: int = 11) -> dict:
    return {
        "id": task_id,
        "identifier": "IDEA-0011",
        "title": "Neighborhood tool library",
        "project_id": 3,
        "buckets": [{"id": 4, "title": "03. Market & Competitor Wide Scan", "project_view_id": 20}],
    }


class GateParseTests(unittest.TestCase):
    def test_comment_commands_and_labels_are_parsed(self) -> None:
        deeper = parse_gate_command("Please look again.\n/gate deeper pricing and ICP\n")
        self.assertIsNotNone(deeper)
        self.assertEqual(deeper.action, "deeper")
        self.assertIn("pricing", deeper.notes)
        self.assertEqual(parse_gate_command("/gate proceed").action, "proceed")
        self.assertEqual(parse_gate_command("/gate approve-pivot apply it").action, "approve-pivot")
        self.assertIsNone(parse_gate_command("no command here"))
        labeled = parse_gate_labels({"labels": [{"title": "gate:terminate"}]})
        self.assertEqual(labeled.action, "kill")
        self.assertEqual(labeled.source, "label")
        self.assertEqual(parse_gate_command("/gate kill too crowded").action, "kill")
        self.assertEqual(parse_gate_command("/gate hold waiting on a partner").notes, "waiting on a partner")


class GateMemoTests(unittest.TestCase):
    def test_memo_is_written_with_mocked_model_when_flag_is_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            init_product(
                slug="idea-0011",
                name="Neighborhood tool library",
                repos_dir=tmp,
                vikunja_task_id=11,
                git_sync=False,
            )
            settings = Settings(
                product_repos_dir=tmp,
                factory_decision_gate=True,
            )
            gemini = FakeGemini(
                "## Patterns worth drilling into\n- Pricing gap\n"
                "## Pivot options\n- pricing\n"
                "## Recommended decision\nproceed\n"
            )
            after_track_a_stage(
                settings=settings,
                gemini=gemini,
                vikunja=None,
                job=StageJob(11, "IDEA-0011", "Neighborhood tool library", "", "A", "03. Market & Competitor Wide Scan"),
                artifact_text="SUMMARY: Scan complete.\nCompetitors listed.",
                event_key="stage-run:7:succeeded",
            )
            memo = Path(tmp) / "idea-0011" / "docs" / "discovery" / "03-gate-memo.md"
            self.assertTrue(memo.is_file())
            self.assertIn("Patterns worth drilling into", memo.read_text(encoding="utf-8"))
            self.assertTrue(gemini.prompts)
            state = ProductTracker(Path(tmp) / "idea-0011", git_sync=False).load_state()
            self.assertEqual(state["status"], "in_play")
            self.assertEqual(state["stages"]["03. Market & Competitor Wide Scan"]["status"], "awaiting_review")
            self.assertEqual(state["gate_reviews"][-1]["status"], "awaiting_decision")
            self.assertEqual(validate_product_state(state), [])

    def test_memo_is_skipped_when_flag_is_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            init_product(slug="idea-0011", name="Neighborhood tool library", repos_dir=tmp, git_sync=False)
            gemini = FakeGemini("should not run")
            after_track_a_stage(
                settings=Settings(product_repos_dir=tmp, factory_decision_gate=False),
                gemini=gemini,
                vikunja=None,
                job=StageJob(11, "IDEA-0011", "Neighborhood tool library", "", "A", "03. Market & Competitor Wide Scan"),
                artifact_text="SUMMARY: Scan complete.",
            )
            self.assertEqual(gemini.prompts, [])
            memo = Path(tmp) / "idea-0011" / "docs" / "discovery" / "03-gate-memo.md"
            self.assertFalse(memo.exists())


class GateDecisionPathTests(unittest.TestCase):
    def _ready(self, tmp: str) -> tuple[Settings, Path]:
        path = init_product(
            slug="idea-0011",
            name="Neighborhood tool library",
            repos_dir=tmp,
            vikunja_task_id=11,
            git_sync=False,
        )
        tracker = ProductTracker(path, git_sync=False)
        tracker.record_stage(
            "03. Market & Competitor Wide Scan",
            "succeeded",
            summary="Scan complete.",
            artifact_text="SUMMARY: Scan complete.\nPrior scan.",
            track="A",
        )
        memo = path / "docs" / "discovery" / "03-gate-memo.md"
        memo.write_text("# Gate memo\n\n## Patterns worth drilling into\n- Pricing gap\n", encoding="utf-8")
        return Settings(product_repos_dir=tmp, factory_decision_gate=True), path

    def test_deeper_keeps_prior_output_and_records_the_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("SUMMARY: Focused rerun.\nMore pricing detail."),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("deeper", "pricing gap", "comment"),
                decided_by="dave",
            )
            discovery = path / "docs" / "discovery"
            writeups = [item for item in discovery.glob("*.md") if "prior" not in item.name and "gate-memo" not in item.name]
            self.assertTrue(writeups)
            text = writeups[0].read_text(encoding="utf-8")
            self.assertIn("Prior write-up kept for comparison", text)
            self.assertTrue(any(item.name.endswith("-prior.md") for item in discovery.iterdir()) or "Prior scan." in text)
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["status"], "in_play")
            self.assertEqual(state["decisions"][-1]["choice"], "deeper")
            self.assertEqual(state["decisions"][-1]["decision_id"], "dec-0001")
            self.assertTrue(state["decisions"][-1]["reason"]["reason_text"])
            self.assertEqual(state["decisions"][-1]["decided_by"], "dave")
            self.assertEqual(validate_product_state(state), [])

    def test_pivot_writes_proposal_and_approve_applies_prd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            proposal = (
                "Change pricing.\n"
                "```prd\n# Neighborhood tool library\n\n## Problem\nUpdated problem.\n```\n"
            )
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini(proposal),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("pivot", "pricing", "comment"),
                decided_by="dave",
            )
            proposal_path = path / "docs" / "discovery" / "03-pivot-proposal.md"
            self.assertTrue(proposal_path.is_file())
            prd_before = (path / "docs" / "PRD.md").read_text(encoding="utf-8")
            self.assertNotIn("Updated problem.", prd_before)
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("approve-pivot", "", "comment"),
                decided_by="dave",
            )
            self.assertIn("Updated problem.", (path / "docs" / "PRD.md").read_text(encoding="utf-8"))
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["decisions"][-1]["choice"], "approve-pivot")
            self.assertIn("docs/PRD.md", state["pivots"][-1]["applied_files"])

    def test_proceed_records_decision_and_returns_the_next_stage_job(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            calls: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(f"{request.method} {request.url.path}")
                if request.method == "GET" and request.url.path.endswith("/tasks"):
                    return httpx.Response(
                        200,
                        json=[{"id": 9, "title": "04. Key Differentiator Stress-Test"}],
                    )
                if request.method == "POST" and "/buckets/" in request.url.path:
                    return httpx.Response(200, json={"task_id": 11})
                if request.method == "PUT" and request.url.path.endswith("/comments"):
                    return httpx.Response(201, json={"id": 1})
                return httpx.Response(200, json={})

            client = VikunjaClient(
                "http://vikunja.test/api/v1",
                "unit-token",
                http=httpx.Client(transport=httpx.MockTransport(handler)),
            )
            job = handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=client,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("proceed", "ready", "comment"),
                decided_by="dave",
            )
            self.assertIsNotNone(job)
            self.assertEqual(job.stage, "04. Key Differentiator Stress-Test")
            self.assertTrue(any("/buckets/9/tasks" in item for item in calls))
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["current_stage"], "04. Key Differentiator Stress-Test")
            self.assertEqual(state["decisions"][-1]["choice"], "proceed")
            client.close()

    def test_proceed_reports_missing_move_permission(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            comments: list[str] = []

            def handler(request: httpx.Request) -> httpx.Response:
                if request.method == "GET" and request.url.path.endswith("/tasks"):
                    return httpx.Response(200, json=[{"id": 9, "title": "05. ICP & Pain-Point Validation"}])
                if request.method == "POST":
                    return httpx.Response(403, json={"message": "forbidden"})
                if request.method == "PUT" and request.url.path.endswith("/comments"):
                    comments.append(json.loads(request.content)["comment"])
                    return httpx.Response(201, json={"id": 1})
                return httpx.Response(200, json={})

            client = VikunjaClient(
                "http://vikunja.test/api/v1",
                "unit-token",
                http=httpx.Client(transport=httpx.MockTransport(handler)),
            )
            job = handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=client,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("proceed", "", "comment"),
                decided_by="dave",
            )
            self.assertIsNotNone(job)
            self.assertTrue(any("views_buckets_tasks_update" in item for item in comments))
            client.close()

    def test_terminate_sets_status_and_blocks_later_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            before = ProductTracker(path, git_sync=False).load_state()["current_stage"]
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("strategic_misfit"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("terminate", "not a fit", "comment"),
                decided_by="dave",
            )
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["status"], "killed")
            self.assertEqual(state["current_stage"], before)
            self.assertNotEqual(state["current_stage"], "11. Graduated to PRD / Archived")
            self.assertEqual(state["decisions"][-1]["choice"], "kill")
            self.assertEqual(state["decisions"][-1]["vikunja_target_column"], "Killed")
            ignored = handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("proceed", "", "comment"),
                decided_by="dave",
            )
            self.assertIsNone(ignored)

    def test_kill_without_reason_changes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            before = ProductTracker(path, git_sync=False).load_state()
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("kill", "   ", "comment"),
                decided_by="dave",
            )
            after = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(after["status"], before["status"])
            self.assertEqual(after["decisions"], before["decisions"])

    def test_hold_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings, path = self._ready(tmp)
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("waiting_on_david"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("hold", "waiting on a partner quote", "comment"),
                decided_by="dave",
            )
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["status"], "on_hold")
            handle_gate_decision(
                settings=settings,
                gemini=FakeGemini("unused"),
                vikunja=None,
                stage_worker=None,
                task=_task(),
                decision=GateDecision("resume", "", "comment"),
                decided_by="dave",
            )
            state = ProductTracker(path, git_sync=False).load_state()
            self.assertEqual(state["status"], "in_play")


if __name__ == "__main__":
    unittest.main()
