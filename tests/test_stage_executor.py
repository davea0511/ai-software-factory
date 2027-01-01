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
from gatekeeper import HUMAN_GATES, Gatekeeper, Settings, StateStore, TelegramClient, VikunjaClient
from stage_executor import (
    EXECUTIVE_SUMMARY_END,
    EXECUTIVE_SUMMARY_START,
    STAGE_BRIEFS,
    TRACK_A_DISCOVERY_STAGES,
    GeminiClient,
    GeminiResult,
    GroundingSource,
    StageJob,
    build_prompt,
    gemini_from_settings,
    cap_outline_words,
    extract_executive_summary,
    format_sources_section,
    is_automated_stage,
    is_human_gate,
    outline_word_count,
    parse_grounding,
    parse_retry_after,
    public_artifact_url,
    render_vikunja_comment_html,
    retry_delay_seconds,
    web_search_enabled_for,
)
from backfill_artifact import parse_artifact_header
from stage_executor import publish_stage_writeup
from tests.support import close_app, init_repo, read_state, signed_headers, task_body, temporary_env

SECRET = "unit-test-webhook-secret"
GEMINI_KEY = "unit-gemini-key"


def gemini_ok(text: str, grounding: dict | None = None) -> httpx.Response:
    candidate: dict = {"content": {"parts": [{"text": text}], "role": "model"}}
    if grounding is not None:
        candidate["groundingMetadata"] = grounding
    return httpx.Response(200, json={"candidates": [candidate]})


SAMPLE_GROUNDING = {
    "webSearchQueries": ["neighborhood tool library competitors", "tool library pricing"],
    "groundingChunks": [
        {"web": {"uri": "https://example.test/tool-library", "title": "Community Tool Library"}},
        {"web": {"uri": "https://example.test/pricing", "title": "Pricing Page"}},
        {"web": {"uri": "https://example.test/tool-library", "title": "Duplicate"}},
        {"web": {"uri": "javascript:alert(1)", "title": "Bad"}},
    ],
}


class StageClassificationTests(unittest.TestCase):
    def test_human_gates_and_terminals_are_not_automated(self) -> None:
        for stage in HUMAN_GATES:
            self.assertTrue(is_human_gate(stage))
            self.assertFalse(is_automated_stage(stage))
        self.assertFalse(is_automated_stage("11. Graduated to PRD / Archived"))
        self.assertFalse(is_automated_stage("08. Merged & Deployed"))
        self.assertTrue(is_automated_stage("03. Market & Competitor Wide Scan"))
        self.assertTrue(is_automated_stage("02. Modular PRD Drafting"))
        self.assertEqual(set(STAGE_BRIEFS), {
            "01. Raw Concept & Thesis",
            "02. Market Landscape & Trends",
            "03. Market & Competitor Wide Scan",
            "04. Key Differentiator Stress-Test",
            "05. ICP & Pain-Point Validation",
            "06. Unit Economics & Pricing Stress-Test",
            "07. Technical Feasibility & Moat Audit",
            "08. Go-to-Market & Distribution Fit",
            "09. Risk, Legal & Compliance Gate",
            "01. Backlog & Idea Intake",
            "02. Modular PRD Drafting",
            "03. Contract & Schema Lock",
            "05. Sub-MVP Build Queue",
            "06. Automated Verification & QA",
        })

    def test_prompts_are_stage_specific_and_stop_before_human_gates(self) -> None:
        market = build_prompt(
            StageJob(1, "IDEA-1", "Neighborhood tool library", "", "A", "03. Market & Competitor Wide Scan"),
            [],
        )
        prd = build_prompt(
            StageJob(2, "FEAT-2", "Health check", "Need /healthz", "B", "02. Modular PRD Drafting"),
            [{"stage": "01. Backlog & Idea Intake", "summary": "Intake looks ready.", "output": ""}],
        )
        risk = build_prompt(
            StageJob(3, "IDEA-1", "Neighborhood tool library", "", "A", "09. Risk, Legal & Compliance Gate"),
            [],
        )
        self.assertIn("Scan the market and competitors", market)
        self.assertNotIn("Draft a modular PRD", market)
        self.assertIn("Draft a modular PRD", prd)
        self.assertIn("Need /healthz", prd)
        self.assertIn("Intake looks ready.", prd)
        self.assertIn("human review gate", risk)
        self.assertIn("10. Human Go/No-Go Review Gate", risk)
        self.assertIn(EXECUTIVE_SUMMARY_START, market)
        self.assertIn(EXECUTIVE_SUMMARY_END, market)
        self.assertIn("200 words or fewer", market)
        self.assertIn("Nested bullets are allowed", market)
        self.assertNotIn("Live web search is enabled", market)
        grounded = build_prompt(
            StageJob(1, "IDEA-1", "Neighborhood tool library", "", "A", "03. Market & Competitor Wide Scan"),
            [],
            web_search=True,
        )
        self.assertIn("Live web search is enabled", grounded)
        self.assertIn("Name real companies, products, and public prices", grounded)
        self.assertIn("Do not claim that you lack web access", grounded)
        self.assertNotIn("Live web search is enabled", prd)


class WebSearchConfigTests(unittest.TestCase):
    def test_search_defaults_on_for_track_a_discovery_and_off_elsewhere(self) -> None:
        settings = Settings()
        for stage in TRACK_A_DISCOVERY_STAGES:
            self.assertTrue(web_search_enabled_for(stage, settings), stage)
        self.assertFalse(web_search_enabled_for("02. Modular PRD Drafting", settings))
        self.assertFalse(web_search_enabled_for("10. Human Go/No-Go Review Gate", settings))
        self.assertFalse(web_search_enabled_for("01. Backlog & Idea Intake", settings))

    def test_global_toggle_and_stage_list_override_defaults(self) -> None:
        self.assertFalse(
            web_search_enabled_for(
                "03. Market & Competitor Wide Scan",
                Settings(gemini_web_search=False),
            )
        )
        limited = Settings(
            gemini_web_search=True,
            gemini_web_search_stages=("03. Market & Competitor Wide Scan",),
        )
        self.assertTrue(web_search_enabled_for("03. Market & Competitor Wide Scan", limited))
        self.assertFalse(web_search_enabled_for("01. Raw Concept & Thesis", limited))
        self.assertTrue(web_search_enabled_for("3. Market & Competitor Wide Scan", limited))


class GroundingCitationTests(unittest.TestCase):
    def test_parse_grounding_reads_titles_urls_and_queries(self) -> None:
        payload = {
            "candidates": [
                {
                    "content": {"parts": [{"text": "Scan."}]},
                    "groundingMetadata": SAMPLE_GROUNDING,
                }
            ]
        }
        sources, queries = parse_grounding(payload)
        self.assertEqual(
            sources,
            (
                GroundingSource("Community Tool Library", "https://example.test/tool-library"),
                GroundingSource("Pricing Page", "https://example.test/pricing"),
            ),
        )
        self.assertEqual(
            queries,
            ("neighborhood tool library competitors", "tool library pricing"),
        )

    def test_parse_grounding_accepts_snake_case_and_url_citations(self) -> None:
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": "Scan.",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://example.test/cite",
                                        "title": "Cited Page",
                                    }
                                ],
                            }
                        ]
                    },
                    "grounding_metadata": {
                        "web_search_queries": ["icp pain points"],
                        "grounding_chunks": [
                            {"web": {"uri": "https://example.test/chunk", "title": "Chunk"}}
                        ],
                    },
                }
            ]
        }
        sources, queries = parse_grounding(payload)
        self.assertEqual(
            [item.url for item in sources],
            ["https://example.test/chunk", "https://example.test/cite"],
        )
        self.assertEqual(queries, ("icp pain points",))

    def test_missing_grounding_is_handled_and_sources_section_is_optional(self) -> None:
        sources, queries = parse_grounding({"candidates": [{"content": {"parts": [{"text": "x"}]}}]})
        self.assertEqual(sources, ())
        self.assertEqual(queries, ())
        self.assertEqual(parse_grounding("nope"), ((), ()))
        self.assertEqual(format_sources_section(GeminiResult(True, "Scan.", "", "gemini-4-hydrogen")), "")
        empty_search = format_sources_section(
            GeminiResult(True, "Scan.", "", "gemini-4-hydrogen", web_search=True)
        )
        self.assertIn("## Sources", empty_search)
        self.assertIn("No live web sources were returned for this run.", empty_search)
        filled = format_sources_section(
            GeminiResult(
                True,
                "Scan.",
                "",
                "gemini-4-hydrogen",
                sources=(GroundingSource("Community Tool Library", "https://example.test/tool-library"),),
                search_queries=("tool library competitors",),
                web_search=True,
            )
        )
        self.assertIn("[Community Tool Library](https://example.test/tool-library)", filled)
        self.assertIn("Search queries: tool library competitors", filled)
        outline = extract_executive_summary(
            "SUMMARY: Scan complete.\n\n"
            f"{EXECUTIVE_SUMMARY_START}\n"
            "- Competitors listed.\n"
            f"{EXECUTIVE_SUMMARY_END}\n\n"
            "Full scan.\n\n"
            f"{filled}"
        )
        self.assertIn("- Competitors listed.", outline)
        self.assertNotIn("Community Tool Library", outline)
        self.assertLessEqual(outline_word_count(outline), 200)


class ExecutiveSummaryTests(unittest.TestCase):
    def test_delimited_outline_is_parsed_and_kept_under_200_words(self) -> None:
        text = (
            "SUMMARY: Scan complete.\n\n"
            f"{EXECUTIVE_SUMMARY_START}\n"
            "- Market is crowded.\n"
            "  - Two incumbents own distribution.\n"
            "- Gap is local inventory sharing.\n"
            f"{EXECUTIVE_SUMMARY_END}\n\n"
            "## Deliverable\nLong write-up."
        )
        outline = extract_executive_summary(text)
        self.assertIn("- Market is crowded.", outline)
        self.assertIn("  - Two incumbents own distribution.", outline)
        self.assertIn("- Gap is local inventory sharing.", outline)
        self.assertNotIn("Long write-up.", outline)
        self.assertLessEqual(outline_word_count(outline), 200)

    def test_missing_section_falls_back_to_opening_summary(self) -> None:
        text = (
            "SUMMARY: ICP is neighborhood librarians.\n\n"
            "They lose tools because checkout is informal. "
            "A shared catalog would make returns visible.\n\n"
            "Later sections go into pricing."
        )
        outline = extract_executive_summary(text)
        self.assertTrue(outline.startswith("- ICP is neighborhood librarians."))
        self.assertIn("checkout is informal", outline)
        self.assertLessEqual(outline_word_count(outline), 200)

    def test_word_cap_does_not_cut_mid_word_or_drop_bullet_markers(self) -> None:
        words = [f"word{i}" for i in range(1, 261)]
        outline = "- " + " ".join(words[:80]) + "\n- " + " ".join(words[80:160]) + "\n- " + " ".join(words[160:])
        capped = cap_outline_words(outline, 200)
        self.assertLessEqual(outline_word_count(capped), 200)
        self.assertGreaterEqual(outline_word_count(capped), 190)
        for line in capped.splitlines():
            self.assertTrue(line.startswith("- "))
            self.assertFalse(line.endswith("wor"))
        self.assertNotIn("word260", capped)
        extracted = extract_executive_summary(
            "SUMMARY: Too long.\n\n"
            f"{EXECUTIVE_SUMMARY_START}\n{outline}\n{EXECUTIVE_SUMMARY_END}\n"
        )
        self.assertLessEqual(outline_word_count(extracted), 200)

    def test_comment_html_nests_escapes_and_includes_or_omits_the_link(self) -> None:
        outline = "- Thesis holds.\n  - Risk is <script>alert(1)</script> demand.\n- Next is a market scan."
        with_link = render_vikunja_comment_html(
            identifier="IDEA-0003",
            stage="01. Raw Concept & Thesis",
            outline=outline,
            artifact_url="https://example.test/artifacts/track-a/IDEA-0003/01.-raw-concept---thesis.md",
        )
        self.assertIn("<h3>Executive Summary: IDEA-0003 — 01. Raw Concept &amp; Thesis</h3>", with_link)
        self.assertIn("<ul><li>Thesis holds.<ul><li>Risk is &lt;script&gt;alert(1)&lt;/script&gt; demand.</li></ul></li>", with_link)
        self.assertIn(
            '<p>Read the <a href="https://example.test/artifacts/track-a/IDEA-0003/01.-raw-concept---thesis.md">full write-up</a> for complete details.</p>',
            with_link,
        )
        self.assertIn("The complete raw Markdown file is attached to this card.", with_link)
        self.assertIn("Factory stage write-up: 01. Raw Concept &amp; Thesis", with_link)
        self.assertNotIn("<script>", with_link)
        without_link = render_vikunja_comment_html(
            identifier="IDEA-0003",
            stage="01. Raw Concept & Thesis",
            outline=outline,
            artifact_url=None,
        )
        self.assertNotIn("full write-up", without_link)
        self.assertNotIn("complete details", without_link)
        self.assertNotIn("<a href=", without_link)
        self.assertIn("The complete raw Markdown file is attached to this card.", without_link)

    def test_public_artifact_url_encodes_segments_and_omits_placeholders(self) -> None:
        root = Path("/tmp/artifacts")
        path = root / "track-a" / "IDEA 3" / "01. stage.md"
        settings = Settings(artifacts_public_url="https://thetick.tail68a304.ts.net:8443/artifacts")
        url = public_artifact_url(settings, root, path)
        self.assertEqual(
            url,
            "https://thetick.tail68a304.ts.net:8443/artifacts/track-a/IDEA%203/01.%20stage.md",
        )
        self.assertIsNone(public_artifact_url(Settings(artifacts_public_url=""), root, path))
        self.assertIsNone(
            public_artifact_url(Settings(artifacts_public_url="CHANGE_ME_artifacts_public_url"), root, path)
        )


class BackfillHelperTests(unittest.TestCase):
    def test_header_parser_and_skip_existing_comment(self) -> None:
        ident, stage = parse_artifact_header("# IDEA-0003 — 01. Raw Concept & Thesis\n\nBody.\n")
        self.assertEqual(ident, "IDEA-0003")
        self.assertEqual(stage, "01. Raw Concept & Thesis")
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(f"{request.method} {request.url.path}")
            if request.method == "GET" and str(request.url).endswith("/comments"):
                return httpx.Response(
                    200,
                    json=[{"comment": "<p>Factory stage write-up: 01. Raw Concept & Thesis</p>"}],
                )
            if request.method == "GET" and str(request.url).endswith("/attachments"):
                return httpx.Response(200, json=[{"file": {"name": "01.-raw-concept---thesis.md"}}])
            raise AssertionError(f"unexpected write during skip: {request.method} {request.url}")

        client = VikunjaClient(
            "http://vikunja.test/api/v1",
            "unit-vikunja-token",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "01.-raw-concept---thesis.md"
            path.write_text("# IDEA-0003 — 01. Raw Concept & Thesis\n\nSUMMARY: Ready.\n", encoding="utf-8")
            notes = publish_stage_writeup(
                client,
                task_id=3,
                identifier="IDEA-0003",
                stage="01. Raw Concept & Thesis",
                artifact_text=path.read_text(encoding="utf-8"),
                artifact_path=path,
                settings=Settings(),
                artifacts_root=Path(tmp),
                skip_existing=True,
            )
        self.assertEqual(notes, [])
        self.assertTrue(any(item.startswith("GET ") and item.endswith("/comments") for item in calls))
        self.assertFalse(any(item.startswith("PUT ") for item in calls))
        client.close()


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
        self.assertNotIn("tools", body)
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 4096)
        client.close()

    def test_web_search_sends_google_search_tool_and_reads_sources(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return gemini_ok("SUMMARY: Live scan complete.\nNamed real competitors.", SAMPLE_GROUNDING)

        client = GeminiClient(
            GEMINI_KEY,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )
        result = client.generate("scan the market", web_search=True)
        self.assertTrue(result.ok)
        self.assertTrue(result.web_search)
        self.assertEqual(result.sources[0].url, "https://example.test/tool-library")
        self.assertEqual(result.search_queries[0], "neighborhood tool library competitors")
        body = json.loads(seen[0].content)
        self.assertEqual(body["tools"], [{"google_search": {}}])
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 32768)
        client.close()

    def test_web_search_max_output_tokens_respects_env_override(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return gemini_ok("SUMMARY: Live scan complete.\nNamed real competitors.", SAMPLE_GROUNDING)

        with temporary_env(
            GEMINI_API_KEY=GEMINI_KEY,
            GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS="16384",
        ):
            settings = Settings.from_env()
            client = gemini_from_settings(
                settings,
                http=httpx.Client(transport=httpx.MockTransport(handler)),
            )
            search_result = client.generate("scan the market", web_search=True)
            plain_result = client.generate("draft the prd", web_search=False)
            client.close()

        self.assertTrue(search_result.ok)
        self.assertTrue(plain_result.ok)
        self.assertEqual(len(seen), 2)
        search_body = json.loads(seen[0].content)
        plain_body = json.loads(seen[1].content)
        self.assertEqual(search_body["generationConfig"]["maxOutputTokens"], 16384)
        self.assertEqual(plain_body["generationConfig"]["maxOutputTokens"], 4096)
        self.assertEqual(search_body["tools"], [{"google_search": {}}])
        self.assertNotIn("tools", plain_body)

    def test_web_search_retries_keep_the_google_search_tool(self) -> None:
        calls = {"n": 0}
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            bodies.append(json.loads(request.content))
            if calls["n"] == 1:
                return httpx.Response(503, json={"error": {"message": "try later"}})
            return gemini_ok("SUMMARY: recovered with search.\nDone.", SAMPLE_GROUNDING)

        client = GeminiClient(
            GEMINI_KEY,
            http=httpx.Client(transport=httpx.MockTransport(handler)),
            sleeper=lambda _delay: None,
            rng=_FixedRandom(1.0),
        )
        result = client.generate("scan", web_search=True)
        self.assertTrue(result.ok)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(bodies[0]["tools"], [{"google_search": {}}])
        self.assertEqual(bodies[1]["tools"], [{"google_search": {}}])
        self.assertEqual(bodies[0]["generationConfig"]["maxOutputTokens"], 32768)
        self.assertEqual(bodies[1]["generationConfig"]["maxOutputTokens"], 32768)
        self.assertEqual(result.sources[1].title, "Pricing Page")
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
                stage="03. Market & Competitor Wide Scan",
                project_id=3,
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["action"], "advanced")
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(len(seen["gemini"]), 1)
            prompt = json.loads(seen["gemini"][0].content)["contents"][0]["parts"][0]["text"]
            self.assertIn("03. Market & Competitor Wide Scan", prompt)
            self.assertIn("Neighborhood tool library", prompt)
            self.assertIn("Scan the market and competitors", prompt)
            self.assertIn("Live web search is enabled", prompt)
            gemini_body = json.loads(seen["gemini"][0].content)
            self.assertEqual(gemini_body["tools"], [{"google_search": {}}])
            run = app.state.store.latest_stage_run(11, "03. Market & Competitor Wide Scan")
            self.assertIsNotNone(run)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["summary"], "Scan complete.")
            artifact = Path(run["artifact_path"])
            self.assertTrue(artifact.is_file())
            self.assertIn("Competitors listed.", artifact.read_text(encoding="utf-8"))
            self.assertTrue(any(b"Scan complete." in item for item in seen["telegram"]))
            state = read_state(repo)
            self.assertEqual(state["active_task"]["stage"], "03. Market & Competitor Wide Scan")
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
            gemini_body = json.loads(seen["gemini"][0].content)
            prompt = gemini_body["contents"][0]["parts"][0]["text"]
            self.assertIn("Draft a modular PRD", prompt)
            self.assertIn("FEAT-0022", prompt)
            self.assertNotIn("Live web search is enabled", prompt)
            self.assertNotIn("tools", gemini_body)
            run = app.state.store.latest_stage_run(22)
            self.assertEqual(run["status"], "succeeded")
            self.assertEqual(run["track"], "B")
            self.assertTrue(Path(run["artifact_path"]).is_file())
            self.assertEqual(read_state(repo)["active_task"]["track"], "B")
            close_app(app)

    def test_human_gates_do_not_call_gemini_and_do_not_auto_advance(self) -> None:
        cases = (
            (31, "A", "10. Human Go/No-Go Review Gate", 3),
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
            body = task_body(stage="03. Market & Competitor Wide Scan", identifier="IDEA-0061", task_id=61)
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
            body = task_body(stage="07. Technical Feasibility & Moat Audit", identifier="IDEA-0070", task_id=70)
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
            first = task_body(stage="05. ICP & Pain-Point Validation", when="2026-12-16T20:00:00Z")
            again = task_body(stage="05. ICP & Pain-Point Validation", when="2026-12-16T20:05:00Z")
            with TestClient(app) as client:
                one = client.post("/webhooks/vikunja", content=first, headers=signed_headers(SECRET, first))
                self.assertTrue(app.state.stage_worker.wait_idle())
                two = client.post("/webhooks/vikunja", content=again, headers=signed_headers(SECRET, again))
            self.assertEqual(one.json()["action"], "advanced")
            self.assertEqual(two.json()["action"], "unchanged")
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(len(seen["gemini"]), 1)
            close_app(app)

    def test_success_posts_comment_and_attaches_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vikunja_calls: list[httpx.Request] = []
            gemini_text = (
                "SUMMARY: Scan complete.\n\n"
                "<<<EXECUTIVE_SUMMARY>>>\n"
                "- Competitors listed.\n"
                "  - Local gap remains.\n"
                "<<<END_EXECUTIVE_SUMMARY>>>\n\n"
                "Full scan."
            )

            def handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "generativelanguage.googleapis.com" in url:
                    return gemini_ok(gemini_text)
                if "api.telegram.org" in url:
                    return httpx.Response(200, json={"ok": True})
                vikunja_calls.append(request)
                if request.method == "PUT" and url.endswith("/comments"):
                    return httpx.Response(201, json={"id": 9, "comment": "saved"})
                if request.method == "PUT" and url.endswith("/attachments"):
                    return httpx.Response(200, json={"success": [{"id": 4}]})
                raise AssertionError(f"unexpected outbound call: {request.method} {url}")

            app, _repo, _seen = self._app(
                Path(tmp),
                handler=handler,
                vikunja_url="http://vikunja.test/api/v1",
                vikunja_token="unit-vikunja-token",
                artifacts_public_url="https://thetick.tail68a304.ts.net:8443/artifacts",
            )
            body = task_body(
                task_id=11,
                identifier="IDEA-0011",
                title="Neighborhood tool library",
                stage="03. Market & Competitor Wide Scan",
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            run = app.state.store.latest_stage_run(11)
            self.assertEqual(run["status"], "succeeded")
            self.assertTrue(Path(run["artifact_path"]).is_file())
            methods = [(item.method, str(item.url)) for item in vikunja_calls]
            self.assertTrue(any(method == "PUT" and url.endswith("/tasks/11/comments") for method, url in methods))
            self.assertTrue(any(method == "PUT" and url.endswith("/tasks/11/attachments") for method, url in methods))
            comment_req = next(item for item in vikunja_calls if str(item.url).endswith("/comments"))
            self.assertEqual(comment_req.headers["authorization"], "Bearer unit-vikunja-token")
            payload = json.loads(comment_req.content)
            self.assertIn("Competitors listed.", payload["comment"])
            self.assertIn("<ul>", payload["comment"])
            self.assertIn("Executive Summary:", payload["comment"])
            self.assertIn("full write-up", payload["comment"])
            self.assertIn("complete details", payload["comment"])
            self.assertIn("The complete raw Markdown file is attached to this card.", payload["comment"])
            self.assertIn("/artifacts/track-a/IDEA-0011/", payload["comment"])
            attach_req = next(item for item in vikunja_calls if str(item.url).endswith("/attachments"))
            self.assertIn("multipart/form-data", attach_req.headers.get("content-type", ""))
            self.assertIn(b'name="files"', attach_req.content)
            self.assertIn(b"Full scan.", attach_req.content)
            self.assertNotIn("example.test/tool-library", payload["comment"])
            close_app(app)

    def test_track_a_search_appends_sources_and_keeps_executive_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vikunja_calls: list[httpx.Request] = []
            gemini_text = (
                "SUMMARY: Scan complete.\n\n"
                "<<<EXECUTIVE_SUMMARY>>>\n"
                "- Competitors listed.\n"
                "  - Local gap remains.\n"
                "<<<END_EXECUTIVE_SUMMARY>>>\n\n"
                "Full scan of current competitors."
            )

            def handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "generativelanguage.googleapis.com" in url:
                    return gemini_ok(gemini_text, SAMPLE_GROUNDING)
                if "api.telegram.org" in url:
                    return httpx.Response(200, json={"ok": True})
                vikunja_calls.append(request)
                if request.method == "PUT" and url.endswith("/comments"):
                    return httpx.Response(201, json={"id": 9, "comment": "saved"})
                if request.method == "PUT" and url.endswith("/attachments"):
                    return httpx.Response(200, json={"success": [{"id": 4}]})
                raise AssertionError(f"unexpected outbound call: {request.method} {url}")

            app, _repo, _seen = self._app(
                Path(tmp),
                handler=handler,
                vikunja_url="http://vikunja.test/api/v1",
                vikunja_token="unit-vikunja-token",
                artifacts_public_url="https://thetick.tail68a304.ts.net:8443/artifacts",
            )
            body = task_body(
                task_id=13,
                identifier="IDEA-0013",
                title="Neighborhood tool library",
                stage="03. Market & Competitor Wide Scan",
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            run = app.state.store.latest_stage_run(13)
            artifact = Path(run["artifact_path"]).read_text(encoding="utf-8")
            self.assertIn("## Sources", artifact)
            self.assertIn("[Community Tool Library](https://example.test/tool-library)", artifact)
            self.assertIn("[Pricing Page](https://example.test/pricing)", artifact)
            comment_req = next(item for item in vikunja_calls if str(item.url).endswith("/comments"))
            payload = json.loads(comment_req.content)
            self.assertIn("Competitors listed.", payload["comment"])
            self.assertIn("Executive Summary:", payload["comment"])
            self.assertIn("full write-up", payload["comment"])
            self.assertIn("The complete raw Markdown file is attached to this card.", payload["comment"])
            self.assertNotIn("Community Tool Library", payload["comment"])
            attach_req = next(item for item in vikunja_calls if str(item.url).endswith("/attachments"))
            self.assertIn(b"## Sources", attach_req.content)
            close_app(app)

    def test_web_search_can_be_disabled_for_a_track_a_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _repo, seen = self._app(
                Path(tmp),
                gemini_text="SUMMARY: Scan complete.\nCompetitors listed.",
                gemini_web_search=False,
            )
            body = task_body(task_id=14, identifier="IDEA-0014", stage="03. Market & Competitor Wide Scan")
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            gemini_body = json.loads(seen["gemini"][0].content)
            prompt = gemini_body["contents"][0]["parts"][0]["text"]
            self.assertNotIn("tools", gemini_body)
            self.assertNotIn("Live web search is enabled", prompt)
            artifact = Path(app.state.store.latest_stage_run(14)["artifact_path"]).read_text(encoding="utf-8")
            self.assertNotIn("## Sources", artifact)
            close_app(app)

    def test_search_without_grounding_metadata_still_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, _repo, seen = self._app(
                Path(tmp),
                gemini_text="SUMMARY: Scan complete.\nCompetitors listed.",
            )
            body = task_body(task_id=15, identifier="IDEA-0015", stage="03. Market & Competitor Wide Scan")
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertEqual(json.loads(seen["gemini"][0].content)["tools"], [{"google_search": {}}])
            run = app.state.store.latest_stage_run(15)
            self.assertEqual(run["status"], "succeeded")
            artifact = Path(run["artifact_path"]).read_text(encoding="utf-8")
            self.assertIn("## Sources", artifact)
            self.assertIn("No live web sources were returned for this run.", artifact)
            close_app(app)

    def test_vikunja_comment_or_attachment_failure_keeps_the_succeeded_stage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            telegram: list[bytes] = []

            def handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "generativelanguage.googleapis.com" in url:
                    return gemini_ok("SUMMARY: Scan complete.\nCompetitors listed.")
                if "api.telegram.org" in url:
                    telegram.append(request.content)
                    return httpx.Response(200, json={"ok": True})
                if url.endswith("/comments"):
                    return httpx.Response(403, json={"message": "denied unit-vikunja-token"})
                if url.endswith("/attachments"):
                    return httpx.Response(500, json={"message": "nope"})
                raise AssertionError(f"unexpected outbound call: {request.method} {url}")

            app, _repo, _seen = self._app(
                Path(tmp),
                handler=handler,
                vikunja_url="http://vikunja.test/api/v1",
                vikunja_token="unit-vikunja-token",
            )
            body = task_body(task_id=12, identifier="IDEA-0012", stage="03. Market & Competitor Wide Scan")
            with self.assertLogs("stage_executor", level="WARNING") as captured:
                with TestClient(app) as client:
                    response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
                self.assertEqual(response.status_code, 202)
                self.assertTrue(app.state.stage_worker.wait_idle())
            run = app.state.store.latest_stage_run(12)
            self.assertEqual(run["status"], "succeeded")
            artifact = Path(run["artifact_path"])
            self.assertTrue(artifact.is_file())
            self.assertIn("Competitors listed.", artifact.read_text(encoding="utf-8"))
            joined = "\n".join(captured.output)
            self.assertIn("vikunja comment failed", joined)
            self.assertIn("vikunja attachment failed", joined)
            self.assertNotIn("unit-vikunja-token", joined)
            alert = b"\n".join(telegram)
            self.assertIn(b"Vikunja comment failed.", alert)
            self.assertIn(b"Vikunja attachment failed.", alert)
            self.assertNotIn(b"unit-vikunja-token", alert)
            close_app(app)

    def test_risk_stage_success_tells_telegram_the_human_gate_is_next(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, repo, seen = self._app(Path(tmp), gemini_text="SUMMARY: Risks listed.\nNo blocker found.")
            body = task_body(
                task_id=80,
                identifier="IDEA-0080",
                title="Neighborhood tool library",
                stage="09. Risk, Legal & Compliance Gate",
            )
            with TestClient(app) as client:
                response = client.post("/webhooks/vikunja", content=body, headers=signed_headers(SECRET, body))
            self.assertEqual(response.status_code, 202)
            self.assertTrue(app.state.stage_worker.wait_idle())
            self.assertTrue(any(b"human gate" in item.lower() for item in seen["telegram"]))
            self.assertTrue(any(b"10. Human Go/No-Go Review Gate" in item for item in seen["telegram"]))
            state = read_state(repo)
            self.assertEqual(state["active_task"]["stage"], "09. Risk, Legal & Compliance Gate")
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
        vikunja_url: str = "",
        vikunja_token: str = "",
        artifacts_public_url: str = "",
        gemini_web_search: bool = True,
        gemini_web_search_stages: tuple[str, ...] = (),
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
            vikunja_api_url=vikunja_url,
            vikunja_api_token=vikunja_token,
            artifacts_public_url=artifacts_public_url,
            gemini_web_search=gemini_web_search,
            gemini_web_search_stages=gemini_web_search_stages,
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
        vikunja_http = httpx.Client(transport=httpx.MockTransport(handler or default_handler))
        store = StateStore(settings.state_db_path)
        gate = Gatekeeper(
            settings,
            store,
            vikunja=VikunjaClient(settings.vikunja_api_url, settings.vikunja_api_token, http=vikunja_http),
            telegram=TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id, http=telegram_http),
        )
        gemini = GeminiClient(
            settings.gemini_api_key,
            settings.gemini_model,
            http=gemini_http,
            sleeper=lambda _delay: None,
        )
        app = create_app(settings, gate, gemini=gemini)
        app.state._test_http = (gemini_http, telegram_http, vikunja_http)
        return app, repo, seen
