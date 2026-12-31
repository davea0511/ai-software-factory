"""Stage transitions, WIP, strikes, and the restore dry-run."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import httpx

from gatekeeper import (
    HUMAN_GATES,
    TRACKS,
    WIP_LIMITS,
    Gatekeeper,
    Settings,
    StateStore,
    TelegramClient,
    VikunjaClient,
    identify_stage,
    main,
)
from tests.support import git_stdout, git_subjects, init_repo, read_state, temporary_env

ROOT = Path(__file__).resolve().parents[1]


class StageMapTests(unittest.TestCase):
    def test_tracks_match_the_nine_step_boards(self) -> None:
        self.assertEqual(
            TRACKS["A"],
            (
                "01. Raw Concept & Thesis",
                "02. Market Landscape & Trends",
                "03. Market & Competitor Wide Scan",
                "04. Key Differentiator Stress-Test",
                "05. ICP & Pain-Point Validation",
                "06. Unit Economics & Pricing Stress-Test",
                "07. Technical Feasibility & Moat Audit",
                "08. Go-to-Market & Distribution Fit",
                "09. Risk, Legal & Compliance Gate",
                "10. Human Go/No-Go Review Gate",
                "11. Graduated to PRD / Archived",
            ),
        )
        self.assertEqual(
            TRACKS["B"],
            (
                "01. Backlog & Idea Intake",
                "02. Modular PRD Drafting",
                "03. Contract & Schema Lock",
                "04. Human Gate: Contract Sign-Off",
                "05. Sub-MVP Build Queue",
                "06. Automated Verification & QA",
                "07. Human Gate: Diff & Demo Review",
                "08. Merged & Deployed",
                "09. Mandatory Staging Gate Approval & Release",
            ),
        )
        self.assertEqual(WIP_LIMITS, {"05. Sub-MVP Build Queue": 2})
        self.assertEqual(
            HUMAN_GATES,
            {
                "10. Human Go/No-Go Review Gate",
                "04. Human Gate: Contract Sign-Off",
                "07. Human Gate: Diff & Demo Review",
                "09. Mandatory Staging Gate Approval & Release",
            },
        )
        self.assertEqual(identify_stage("5. Sub-MVP Build Queue"), ("B", "05. Sub-MVP Build Queue"))
        self.assertEqual(
            identify_stage("10. Human Go/No-Go Review Gate"),
            ("A", "10. Human Go/No-Go Review Gate"),
        )
        self.assertIsNone(identify_stage("Backlog"))


class TransitionTests(unittest.TestCase):
    def test_sqlite_wip_blocks_the_third_task_and_skips_placeholder_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            init_repo(repo)
            settings = Settings(
                state_db_path=str(Path(tmp) / "factory_state.db"),
                repo_root=str(repo),
                telegram_bot_token="CHANGE_ME",
                telegram_chat_id="99",
            )
            store = StateStore(settings.state_db_path)
            store.init()
            for task_id in (1, 2):
                store.upsert_task(
                    task_id,
                    title=f"queued {task_id}",
                    identifier=f"FEAT-{task_id}",
                    project_id=3,
                    track="B",
                    stage="05. Sub-MVP Build Queue",
                    bucket_id=8,
                )
            calls: list[str] = []

            def explode(request: httpx.Request) -> httpx.Response:
                calls.append(str(request.url))
                raise AssertionError("outbound call")

            http = httpx.Client(transport=httpx.MockTransport(explode))
            gate = Gatekeeper(
                settings,
                store,
                vikunja=VikunjaClient("http://127.0.0.1:3456/api/v1", "CHANGE_ME_token", http=http),
                telegram=TelegramClient("CHANGE_ME", "99", http=http),
            )
            result = gate.handle_task(
                {
                    "id": 3,
                    "title": "One too many",
                    "identifier": "FEAT-0003",
                    "project_id": 3,
                    "buckets": [{"id": 8, "title": "05. Sub-MVP Build Queue", "project_view_id": 2}],
                }
            )
            self.assertEqual(result.action, "wip_blocked")
            self.assertTrue(result.committed)
            self.assertEqual(result.telegram, "skipped")
            self.assertEqual(calls, [])
            state = read_state(repo)
            self.assertTrue(state["recovery_flags"]["needs_human_gate"])
            self.assertNotIn("active_task", state)
            row = store.get_task(3)
            self.assertIsNone(row["stage"])
            self.assertEqual(store.count_tasks("B", "05. Sub-MVP Build Queue", exclude_task_id=3), 2)
            gate.close()
            store.close()

    def test_human_gate_commits_project_state_and_sends_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            initial = init_repo(repo)
            settings = Settings(
                state_db_path=str(Path(tmp) / "factory_state.db"),
                repo_root=str(repo),
                telegram_bot_token="123456:unit",
                telegram_chat_id="77",
            )
            store = StateStore(settings.state_db_path)
            store.init()
            seen: list[bytes] = []

            def handler(request: httpx.Request) -> httpx.Response:
                seen.append(request.content)
                return httpx.Response(200, json={"ok": True})

            gate = Gatekeeper(
                settings,
                store,
                telegram=TelegramClient(
                    settings.telegram_bot_token,
                    settings.telegram_chat_id,
                    http=httpx.Client(transport=httpx.MockTransport(handler)),
                ),
            )
            result = gate.handle_task(
                {
                    "id": 9,
                    "title": "Needs a person",
                    "identifier": "FEAT-0009",
                    "project_id": 4,
                    "buckets": [{"id": 11, "title": "04. Human Gate: Contract Sign-Off"}],
                }
            )
            self.assertEqual(result.action, "advanced")
            self.assertEqual(result.telegram, "sent")
            self.assertEqual(len(seen), 1)
            self.assertIn(b"04. Human Gate: Contract Sign-Off", seen[0])
            state = read_state(repo)
            self.assertTrue(state["recovery_flags"]["needs_human_gate"])
            self.assertEqual(state["active_task"]["track"], "B")
            self.assertEqual(state["active_task"]["stage"], "04. Human Gate: Contract Sign-Off")
            self.assertEqual(state["pre_effort_sha"], initial)
            self.assertEqual(state["post_effort_sha"], git_stdout(repo, "rev-parse", "HEAD~1"))
            self.assertNotEqual(state["post_effort_utc"], "")
            subjects = git_subjects(repo)
            self.assertEqual(subjects[0], "factory: record post_effort_sha")
            self.assertIn("04. Human Gate: Contract Sign-Off", subjects[1])
            repeated = gate.handle_task(
                {
                    "id": 9,
                    "title": "Needs a person",
                    "identifier": "FEAT-0009",
                    "project_id": 4,
                    "buckets": [{"id": 11, "title": "04. Human Gate: Contract Sign-Off"}],
                }
            )
            self.assertEqual(repeated.action, "unchanged")
            self.assertEqual(len(seen), 1)
            gate.close()
            store.close()

    def test_record_strike_pauses_on_the_second_hit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            init_repo(repo)
            settings = Settings(
                state_db_path=str(Path(tmp) / "factory_state.db"),
                repo_root=str(repo),
                telegram_bot_token="",
                telegram_chat_id="",
            )
            store = StateStore(settings.state_db_path)
            store.init()
            gate = Gatekeeper(settings, store)
            self.assertEqual(gate.record_strike("unit failed"), 1)
            self.assertFalse(read_state(repo)["recovery_flags"]["needs_human_gate"])
            self.assertEqual(gate.record_strike("unit failed again"), 2)
            state = read_state(repo)
            self.assertTrue(state["recovery_flags"]["needs_human_gate"])
            self.assertEqual(state["active_milestone"]["strike_count"], 2)
            kinds = [row["alert_type"] for row in store.connect().execute("SELECT alert_type FROM gate_alerts ORDER BY id")]
            self.assertEqual(kinds, ["strike_1", "strike_2"])
            gate.close()
            store.close()


class ViewTaskCountTests(unittest.TestCase):
    def test_view_tasks_endpoint_treats_a_missing_tasks_key_as_empty(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.headers["authorization"], "Bearer unit-test-token")
            self.assertTrue(str(request.url).endswith("/projects/4/views/24/tasks"))
            return httpx.Response(
                200,
                json=[
                    {"id": 8, "title": "05. Sub-MVP Build Queue", "count": 0},
                    {"id": 12, "title": "01. Backlog & Idea Intake"},
                    {"id": 13, "title": "06. Automated Verification & QA", "tasks": [{"id": 1}, {"id": 2}]},
                ],
            )

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            "unit-test-token",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        self.assertEqual(client.bucket_task_count(4, 24, 8), 0)
        self.assertEqual(client.bucket_task_count(4, 24, 12), 0)
        self.assertEqual(client.bucket_task_count(4, 24, 13), 2)
        self.assertIsNone(client.bucket_task_count(4, 24, 99))
        client.close()


class VikunjaWriteTests(unittest.TestCase):
    def test_add_comment_puts_json_and_accepts_201(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(201, json={"id": 1, "comment": "saved"})

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            "unit-test-token",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        self.assertTrue(client.add_comment(3, "<p>Scan complete.</p>"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].method, "PUT")
        self.assertTrue(str(seen[0].url).endswith("/tasks/3/comments"))
        self.assertEqual(seen[0].headers["authorization"], "Bearer unit-test-token")
        self.assertEqual(seen[0].headers["content-type"], "application/json")
        self.assertEqual(json_body(seen[0]), {"comment": "<p>Scan complete.</p>"})
        client.close()

    def test_upload_attachment_puts_multipart_files_field(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"success": [{"id": 8}]})

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            "unit-test-token",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        self.assertTrue(client.upload_attachment(3, "stage.md", "# Write-up\n", "text/markdown"))
        self.assertEqual(seen[0].method, "PUT")
        self.assertTrue(str(seen[0].url).endswith("/tasks/3/attachments"))
        self.assertIn("multipart/form-data", seen[0].headers.get("content-type", ""))
        self.assertIn(b'name="files"', seen[0].content)
        self.assertIn(b"stage.md", seen[0].content)
        self.assertIn(b"# Write-up", seen[0].content)
        client.close()

    def test_comment_and_attachment_failures_are_secret_safe(self) -> None:
        token = "unit-secret-token-do-not-log"

        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url).endswith("/comments"):
                return httpx.Response(403, json={"message": f"denied {token}"})
            return httpx.Response(500, json={"message": f"boom {token}"})

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            token,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with self.assertLogs("gatekeeper", level="WARNING") as captured:
            self.assertFalse(client.add_comment(3, "<p>Hi</p>"))
            self.assertFalse(client.upload_attachment(3, "stage.md", "body"))
        joined = "\n".join(captured.output)
        self.assertIn("HTTP 403", joined)
        self.assertIn("HTTP 500", joined)
        self.assertNotIn(token, joined)
        client.close()

    def test_write_methods_skip_placeholder_credentials(self) -> None:
        def explode(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"vikunja should not be called: {request.url}")

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            "CHANGE_ME_token",
            http=httpx.Client(transport=httpx.MockTransport(explode)),
        )
        self.assertFalse(client.add_comment(3, "<p>Hi</p>"))
        self.assertFalse(client.upload_attachment(3, "stage.md", "body"))
        client.close()


class VerifyOnlyTests(unittest.TestCase):
    def test_verify_only_passes_and_does_not_print_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            init_repo(repo)
            db = Path(tmp) / "factory_state.db"
            store = StateStore(str(db))
            store.init()
            store.close()
            secret = "123456:do-not-print"
            with temporary_env(
                STATE_DB_PATH=str(db),
                REPO_ROOT=str(repo),
                TELEGRAM_BOT_TOKEN=secret,
                TELEGRAM_CHAT_ID="55",
                VIKUNJA_WEBHOOK_SECRET="also-hidden",
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = main(["--verify-only"])
            output = buf.getvalue()
            self.assertEqual(code, 0)
            self.assertIn("verify: ok", output)
            self.assertIn("telegram=configured", output)
            self.assertIn("gemini=skipped", output)
            self.assertNotIn(secret, output)
            self.assertNotIn("also-hidden", output)
            self.assertEqual(git_subjects(repo), ["init"])

    def test_verify_only_fails_when_the_db_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            init_repo(repo)
            with temporary_env(
                STATE_DB_PATH=str(Path(tmp) / "missing.db"),
                REPO_ROOT=str(repo),
                TELEGRAM_BOT_TOKEN="CHANGE_ME",
                TELEGRAM_CHAT_ID="CHANGE_ME",
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = main(["--verify-only"])
            self.assertEqual(code, 1)
            self.assertIn("missing state db", buf.getvalue())
            self.assertIn("telegram=skipped", buf.getvalue())
            self.assertIn("gemini=skipped", buf.getvalue())

    def test_cli_requires_verify_only(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            main([])
        self.assertEqual(raised.exception.code, 2)


def json_body(request: httpx.Request) -> dict:
    loaded = json.loads(request.content)
    if not isinstance(loaded, dict):
        raise AssertionError("expected a JSON object")
    return loaded


if __name__ == "__main__":
    unittest.main()
