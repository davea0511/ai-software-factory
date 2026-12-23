"""Gemini stage execution for Track A / Track B, with mocked HTTP."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from factory_runner import create_app
from gatekeeper import HUMAN_GATES, Gatekeeper, Settings, StateStore, TelegramClient
from stage_executor import (
    STAGE_BRIEFS,
    GeminiClient,
    StageJob,
    build_prompt,
    is_automated_stage,
    is_human_gate,
    parse_retry_after,
    retry_delay_seconds,
)
from tests.support import close_app, init_repo, read_state, signed_headers, task_body

SECRET = "unit-test-webhook-secret"
GEMINI_KEY = "unit-gemini-key"


def gemini_ok(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": text}], "role": "model"}}]},
    )


class StageClassificationTests(unittest.TestCase):
    def test_human_gates_and_terminals_are_not_automated(self) -> None:
        for stage in HUMAN_GATES:
            self.assertTrue(is_human_gate(stage))
            self.assertFalse(is_automated_stage(stage))
        self.assertFalse(is_automated_stage("09. Graduated to PRD / Archived"))
        self.assertFalse(is_automated_stage("08. Merged & Deployed"))
        self.assertTrue(is_automated_stage("02. Market & Competitor Wide Scan"))
        self.assertTrue(is_automated_stage("02. Modular PRD Drafting"))
        self.assertEqual(set(STAGE_BRIEFS), {
            "01. Raw Concept & Thesis",
            "02. Market & Competitor Wide Scan",
            "03. ICP & Pain-Point Validation",
            "04. Unit Economics & Pricing Stress-Test",
            "05. Technical Feasibility & Moat Audit",
            "06. Go-to-Market & Distribution Fit",
            "07. Risk, Legal & Compliance Gate",
            "01. Backlog & Idea Intake",
            "02. Modular PRD Drafting",
            "03. Contract & Schema Lock",
            "05. Sub-MVP Build Queue",
            "06. Automated Verification & QA",
        })

    def test_prompts_are_stage_specific_and_stop_before_human_gates(self) -> None:
        market = build_prompt(
            StageJob(1, "IDEA-1", "Neighborhood tool library", "", "A", "02. Market & Competitor Wide Scan"),
            [],
        )
        prd = build_prompt(
            StageJob(2, "FEAT-2", "Health check", "Need /healthz", "B", "02. Modular PRD Drafting"),
            [{"stage": "01. Backlog & Idea Intake", "summary": "Intake looks ready.", "output": ""}],
        )
        risk = build_prompt(
            StageJob(3, "IDEA-1", "Neighborhood tool library", "", "A", "07. Risk, Legal & Compliance Gate"),
            [],
        )
        self.assertIn("Scan the market and competitors", market)
        self.assertNotIn("Draft a modular PRD", market)
        self.assertIn("Draft a modular PRD", prd)
        self.assertIn("Need /healthz", prd)
        self.assertIn("Intake looks ready.", prd)
        self.assertIn("human review gate", risk)
        self.assertIn("08. Human Go/No-Go Review Gate", risk)


class GeminiClientTests(unittest.TestCase):
    def test_placeholder_key_does_not_call_http(self) -> None:
        def explode(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"gemini should not be called: {request.url}")

        client = GeminiClient(
            "CHANGE_ME_gemini",
            http=httpx.Client(transport=httpx.MockTransport(explode)),
        )
        result = client.generate("hello")
        self.assertFalse(result.ok)
        self.assertIn("GEMINI_API_KEY", result.error)
        client.close()

    def test_generate_posts_header_key_and_reads_text(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return gemini_ok("SUMMARY: Market is crowded.\n\nDetails.")

        client = GeminiClient(
            GEMINI_KEY,
            "gemini-4-neon",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        result = client.generate("scan the market")
        self.assertTrue(result.ok)
        self.assertIn("Market is crowded.", result.text)
        self.assertEqual(len(seen), 1)
        self.assertIn("/models/gemini-4-neon:generateContent", str(seen[0].url))
        self.assertNotIn(GEMINI_KEY, str(seen[0].url))
        self.assertEqual(seen[0].headers["x-goog-api-key"], GEMINI_KEY)
        body = json.loads(seen[0].content)
        self.assertEqual(body["contents"][0]["parts"][0]["text"], "scan the market")
        client.close()

    def test_transient_http_errors_retry_then_succeed(self) -> None:
        for status in (503, 429, 502):
            with self.subTest(status=status):
                calls = {"n": 0}
                sleeps: list[float] = []

                def handler(request: httpx.Request, status=status) -> httpx.Response:
                    calls["n"] += 1
                    if calls["n"] < 3:
                        return httpx.Response(status, json={"error": {"message": "try later"}})
                    return gemini_ok("SUMMARY: recovered.\nDone.")

                client = GeminiClient(
                    GEMINI_KEY,
                    http=httpx.Client(transport=httpx.MockTransport(handler)),
                    sleeper=sleeps.append,
                    rng=_FixedRandom(1.0),
                    retry_base_delay=1.0,
                    retry_max_delay=16.0,
                )
                result = client.generate("scan")
                self.assertTrue(result.ok)
                self.assertIn("recovered.", result.text)
                self.assertEqual(calls["n"], 3)
                self.assertEqual(sleeps, [1.0, 2.0])
                client.close()

    def test_timeout_and_connection_errors_retry_then_succeed(self) -> None:
        for exc in (
            httpx.ConnectTimeout("connect timed out"),
            httpx.ReadTimeout("read timed out"),
            httpx.ConnectError("connection refused"),
        ):
            with self.subTest(error=type(exc).__name__):
                calls = {"n": 0}
                sleeps: list[float] = []

                def handler(request: httpx.Request, failure=exc) -> httpx.Response:
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise failure
                    return gemini_ok("SUMMARY: network recovered.\nDone.")

                client = GeminiClient(
                    GEMINI_KEY,
                    http=httpx.Client(transport=httpx.MockTransport(handler)),
                    sleeper=sleeps.append,
                    rng=_FixedRandom(1.0),
                )
                result = client.generate("scan")
                self.assertTrue(result.ok)
                self.assertEqual(calls["n"], 2)
                self.assertEqual(len(sleeps), 1)
                client.close()

    def test_exhausted_retries_fail_with_a_clear_error(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(503, json={"error": {"message": "unavailable"}})

        client = GeminiClient(
            GEMINI_KEY,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            max_attempts=3,
            sleeper=sleeps.append,
            rng=_FixedRandom(1.0),
        )
        with self.assertLogs("stage_executor", level="WARNING") as captured:
            result = client.generate("scan")
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "Gemini HTTP 503 after 3 attempts")
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(sleeps), 2)
        joined = "\n".join(captured.output)
        self.assertIn("retrying in", joined)
        self.assertIn("failed after 3 attempts", joined)
        self.assertNotIn(GEMINI_KEY, joined)
        client.close()

    def test_permanent_http_errors_are_not_retried(self) -> None:
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                calls = {"n": 0}

                def handler(request: httpx.Request, status=status) -> httpx.Response:
                    calls["n"] += 1
                    return httpx.Response(
                        status,
                        json={"error": {"message": f"denied {GEMINI_KEY}"}},
                    )

                client = GeminiClient(
                    GEMINI_KEY,
                    http=httpx.Client(transport=httpx.MockTransport(handler)),
                    sleeper=lambda _delay: (_ for _ in ()).throw(AssertionError("should not sleep")),
                )
                result = client.generate("scan")
                self.assertFalse(result.ok)
                self.assertEqual(result.error, f"Gemini HTTP {status}")
                self.assertEqual(calls["n"], 1)
                self.assertNotIn(GEMINI_KEY, result.error)
                client.close()

    def test_retry_after_header_is_honored_and_capped(self) -> None:
        calls = {"n": 0}
        sleeps: list[float] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {}})
            return gemini_ok("SUMMARY: rate limit cleared.\nDone.")

        client = GeminiClient(
            GEMINI_KEY,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            sleeper=sleeps.append,
            retry_max_delay=16.0,
        )
        result = client.generate("scan")
        self.assertTrue(result.ok)
        self.assertEqual(sleeps, [7.0])
        client.close()

        self.assertEqual(parse_retry_after("7"), 7.0)
        self.assertIsNone(parse_retry_after("soon"))
        delay = retry_delay_seconds(
            1,
            base_delay=1.0,
            max_delay=4.0,
            retry_after=30.0,
            rng=_FixedRandom(1.0),
        )
        self.assertEqual(delay, 4.0)

    def test_error_logs_and_messages_do_not_include_the_api_key(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": f"API key not valid: {GEMINI_KEY}"}},
            )

        client = GeminiClient(
            GEMINI_KEY,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertLogs("stage_executor", level="WARNING") as captured:
            result = client.generate("scan")
        self.assertFalse(result.ok)
        self.assertNotIn(GEMINI_KEY, result.error)
        self.assertNotIn(GEMINI_KEY, "\n".join(captured.output))
        client.close()


class _FixedRandom:
    def __init__(self, value: float) -> None:
        self.value = value

    def random(self) -> float:
        return self.value


class StageWebhookTests(unittest.TestCase):
    def test_track_a_stage_runs_gemini_saves_artifact_and_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: Scan complete.\nCompetitors listed.")
            body = task_body(
                task_id=11,
                identifier="IDEA-0011",
                title="Neighborhood tool library",
                stage="02. Market & Competitor Wide Scan",
                project_id=3,
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["action"], "advanced")
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(len(seen["gemini"]), 1)
            prompt = json.loads(seen["gemini"][0].content)["contents"][0]["parts"][0]["text"]
            self.assertIn("02. Market & Competitor Wide Scan", prompt)
            self.assertIn("Neighborhood tool library", prompt)
            self.assertIn("Scan the market and competitors", prompt)
            run = app.state.store.latest_stage_run(11, "02. Market & Competitor Wide Scan")
            self.assertIsNotNone(run)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["summary"], "Scan complete.")
            artifact = Path(run["artifact_path"])
            self.assertTrue(artifact.is_file())
            self.assertIn("Competitors listed.", artifact.read_text(encoding="utf-8"))
            self.assertTrue(any(b"Scan complete." in item for item in seen["telegram"]))
            state = read_state(repo)
            self.assertEqual(state["active_task"]["stage"], "02. Market & Competitor Wide Scan")
            self.assertFalse(state["recovery_flags"]["needs_human_gate"])
            close_app(app)

    def test_track_b_stage_runs_gemini_with_prd_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: PRD drafted.\nScope is the health endpoint.")
            body = task_body(
                task_id=22,
                identifier="FEAT-0022",
                title="Implement Core Health Check Endpoint",
                stage="02. Modular PRD Drafting",
                project_id=4,
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            prompt = json.loads(seen["gemini"][0].content)["contents"][0]["parts"][0]["text"]
            self.assertIn("Draft a modular PRD", prompt)
            self.assertIn("FEAT-0022", prompt)
            run = app.state.store.latest_stage_run(22)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["track"], "B")
            self.assertTrue(Path(run["artifact_path"]).is_file())
            self.assertEqual(read_state(repo)["active_task"]["track"], "B")
            close_app(app)

    def test_human_gates_do_not_call_gemini_and_do_not_auto_advance(self) -> None:
        cases = (
            (31, "A", "08. Human Go/No-Go Review Gate", 3),
            (32, "B", "04. Human Gate: Contract Sign-Off", 4),
            (33, "B", "07. Human Gate: Diff & Demo Review", 4),
            (34, "B", "09. Mandatory Staging Gate Approval & Release", 4),
        )
        for task_id, track, stage, project_id in cases:
            with self.subTest(stage=stage):
                with tempfile.TemporaryDirectory() as tmp:
                    app, repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: should not run.")
                    body = task_body(
                        task_id=task_id,
                        identifier=f"TASK-{task_id}",
                        title="Needs a person",
                        stage=stage,
                        project_id=project_id,
                    )
                    with TestClient(app) as client:
                        response = client.post(
                            "/webhooks/vikunja",
                            content=body,
                            headers=signed_headers(SECRET, body),
                        )
                    self.assertEqual(response.status_code, 202)
                    self.assertEqual(response.json()["action"], "advanced")
                    self.assertTrue(app.state.stage_worker.wait_idle())
                    self.assertEqual(seen["gemini"], [])
                    self.assertIsNone(app.state.store.latest_stage_run(task_id))
                    state = read_state(repo)
                    self.assertTrue(state["recovery_flags"]["needs_human_gate"])
                    self.assertEqual(state["active_task"]["stage"], stage)
                    self.assertEqual(state["active_task"]["track"], track)
                    self.assertTrue(any(stage.encode("utf-8") in item for item in seen["telegram"]))
                    close_app(app)

    def test_missing_key_alerts_without_crashing_the_webhook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _repo, seen = self._app(Path(tmp), api_key="CHANGE_ME_gemini", gemini_text="unused")
            body = task_body(stage="01. Raw Concept & Thesis", identifier="IDEA-0040", task_id=40)
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                health = client.get("/healthz")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(health.status_code, 200)
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(seen["gemini"], [])
            run = app.state.store.latest_stage_run(40)
            self.assertEqual(run["status"], "failed")
            self.assertIn("GEMINI_API_KEY", run["error"])
            alerts = app.state.store.connect().execute(
                "SELECT alert_type, message FROM gate_alerts"
            ).fetchall()
            self.assertEqual(alerts[0]["alert_type"], "gemini_error")
            self.assertTrue(any(b"GEMINI_API_KEY" in item for item in seen["telegram"]))
            close_app(app)

    def test_gemini_http_error_is_recorded_and_webhook_stays_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            telegram: list[bytes] = []

            def handler(request: httpx.Request) -> httpx.Response:
                if "generativelanguage.googleapis.com" in str(request.url):
                    return httpx.Response(503, json={"error": {"message": "unavailable"}})
                telegram.append(request.content)
                return httpx.Response(200, json={"ok": True})

            app, _repo, _seen = self._app(Path(tmp), handler=handler)
            body = task_body(stage="06. Automated Verification & QA", identifier="FEAT-0060", task_id=60)
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                health = client.get("/healthz")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(health.status_code, 200)
            self.assertTrue(app.state.stage_worker.wait_idle())
            run = app.state.store.latest_stage_run(60)
            self.assertEqual(run["status"], "failed")
            self.assertIn("HTTP 503", run["error"])
            self.assertIn("after 4 attempts", run["error"])
            self.assertNotIn(GEMINI_KEY, run["error"])
            alerts = app.state.store.connect().execute(
                "SELECT alert_type, message FROM gate_alerts"
            ).fetchall()
            self.assertEqual(alerts[0]["alert_type"], "gemini_error")
            self.assertTrue(any(b"Gemini stage failed" in item for item in telegram))
            close_app(app)

    def test_transient_gemini_error_recovers_and_stage_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls = {"n": 0}

            def handler(request: httpx.Request) -> httpx.Response:
                if "generativelanguage.googleapis.com" in str(request.url):
                    calls["n"] += 1
                    if calls["n"] == 1:
                        return httpx.Response(503, json={"error": {"message": "overloaded"}})
                    return gemini_ok("SUMMARY: Recovered after overload.\nScan finished.")
                return httpx.Response(200, json={"ok": True})

            app, _repo, _seen = self._app(Path(tmp), handler=handler)
            body = task_body(stage="02. Market & Competitor Wide Scan", identifier="IDEA-0061", task_id=61)
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(calls["n"], 2)
            run = app.state.store.latest_stage_run(61)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["summary"], "Recovered after overload.")
            close_app(app)

    def test_webhook_returns_before_slow_gemini_finishes(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            if "generativelanguage.googleapis.com" in str(request.url):
                started.set()
                release.wait(timeout=5)
                return gemini_ok("SUMMARY: Slow stage finished.\nDone.")
            return httpx.Response(200, json={"ok": True})

        with tempfile.TemporaryDirectory() as tmp:
            app, _repo, _seen = self._app(Path(tmp), handler=handler)
            body = task_body(stage="05. Technical Feasibility & Moat Audit", identifier="IDEA-0070", task_id=70)
            with TestClient(app) as client:
                began = time.monotonic()
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                elapsed = time.monotonic() - began
            self.assertEqual(response.status_code, 202)
            self.assertLess(elapsed, 1.5)
            self.assertTrue(started.wait(timeout=2))
            self.assertIsNone(
                app.state.store.latest_stage_run(70)["finished_at"]
                if app.state.store.latest_stage_run(70) is not None
                else None
            )
            release.set()
            self.assertTrue(app.state.stage_worker.wait_idle())
            run = app.state.store.latest_stage_run(70)
            self.assertEqual(run["status"], "succeeded")
            close_app(app)

    def test_unchanged_stage_does_not_rerun_gemini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: First pass.\nDone.")
            first = task_body(stage="03. ICP & Pain-Point Validation", when="2026-12-16T20:00:00Z")
            again = task_body(stage="03. ICP & Pain-Point Validation", when="2026-12-16T20:05:00Z")
            with TestClient(app) as client:
                one = client.post("/webhooks/vikunja", content=first, headers=signed_headers(SECRET, first))
                self.assertTrue(app.state.stage_worker.wait_idle())
                two = client.post("/webhooks/vikunja", content=again, headers=signed_headers(SECRET, again))
            self.assertEqual(one.json()["action"], "advanced")
            self.assertEqual(two.json()["action"], "unchanged")
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(len(seen["gemini"]), 1)
            close_app(app)

    def test_risk_stage_success_tells_telegram_the_human_gate_is_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: Risks listed.\nNo blocker found.")
            body = task_body(
                task_id=80,
                identifier="IDEA-0080",
                title="Neighborhood tool library",
                stage="07. Risk, Legal & Compliance Gate",
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertTrue(any(b"human gate" in item.lower() for item in seen["telegram"]))
            self.assertTrue(any(b"08. Human Go/No-Go Review Gate" in item for item in seen["telegram"]))
            state = read_state(repo)
            self.assertEqual(state["active_task"]["stage"], "07. Risk, Legal & Compliance Gate")
            self.assertFalse(state["recovery_flags"]["needs_human_gate"])
            close_app(app)

    def _app(
        self,
        root: Path,
        *,
        api_key: str = GEMINI_KEY,
        model: str = "gemini-4-hydrogen",
        gemini_text: str = "SUMMARY: Stage complete.\nOutput.",
        handler=None,
    ):
        repo = root / "repo"
        init_repo(repo)
        artifacts = root / "artifacts"
        settings = Settings(
            webhook_secret=SECRET,
            state_db_path=str(root / "factory_state.db"),
            repo_root=str(repo),
            telegram_bot_token="123456:unit-test",
            telegram_chat_id="4242",
            gemini_api_key=api_key,
            gemini_model=model,
            artifacts_dir=str(artifacts),
        )
        seen: dict[str, list] = {"gemini": [], "telegram": []}

        def default_handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "generativelanguage.googleapis.com" in url:
                seen["gemini"].append(request)
                return gemini_ok(gemini_text)
            if "api.telegram.org" in url:
                seen["telegram"].append(request.content)
                return httpx.Response(200, json={"ok": True})
            raise AssertionError(f"unexpected outbound call: {request.method} {url}")

        transport = httpx.MockTransport(handler or default_handler)
        gemini_http = httpx.Client(transport=transport)
        telegram_http = httpx.Client(transport=httpx.MockTransport(handler or default_handler))
        store = StateStore(settings.state_db_path)
        gate = Gatekeeper(
            settings,
            store,
            telegram=TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id, http=telegram_http),
        )
        gemini = GeminiClient(
            settings.gemini_api_key,
            settings.gemini_model,
            http=gemini_http,
            sleeper=lambda _delay: None,
        )
        app = create_app(settings, gate, gemini=gemini)
        app.state._test_http = (gemini_http, telegram_http)
        return app, repo, seen
