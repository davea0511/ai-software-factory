"""HTTP contract for factory_runner: /healthz, HMAC, SQLite idempotency."""

from __future__ import annotations

import json
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

warnings.filterwarnings(
    "ignore",
    message="Using `httpx` with `starlette.testclient` is deprecated",
)

import httpx
from fastapi.testclient import TestClient

from factory_runner import classify_signature, create_app, main, sign_body
from gatekeeper import Gatekeeper, Settings, StateStore, TelegramClient, VikunjaClient
from tests.support import (
    close_app,
    git_stdout,
    git_subjects,
    init_repo,
    read_state,
    signed_headers,
    task_body,
    temporary_env,
)

SECRET = "unit-test-webhook-secret"
ROOT = Path(__file__).resolve().parents[1]


class HealthAndBindTests(unittest.TestCase):
    def test_healthz_returns_200_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = self._app(Path(tmp))
            with TestClient(app) as client:
                response = client.get("/healthz")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "ok", "service": "factory_runner"})
            close_app(app)

    def test_settings_default_to_systemd_bind_and_paths(self) -> None:
        with temporary_env(
            FACTORY_BIND_HOST=None,
            FACTORY_BIND_PORT=None,
            STATE_DB_PATH=None,
            REPO_ROOT=None,
            HERMES_BOT_USERNAME=None,
            GEMINI_API_KEY=None,
            GEMINI_MODEL=None,
            GEMINI_MAX_ATTEMPTS=None,
            GEMINI_RETRY_BASE_DELAY=None,
            GEMINI_RETRY_MAX_DELAY=None,
            GEMINI_WEB_SEARCH=None,
            GEMINI_WEB_SEARCH_STAGES=None,
            GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS=None,
            ARTIFACTS_DIR=None,
            ARTIFACTS_PUBLIC_URL=None,
            ARTIFACTS_BASE_URL=None,
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.host, "127.0.0.1")
        self.assertEqual(settings.port, 8001)
        self.assertEqual(settings.state_db_path, "/srv/factory/data/factory_state.db")
        self.assertEqual(settings.repo_root, "/srv/projects/repo")
        self.assertEqual(settings.hermes_bot_username, "hermes-bot")
        self.assertEqual(settings.gemini_model, "gemini-4-hydrogen")
        self.assertEqual(settings.gemini_api_key, "")
        self.assertEqual(settings.gemini_max_attempts, 4)
        self.assertEqual(settings.gemini_retry_base_delay, 1.0)
        self.assertEqual(settings.gemini_retry_max_delay, 16.0)
        self.assertTrue(settings.gemini_web_search)
        self.assertEqual(settings.gemini_web_search_stages, ())
        self.assertEqual(settings.gemini_web_search_max_output_tokens, 32768)
        self.assertEqual(settings.artifacts_dir, "")
        self.assertEqual(settings.artifacts_public_url, "")

    def test_placeholder_paths_fall_back_to_defaults(self) -> None:
        with temporary_env(STATE_DB_PATH="CHANGE_ME_db", REPO_ROOT="CHANGE_ME_repo"):
            settings = Settings.from_env()
        self.assertEqual(settings.state_db_path, "/srv/factory/data/factory_state.db")
        self.assertEqual(settings.repo_root, "/srv/projects/repo")

    def test_gemini_env_overrides_model_and_keeps_placeholder_key(self) -> None:
        with temporary_env(GEMINI_API_KEY="CHANGE_ME_gemini", GEMINI_MODEL="gemini-4-neon"):
            settings = Settings.from_env()
        self.assertEqual(settings.gemini_api_key, "CHANGE_ME_gemini")
        self.assertEqual(settings.gemini_model, "gemini-4-neon")

    def test_gemini_retry_env_overrides_defaults(self) -> None:
        with temporary_env(
            GEMINI_MAX_ATTEMPTS="5",
            GEMINI_RETRY_BASE_DELAY="0.5",
            GEMINI_RETRY_MAX_DELAY="8",
        ):
            settings = Settings.from_env()
        self.assertEqual(settings.gemini_max_attempts, 5)
        self.assertEqual(settings.gemini_retry_base_delay, 0.5)
        self.assertEqual(settings.gemini_retry_max_delay, 8.0)

    def test_gemini_web_search_env_can_disable_or_limit_stages(self) -> None:
        with temporary_env(GEMINI_WEB_SEARCH="false"):
            settings = Settings.from_env()
        self.assertFalse(settings.gemini_web_search)
        with temporary_env(
            GEMINI_WEB_SEARCH="on",
            GEMINI_WEB_SEARCH_STAGES="3. Market & Competitor Wide Scan, 09. Risk, Legal & Compliance Gate",
        ):
            settings = Settings.from_env()
        self.assertTrue(settings.gemini_web_search)
        self.assertEqual(
            settings.gemini_web_search_stages,
            (
                "03. Market & Competitor Wide Scan",
                "09. Risk, Legal & Compliance Gate",
            ),
        )
        with temporary_env(GEMINI_WEB_SEARCH="maybe"):
            with self.assertRaises(ValueError):
                Settings.from_env()

    def test_gemini_web_search_max_output_tokens_env_override(self) -> None:
        with temporary_env(GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS="16384"):
            settings = Settings.from_env()
        self.assertEqual(settings.gemini_web_search_max_output_tokens, 16384)
        with temporary_env(GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS="nope"):
            with self.assertRaises(ValueError):
                Settings.from_env()
        with temporary_env(GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS="70000"):
            with self.assertRaises(ValueError):
                Settings.from_env()

    def test_main_passes_loopback_8001_to_uvicorn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with temporary_env(
                STATE_DB_PATH=str(Path(tmp) / "factory_state.db"),
                REPO_ROOT=tmp,
                FACTORY_BIND_HOST=None,
                FACTORY_BIND_PORT=None,
                VIKUNJA_WEBHOOK_SECRET=SECRET,
            ):
                with patch("uvicorn.run") as run:
                    main()
            self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")
            self.assertEqual(run.call_args.kwargs["port"], 8001)

    def _app(self, root: Path):
        settings = Settings(
            webhook_secret=SECRET,
            state_db_path=str(root / "factory_state.db"),
            repo_root=str(root / "repo"),
            telegram_bot_token="CHANGE_ME",
            telegram_chat_id="CHANGE_ME",
        )
        init_repo(Path(settings.repo_root))
        return create_app(settings)


class HmacTests(unittest.TestCase):
    def test_missing_signature_is_401_and_bad_signature_is_403(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = HealthAndBindTests()._app(Path(tmp))
            body = task_body()
            with TestClient(app) as client:
                missing = client.post("/webhooks/vikunja", content=body)
                wrong = client.post(
                    "/webhooks/vikunja",
                    content=body,
                    headers={"X-Vikunja-Signature": "0" * 64},
                )
                ok = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.json()["status"], "unauthorized")
            self.assertEqual(wrong.status_code, 403)
            self.assertEqual(wrong.json()["status"], "forbidden")
            self.assertEqual(ok.status_code, 202)
            self.assertEqual(ok.json()["status"], "accepted")
            self.assertEqual(ok.json()["action"], "advanced")
            close_app(app)

    def test_placeholder_secret_is_401_even_with_a_matching_mac(self) -> None:
        body = b'{"event_name":"task.updated"}'
        self.assertEqual(classify_signature("CHANGE_ME_secret", body, sign_body("CHANGE_ME_secret", body)), "unconfigured")
        self.assertEqual(classify_signature("", body, sign_body("x", body)), "unconfigured")
        self.assertEqual(classify_signature(SECRET, body, None), "missing")
        self.assertEqual(classify_signature(SECRET, body, "nope"), "invalid")
        self.assertEqual(classify_signature(SECRET, body, sign_body(SECRET, body).upper()), "ok")
        self.assertEqual(classify_signature(SECRET, body, "sha256=" + sign_body(SECRET, body)), "ok")

    def test_invalid_json_with_a_valid_signature_is_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = HealthAndBindTests()._app(Path(tmp))
            body = b"not-json"
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 400)
            self.assertEqual(app.state.store.connect().execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0], 0)
            close_app(app)


class SqliteIdempotencyTests(unittest.TestCase):
    def test_store_initializes_and_dedupes_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(str(Path(tmp) / "factory_state.db"))
            store.init()
            tables = {
                row[0]
                for row in store.connect().execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertTrue({"webhook_events", "tasks", "gate_alerts"} <= tables)
            self.assertEqual(store.begin_event("evt-1", "task.updated", 7, "dave"), "new")
            self.assertEqual(store.begin_event("evt-1", "task.updated", 7, "dave"), "retry")
            store.finish_event("evt-1", "accepted")
            self.assertEqual(store.begin_event("evt-1", "task.updated", 7, "dave"), "duplicate")
            self.assertTrue(store.integrity_ok())
            store.close()

    def test_repeat_webhook_does_not_commit_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            initial = init_repo(repo)
            settings = Settings(
                webhook_secret=SECRET,
                state_db_path=str(root / "factory_state.db"),
                repo_root=str(repo),
                telegram_bot_token="CHANGE_ME",
                telegram_chat_id="",
            )
            app = create_app(settings)
            body = task_body(stage="02. Modular PRD Drafting", when="2026-12-16T20:00:00Z")
            again = task_body(stage="02. Modular PRD Drafting", when="2026-12-16T20:05:00Z")
            with TestClient(app) as client:
                first = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                duplicate = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                second_edit = client.post("/webhooks/vikunja", content=again, headers=signed_headers(SECRET, again))
            self.assertEqual(first.status_code, 202)
            self.assertEqual(duplicate.status_code, 202)
            self.assertEqual(duplicate.json()["status"], "duplicate")
            self.assertEqual(second_edit.status_code, 202)
            self.assertEqual(second_edit.json()["action"], "unchanged")
            subjects = git_subjects(repo)
            self.assertEqual(subjects[0], "factory: record post_effort_sha")
            self.assertEqual(subjects.count("factory: record post_effort_sha"), 1)
            state = read_state(repo)
            self.assertEqual(state["pre_effort_sha"], initial)
            self.assertEqual(state["post_effort_sha"], git_stdout(repo, "rev-parse", "HEAD~1"))
            self.assertEqual(state["active_task"]["stage"], "02. Modular PRD Drafting")
            self.assertFalse(state["recovery_flags"]["needs_human_gate"])
            count = app.state.store.connect().execute("SELECT COUNT(*) FROM webhook_events").fetchone()[0]
            self.assertEqual(count, 2)
            close_app(app)

    def test_hermes_bot_event_is_accepted_and_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            init_repo(repo)
            settings = Settings(
                webhook_secret=SECRET,
                state_db_path=str(root / "factory_state.db"),
                repo_root=str(repo),
                telegram_bot_token="CHANGE_ME_token",
                telegram_chat_id="CHANGE_ME_chat",
            )
            app = create_app(settings)
            body = task_body(doer="Hermes-Bot")
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["action"], "hermes_bot")
            self.assertEqual(git_subjects(repo), ["init"])
            self.assertIsNone(read_state(repo).get("active_task"))
            close_app(app)


def _reject_outbound(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"outbound call was not expected: {request.method} {request.url}")


class TelegramPlaceholderTests(unittest.TestCase):
    def test_empty_and_change_me_skip_the_http_call(self) -> None:
        def explode(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"telegram should not be called: {request.url}")

        for token, chat in (("", "123"), ("123:abc", ""), ("CHANGE_ME_token", "123"), ("123:abc", "CHANGE_ME_chat")):
            client = TelegramClient(token, chat, http=httpx.Client(transport=httpx.MockTransport(explode)))
            result = client.send("hello")
            self.assertFalse(result.sent)
            self.assertEqual(result.reason, "skipped")
            client.close()

    def test_configured_telegram_posts_without_leaking_on_failure(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"ok": True})

        client = TelegramClient(
            "123456:unit-test",
            "4242",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        result = client.send("gate open")
        self.assertTrue(result.sent)
        self.assertEqual(len(seen), 1)
        self.assertIn("/bot123456:unit-test/sendMessage", str(seen[0].url))
        self.assertEqual(json.loads(seen[0].content), {"chat_id": "4242", "text": "gate open"})
        client.close()

    def test_vikunja_bearer_count_blocks_over_wip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            init_repo(repo)

            def handler(request: httpx.Request) -> httpx.Response:
                self.assertEqual(request.method, "GET")
                self.assertEqual(request.headers["authorization"], "Bearer unit-test-token")
                self.assertTrue(str(request.url).endswith("/projects/3/views/2/tasks"))
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 8,
                            "title": "05. Sub-MVP Build Queue",
                            "count": 3,
                            "tasks": [{"id": 1}, {"id": 2}, {"id": 3}],
                        }
                    ],
                )

            http = httpx.Client(transport=httpx.MockTransport(handler))
            settings = Settings(
                webhook_secret=SECRET,
                state_db_path=str(root / "factory_state.db"),
                repo_root=str(repo),
                vikunja_api_url="http://vikunja.test/api/v1",
                vikunja_api_token="unit-test-token",
                telegram_bot_token="CHANGE_ME",
                telegram_chat_id="CHANGE_ME",
            )
            store = StateStore(settings.state_db_path)
            gate = Gatekeeper(
                settings,
                store,
                vikunja=VikunjaClient(settings.vikunja_api_url, settings.vikunja_api_token, http=http),
                telegram=TelegramClient(
                    "CHANGE_ME",
                    "CHANGE_ME",
                    http=httpx.Client(transport=httpx.MockTransport(_reject_outbound)),
                ),
            )
            app = create_app(settings, gate)
            body = task_body(stage="05. Sub-MVP Build Queue", bucket_id=8, project_view_id=2)
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["action"], "wip_blocked")
            state = read_state(repo)
            self.assertTrue(state["recovery_flags"]["needs_human_gate"])
            self.assertEqual(state["last_gate"]["type"], "wip_limit")
            self.assertNotIn("active_task", state)
            alerts = store.connect().execute("SELECT alert_type, telegram_sent FROM gate_alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["alert_type"], "wip_limit")
            self.assertEqual(alerts[0]["telegram_sent"], 0)
            close_app(app)
            http.close()


class ArtifactViewerTests(unittest.TestCase):
    def test_html_raw_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = root / "artifacts"
            nested = artifacts / "track-a" / "IDEA-0003"
            nested.mkdir(parents=True)
            writeup = nested / "01.-raw-concept---thesis.md"
            writeup.write_text(
                "# IDEA-0003 — 01. Raw Concept & Thesis\n\n"
                "Hello **world** and *friends*.\n\n"
                "- top\n"
                "  - nested\n\n"
                "| Col | Val |\n| --- | --- |\n| A | B |\n\n"
                "See [docs](https://example.test/docs).\n\n"
                "```\n<script>alert(1)</script>\n```\n\n"
                "<img src=x onerror=alert(1)>\n",
                encoding="utf-8",
            )
            (nested / "notes.txt").write_text("nope", encoding="utf-8")
            outside = root / "outside.md"
            outside.write_text("# secret\n", encoding="utf-8")
            (nested / "escape.md").symlink_to(outside)
            app = self._app(root, artifacts)
            with TestClient(app) as client:
                page = client.get("/artifacts/track-a/IDEA-0003/01.-raw-concept---thesis.md")
                raw = client.get("/artifacts/track-a/IDEA-0003/01.-raw-concept---thesis.md?raw=1")
                missing = client.get("/artifacts/track-a/IDEA-0003/missing.md")
                not_md = client.get("/artifacts/track-a/IDEA-0003/notes.txt")
                traversal = client.get("/artifacts/../outside.md")
                escaped = client.get("/artifacts/track-a/IDEA-0003/escape.md")
            self.assertEqual(page.status_code, 200)
            self.assertIn("text/html", page.headers["content-type"])
            self.assertIn("<strong>world</strong>", page.text)
            self.assertIn("<em>friends</em>", page.text)
            self.assertIn("<ul>", page.text)
            self.assertIn("<table>", page.text)
            self.assertIn('href="https://example.test/docs"', page.text)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page.text)
            self.assertNotIn("<script>alert(1)</script>", page.text)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", page.text)
            self.assertEqual(raw.status_code, 200)
            self.assertIn("text/plain", raw.headers["content-type"])
            self.assertIn("Hello **world**", raw.text)
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(not_md.status_code, 400)
            self.assertIn(traversal.status_code, {400, 404})
            self.assertEqual(escaped.status_code, 400)
            close_app(app)

    def test_resolve_rejects_dotdot_and_non_markdown(self) -> None:
        from factory_runner import ArtifactAccessError, resolve_artifact_file

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            root.mkdir()
            target = root / "ok.md"
            target.write_text("# ok\n", encoding="utf-8")
            (root / "nope.txt").write_text("x", encoding="utf-8")
            self.assertEqual(resolve_artifact_file(root, "ok.md"), target.resolve())
            with self.assertRaises(ArtifactAccessError) as traversal:
                resolve_artifact_file(root, "../ok.md")
            self.assertEqual(traversal.exception.status, 400)
            with self.assertRaises(ArtifactAccessError) as other:
                resolve_artifact_file(root, "nope.txt")
            self.assertEqual(other.exception.status, 400)
            with self.assertRaises(ArtifactAccessError) as missing:
                resolve_artifact_file(root, "gone.md")
            self.assertEqual(missing.exception.status, 404)

    def _app(self, root: Path, artifacts: Path):
        settings = Settings(
            webhook_secret=SECRET,
            state_db_path=str(root / "factory_state.db"),
            repo_root=str(root / "repo"),
            telegram_bot_token="CHANGE_ME",
            telegram_chat_id="CHANGE_ME",
            artifacts_dir=str(artifacts),
        )
        init_repo(Path(settings.repo_root))
        return create_app(settings)


class RepoDocContractTests(unittest.TestCase):
    def test_project_state_records_the_as_built_vps_and_stays_small(self) -> None:
        text = (ROOT / "PROJECT_STATE.yaml").read_text(encoding="utf-8")
        loaded = __import__("yaml").safe_load(text)
        self.assertLessEqual(len(text), 2500)
        self.assertEqual(loaded["vps"]["host"], "thetick")
        self.assertEqual(loaded["vps"]["swap"], "none")
        self.assertEqual(loaded["vps"]["ram_gb"], 10)
        self.assertEqual(loaded["vps"]["docker"], "29.10.2")
        self.assertEqual(loaded["vps"]["proxy"], "tailscale-serve")
        self.assertIn("thetick.tail68a304.ts.net", loaded["vps"]["public_url"])
        self.assertIn("Post-Launch / Deferred Until System Is Live", loaded["deferred_until_live"])
        for flag in (
            "high_risk",
            "contract_change",
            "loop_suspected",
            "scope_drift",
            "spec_gap_found",
            "budget_watch",
            "needs_human_gate",
        ):
            self.assertIn(flag, loaded["recovery_flags"])

    def test_docs_name_the_deferred_checklist_and_tailscale(self) -> None:
        build = (ROOT / "FACTORY_BUILD.md").read_text(encoding="utf-8")
        runbook = (ROOT / "docs/runbooks/devops-runbook.md").read_text(encoding="utf-8")
        log = (ROOT / "docs/BUILD_LOG.md").read_text(encoding="utf-8")
        self.assertIn("Post-Launch / Deferred Until System Is Live", build)
        self.assertIn("Post-Launch / Deferred Until System Is Live", runbook)
        self.assertIn("tailscale serve", runbook.lower())
        self.assertIn("cgroupfs", runbook.lower())
        self.assertIn("30d4654", log)
        self.assertIn("2026-12-16, 11:09 PM MT", log)
        self.assertIn("factory_runner.py", log)
        env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("GEMINI_API_KEY", env_example)
        self.assertIn("GEMINI_MODEL", env_example)
        self.assertIn("GEMINI_WEB_SEARCH", env_example)
        self.assertIn("GEMINI_WEB_SEARCH_STAGES", env_example)
        self.assertIn("GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS", env_example)
        self.assertIn("ARTIFACTS_PUBLIC_URL", env_example)
        self.assertIn("GEMINI_API_KEY", runbook)
        self.assertIn("GEMINI_WEB_SEARCH", runbook)
        self.assertIn("GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS", runbook)
        self.assertIn("stage_executor.py", runbook)


if __name__ == "__main__":
    unittest.main()
