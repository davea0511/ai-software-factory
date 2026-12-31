"""Gemini stage execution for Track A and Track B.

Imported by ``factory_runner.py``. A verified Vikunja webhook still returns
HTTP 202 after the gatekeeper records the move. Automated AI stages then run
in a background worker so the webhook is not held open for the model call.

Human gates are never executed here. After a successful stage the worker may
post a comment and attach the markdown write-up. It never moves a Vikunja
card or advances ``PROJECT_STATE.yaml`` past a gate (ADR-001).
"""

from __future__ import annotations

import html
import json
import logging
import os
import random
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import httpx

from gatekeeper import (
    HUMAN_GATES,
    TRACKS,
    SendResult,
    Settings,
    StateStore,
    TelegramClient,
    VikunjaClient,
    identify_stage,
    is_placeholder,
    utc_now,
)

logger = logging.getLogger("stage_executor")

GEMINI_API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_MAX_ATTEMPTS = 4
DEFAULT_GEMINI_RETRY_BASE_DELAY = 1.0
DEFAULT_GEMINI_RETRY_MAX_DELAY = 16.0
DEFAULT_GEMINI_MAX_OUTPUT_TOKENS = 4096
DEFAULT_GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS = 32768
MAX_GEMINI_ATTEMPTS = 8
TRANSIENT_GEMINI_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
GEMINI_WEB_SEARCH_TIMEOUT = 120.0
MAX_GROUNDING_SOURCES = 20
OUTPUT_LIMIT = 100_000
SUMMARY_LIMIT = 400
TELEGRAM_LIMIT = 900
EXECUTIVE_SUMMARY_WORD_LIMIT = 200
EXECUTIVE_SUMMARY_START = "<<<EXECUTIVE_SUMMARY>>>"
EXECUTIVE_SUMMARY_END = "<<<END_EXECUTIVE_SUMMARY>>>"
COMMENT_MARKER_PREFIX = "Factory stage write-up:"

TERMINAL_STAGES = {
    "11. Graduated to PRD / Archived",
    "08. Merged & Deployed",
}

# Automated Track A discovery columns. Human gates and Track B stay off
# unless GEMINI_WEB_SEARCH_STAGES names them.
TRACK_A_DISCOVERY_STAGES = (
    "01. Raw Concept & Thesis",
    "02. Market Landscape & Trends",
    "03. Market & Competitor Wide Scan",
    "04. Key Differentiator Stress-Test",
    "05. ICP & Pain-Point Validation",
    "06. Unit Economics & Pricing Stress-Test",
    "07. Technical Feasibility & Moat Audit",
    "08. Go-to-Market & Distribution Fit",
    "09. Risk, Legal & Compliance Gate",
)
DEFAULT_WEB_SEARCH_STAGES = frozenset(TRACK_A_DISCOVERY_STAGES)

# Stage-specific work. Keys are the canonical titles from ``TRACKS``.
STAGE_BRIEFS: dict[str, str] = {
    "01. Raw Concept & Thesis": (
        "Clarify the raw concept. State the thesis, the problem, who it is for, "
        "and the riskiest assumption. List what must be true for the idea to deserve a market scan."
    ),
    "02. Market Landscape & Trends": (
        "Map the market landscape before the competitor scan. Cover value-chain players "
        "beyond direct competitors: suppliers, channels, partners, complementors, and platform owners. "
        "Estimate TAM, SAM, and SOM with the method and sources, and keep sourced figures separate from guesses. "
        "List demand signals and demand drivers. List related and emerging technologies and whether each could help or disrupt. "
        "List dependencies and contingency factors: hardware, software or platform, economic, political, and regulatory or legal. "
        "For every factor give a trend (Growing, Stable, Shrinking, or Unknown), evidence with sources, and confidence (high, medium, or low). "
        "For each dependency note the impact if it shifts and a possible mitigation. "
        "Hand competitors to the next stage, which goes deeper on competitors."
    ),
    "03. Market & Competitor Wide Scan": (
        "Scan the market and competitors. Name the category, real current competitors "
        "and substitutes, public pricing when it is available, and the gaps a new "
        "entrant could occupy. Separate evidence from guesses. "
        "Collect structured competitor pricing and write a competitive pricing analysis "
        "with N, low, high, mean, and median separately for each pricing basis. "
        "Never mix one-time project prices with recurring monthly prices. "
        "Split the analysis by product-type or "
        "market-segment group when those groups have a tighter price spread than the "
        "combined pool. Show actual numbers for up to 5 featured competitors: the 3 "
        "largest companies when size is known, the highest-priced competitor, and the "
        "lowest-priced competitor. If size is unknown, say so and do not label anyone "
        "largest. For each featured competitor include the company name, an executive "
        "summary of the company, the product, the value proposition, estimated market "
        "cap, estimated revenue, employee count, funding, and the target customer."
    ),
    "04. Key Differentiator Stress-Test": (
        "Take a challenger role. Evaluate whether the expected key differentiators would have the desired impact. "
        "Use differentiators stated in Stage 01, the PRD, or the analysis focus, and propose others from the landscape and competitor gaps. "
        "For each one, name the type, the assumptions it depends on, historical analogs with sources and lessons, and a trend check against Stage 02 market factors and Stage 03 feature trends. "
        "For each assumption give a verdict (supported, unsupported, or unknown), evidence, and confidence. "
        "For each unverified assumption, prefer existing data, otherwise a data-collection method, otherwise a quick MVP in a small ecosystem with scope, success metric, time, and cost. "
        "Give an overall impact rating and a recommendation: keep, strengthen, replace, or drop. "
        "Suggest additional or alternative differentiators worth testing. Do not start an MVP. A person decides that at the gate."
    ),
    "05. ICP & Pain-Point Validation": (
        "Define the ideal customer profile and the painful jobs-to-be-done. "
        "Say how the pain would be validated and what would falsify the ICP."
    ),
    "06. Unit Economics & Pricing Stress-Test": (
        "Stress-test pricing and unit economics. Cover willingness to pay, current "
        "competitor or substitute prices, cost to serve, gross margin, and the "
        "conditions under which the model breaks."
    ),
    "07. Technical Feasibility & Moat Audit": (
        "Audit technical feasibility and defensibility. Note build complexity, "
        "dependencies, data or distribution moats, and the cheapest proof."
    ),
    "08. Go-to-Market & Distribution Fit": (
        "Propose a go-to-market path. Name the first channel, the buyer, the offer, "
        "and why that channel fits this ICP."
    ),
    "09. Risk, Legal & Compliance Gate": (
        "List material product, legal, privacy, and compliance risks, including "
        "current rules that apply to this product and market. "
        "Flag anything that should block a human Go/No-Go. This is analysis, not legal advice."
    ),
    "01. Backlog & Idea Intake": (
        "Triage the intake card. Restate the request, the user outcome, open questions, "
        "and whether it is ready for a modular PRD."
    ),
    "02. Modular PRD Drafting": (
        "Draft a modular PRD: problem, users, scope, non-goals, acceptance criteria, "
        "and the smallest shippable slice. Keep it implementable."
    ),
    "03. Contract & Schema Lock": (
        "Propose the contract and schema lock: entities, invariants, API or file "
        "boundaries, and what must stay frozen before a human signs off. Do not edit frozen contracts."
    ),
    "05. Sub-MVP Build Queue": (
        "Write a bounded Sub-MVP build brief: allowed paths, acceptance checks, "
        "and the handoff the cloud coding lane should execute. Do not claim that code was written or merged."
    ),
    "06. Automated Verification & QA": (
        "Produce a verification report against the factory gate "
        "(`npx tsc --noEmit && npm run test:contracts && npm run test:unit`). "
        "List what must pass, likely failure modes, and residual risk. Do not invent test results."
    ),
}

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_BULLET_LINE = re.compile(r"^(\s*)([-*•]|\d+[.)])\s+(.*\S.*)$")
_EXEC_HEADING = re.compile(r"^#{1,3}\s*executive summary\s*$", re.IGNORECASE)
_MD_HEADING = re.compile(r"^#{1,6}\s+\S")
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True)
class StageJob:
    task_id: int
    identifier: str
    title: str
    description: str
    track: str
    stage: str


@dataclass(frozen=True)
class GroundingSource:
    title: str
    url: str


@dataclass(frozen=True)
class GeminiResult:
    ok: bool
    text: str
    error: str
    model: str
    sources: tuple[GroundingSource, ...] = ()
    search_queries: tuple[str, ...] = ()
    web_search: bool = False


def is_human_gate(stage: str | None) -> bool:
    return bool(stage) and stage in HUMAN_GATES


def is_terminal_stage(stage: str | None) -> bool:
    return bool(stage) and stage in TERMINAL_STAGES


def is_automated_stage(stage: str | None) -> bool:
    if not stage or is_human_gate(stage) or is_terminal_stage(stage):
        return False
    return stage in STAGE_BRIEFS


def web_search_stages_for(settings: Settings) -> frozenset[str]:
    if settings.gemini_web_search_stages:
        return frozenset(settings.gemini_web_search_stages)
    return DEFAULT_WEB_SEARCH_STAGES


def web_search_enabled_for(stage: str | None, settings: Settings) -> bool:
    if not stage or not settings.gemini_web_search:
        return False
    wanted = web_search_stages_for(settings)
    if stage in wanted:
        return True
    identified = identify_stage(stage)
    return bool(identified) and identified[1] in wanted


def next_stage(track: str | None, stage: str | None) -> str | None:
    if not track or not stage or track not in TRACKS:
        return None
    stages = TRACKS[track]
    try:
        index = stages.index(stage)
    except ValueError:
        return None
    if index + 1 >= len(stages):
        return None
    return stages[index + 1]


def artifacts_dir_for(settings: Settings) -> Path:
    if settings.artifacts_dir and not is_placeholder(settings.artifacts_dir):
        return Path(settings.artifacts_dir)
    return Path(settings.state_db_path).expanduser().resolve().parent / "artifacts"


def build_prompt(job: StageJob, prior: list[dict[str, str]], *, web_search: bool = False) -> str:
    brief = STAGE_BRIEFS.get(job.stage, "Complete the work required by this factory stage.")
    lines = [
        "You are the Leanative factory stage worker.",
        "Produce the deliverable for the current Kanban stage.",
        "Do not move cards, do not approve human gates, and do not claim a deploy happened.",
        "Start with one line: SUMMARY: <one sentence>.",
        "Then write an executive summary outline of 200 words or fewer.",
        "Use bullets. Nested bullets are allowed when they make the outline clearer.",
        "Wrap that outline exactly between these two delimiter lines, with no extra heading:",
        EXECUTIVE_SUMMARY_START,
        "- first point",
        "  - nested detail if needed",
        EXECUTIVE_SUMMARY_END,
        "Then write the full stage deliverable in markdown.",
        "",
        f"Track: {job.track}",
        f"Stage: {job.stage}",
        f"Task: {job.identifier}",
        f"Title: {job.title or '(untitled)'}",
    ]
    if job.description.strip():
        lines.extend(["", "Card description:", job.description.strip()[:4000]])
    if prior:
        lines.extend(["", "Prior successful stage outputs for this task:"])
        for item in prior[-6:]:
            snippet = (item.get("summary") or item.get("output") or "").strip()
            lines.append(f"- {item.get('stage')}: {snippet[:500]}")
    lines.extend(["", "Stage assignment:", brief])
    from gatekeeper import stage_key

    key = stage_key(job.stage)
    if job.track == "A" and key in {
        "raw_concept",
        "market_landscape",
        "competitor_scan",
        "differentiator",
        "icp",
        "unit_economics",
        "technical_feasibility",
        "go_to_market",
        "risk_legal",
    }:
        lines.extend(_stage_outputs_instructions())
        lines.extend(_exclusion_instructions())
    if key == "market_landscape":
        lines.extend(_landscape_instructions())
    if key == "differentiator":
        lines.extend(_differentiator_instructions())
    if key == "competitor_scan":
        lines.extend(_stage_02_pricing_instructions())
        lines.append("Use the market landscape findings when they are provided. Go deeper on competitors than that earlier stage.")
    if key in {"icp", "unit_economics", "technical_feasibility", "risk_legal"}:
        lines.append("Use the market landscape findings when they are provided: market size, demand drivers, technologies, and dependencies.")
    if key in {"unit_economics", "technical_feasibility", "go_to_market", "risk_legal"}:
        lines.append("Use the key differentiator findings when they are provided: chosen advantages, weak assumptions, and MVP proposals.")
    if web_search:
        lines.extend(
            [
                "",
                "Live web search is enabled for this stage.",
                "Use Google Search to look up current competitors, pricing, market facts, and compliance information.",
                "Name real companies, products, and public prices. Do not invent placeholder or archetype competitors.",
                "Cite the sources you used. Do not claim that you lack web access.",
                "Separate verified facts from remaining guesses.",
            ]
        )
    upcoming = next_stage(job.track, job.stage)
    if upcoming:
        lines.extend(["", f"The next board column is: {upcoming}."])
        if is_human_gate(upcoming):
            lines.append("That next column is a human review gate. Stop at a recommendation; a person decides.")
    return "\n".join(lines)


def extract_summary(text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line.upper().startswith("SUMMARY:"):
            return _clip(line.split(":", 1)[1].strip() or line, SUMMARY_LIMIT)
    compact = " ".join(text.split())
    return _clip(compact, SUMMARY_LIMIT) or "Stage output saved."


def extract_executive_summary(text: str) -> str:
    """Return a bullet outline of at most 200 words.

    Prefers the delimited executive-summary block. If Gemini omitted it,
    builds concise bullets from the opening summary and paragraphs.
    """
    section = _delimited_executive_summary(text)
    if section is None:
        section = _heading_executive_summary(text)
    outline = _normalize_outline(section) if section else ""
    if not outline:
        outline = _fallback_outline(text)
    return cap_outline_words(outline, EXECUTIVE_SUMMARY_WORD_LIMIT)


def cap_outline_words(outline: str, limit: int = EXECUTIVE_SUMMARY_WORD_LIMIT) -> str:
    """Keep whole words and bullet structure, dropping or trimming overflow."""
    if limit <= 0:
        return ""
    kept: list[str] = []
    used = 0
    for raw in outline.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        words = _outline_words(line)
        if not words:
            continue
        remaining = limit - used
        if remaining <= 0:
            break
        if len(words) <= remaining:
            kept.append(line)
            used += len(words)
            continue
        trimmed = _trim_outline_line(line, remaining)
        if trimmed:
            kept.append(trimmed)
        break
    return "\n".join(kept)


def outline_word_count(outline: str) -> int:
    return sum(len(_outline_words(line)) for line in outline.splitlines())


def artifacts_public_base(settings: Settings) -> str:
    value = (settings.artifacts_public_url or "").strip()
    if not value or is_placeholder(value) or "CHANGE_ME" in value:
        return ""
    return value.rstrip("/")


def public_artifact_url(settings: Settings, root: Path, path: Path) -> str | None:
    base = artifacts_public_base(settings)
    if not base:
        return None
    try:
        relative = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return None
    encoded = "/".join(quote(part, safe="") for part in relative.split("/") if part)
    if not encoded:
        return None
    return f"{base}/{encoded}"


def comment_marker(stage: str) -> str:
    return f"{COMMENT_MARKER_PREFIX} {stage}".strip()


def render_vikunja_comment_html(
    *,
    identifier: str,
    stage: str,
    outline: str,
    artifact_url: str | None,
    attached: bool = True,
) -> str:
    heading = html.escape(f"Executive Summary: {identifier} — {stage}")
    parts = [f"<h3>{heading}</h3>", outline_to_html(outline)]
    if artifact_url:
        href = html.escape(artifact_url, quote=True)
        parts.append(f'<p>Read the <a href="{href}">full write-up</a> for complete details.</p>')
    if attached:
        parts.append("<p>The complete raw Markdown file is attached to this card.</p>")
    parts.append(f"<p>{html.escape(comment_marker(stage))}</p>")
    return "".join(parts)


def outline_to_html(outline: str) -> str:
    items = _outline_items(outline)
    if not items:
        return "<ul><li>Stage output saved.</li></ul>"
    min_level = min(level for level, _text in items)
    items = [(level - min_level, text) for level, text in items]
    parts: list[str] = []
    stack_level = -1
    for level, text in items:
        if level > stack_level:
            for _ in range(level - stack_level):
                parts.append("<ul>")
            stack_level = level
        elif level < stack_level:
            parts.append("</li>")
            for _ in range(stack_level - level):
                parts.append("</ul></li>")
            stack_level = level
        else:
            parts.append("</li>")
        parts.append(f"<li>{html.escape(text)}")
    parts.append("</li>")
    while stack_level >= 0:
        parts.append("</ul>")
        stack_level -= 1
        if stack_level >= 0:
            parts.append("</li>")
    return "".join(parts)


def comment_already_posted(comments: list[dict], stage: str) -> bool:
    marker = comment_marker(stage)
    heading_bits = (stage, marker)
    for item in comments:
        body = item.get("comment")
        if not isinstance(body, str):
            continue
        if any(bit and bit in body for bit in heading_bits):
            return True
    return False


def attachment_already_present(attachments: list[dict], filename: str) -> bool:
    wanted = Path(filename).name
    for item in attachments:
        file_info = item.get("file") if isinstance(item.get("file"), dict) else item
        name = file_info.get("name") if isinstance(file_info, dict) else None
        if isinstance(name, str) and Path(name).name == wanted:
            return True
    return False


def publish_stage_writeup(
    vikunja: VikunjaClient | None,
    *,
    task_id: int,
    identifier: str,
    stage: str,
    artifact_text: str,
    artifact_path: Path,
    settings: Settings,
    artifacts_root: Path,
    skip_existing: bool = False,
    force: bool = False,
) -> list[str]:
    """Post the card comment and attach the markdown file.

    Returns secret-safe warning strings. Failures never raise.
    """
    notes: list[str] = []
    if vikunja is None or not vikunja.enabled:
        logger.info("vikunja write-up skipped for task %s (API unset)", task_id)
        return notes
    outline = extract_executive_summary(artifact_text)
    artifact_url = public_artifact_url(settings, artifacts_root, artifact_path)
    comment_html = render_vikunja_comment_html(
        identifier=identifier,
        stage=stage,
        outline=outline,
        artifact_url=artifact_url,
        attached=True,
    )
    post_comment = True
    post_attachment = True
    if skip_existing and not force:
        comments = vikunja.list_comments(task_id)
        if comments is None:
            notes.append("Vikunja comments could not be read; comment was not posted.")
            logger.warning("vikunja comment list failed for task %s", task_id)
            post_comment = False
        elif comment_already_posted(comments, stage):
            logger.info("vikunja comment already present for task %s %s", task_id, stage)
            post_comment = False
        attachments = vikunja.list_attachments(task_id)
        if attachments is None:
            logger.warning("vikunja attachment list failed for task %s", task_id)
        elif attachment_already_present(attachments, artifact_path.name):
            logger.info("vikunja attachment already present for task %s", task_id)
            post_attachment = False
    if post_comment:
        if not vikunja.add_comment(task_id, comment_html):
            notes.append("Vikunja comment failed.")
            logger.warning("vikunja comment failed for task %s stage %s", task_id, stage)
    if post_attachment:
        if not vikunja.upload_attachment(
            task_id,
            artifact_path.name,
            artifact_text,
            content_type="text/markdown",
        ):
            notes.append("Vikunja attachment failed.")
            logger.warning("vikunja attachment failed for task %s stage %s", task_id, stage)
    return notes


def artifact_path_for(root: Path, job: StageJob) -> Path:
    ident = _SAFE_NAME.sub("-", job.identifier).strip("-") or f"task-{job.task_id}"
    stage = _SAFE_NAME.sub("-", job.stage).strip("-").lower()
    return root / f"track-{job.track.lower()}" / ident / f"{stage}.md"


class GeminiClient:
    """Google Gemini ``generateContent`` client. The API key stays in a header."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_GEMINI_MODEL,
        http: httpx.Client | None = None,
        timeout: float = 90.0,
        *,
        max_attempts: int = DEFAULT_GEMINI_MAX_ATTEMPTS,
        retry_base_delay: float = DEFAULT_GEMINI_RETRY_BASE_DELAY,
        retry_max_delay: float = DEFAULT_GEMINI_RETRY_MAX_DELAY,
        sleeper: Callable[[float], None] | None = None,
        rng: random.Random | None = None,
        web_search_max_output_tokens: int = DEFAULT_GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS,
    ):
        self.api_key = api_key.strip() if api_key else ""
        self.model = (model or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
        self.timeout = timeout
        self.max_attempts = min(MAX_GEMINI_ATTEMPTS, max(1, int(max_attempts)))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.retry_max_delay = max(self.retry_base_delay, float(retry_max_delay))
        self.web_search_max_output_tokens = max(1, int(web_search_max_output_tokens))
        self._http = http
        self._owns_http = False
        self._sleeper = sleeper or time.sleep
        self._rng = rng or random.Random()

    @property
    def configured(self) -> bool:
        return not is_placeholder(self.api_key)

    def generate(self, prompt: str, *, web_search: bool = False) -> GeminiResult:
        if not self.configured:
            return GeminiResult(False, "", "GEMINI_API_KEY is missing or still CHANGE_ME", self.model)
        if self._http is None:
            self._http = httpx.Client(timeout=self.timeout)
            self._owns_http = True
        last = GeminiResult(False, "", "Gemini call failed", self.model, web_search=web_search)
        for attempt in range(1, self.max_attempts + 1):
            last, retryable, retry_after = self._generate_once(prompt, web_search=web_search)
            if last.ok:
                if attempt > 1:
                    logger.info("gemini request succeeded on attempt %s/%s", attempt, self.max_attempts)
                return last
            if not retryable:
                logger.warning("gemini request failed: %s", last.error)
                return last
            if attempt >= self.max_attempts:
                error = f"{last.error} after {attempt} attempts"
                logger.warning("gemini request failed after %s attempts: %s", attempt, last.error)
                return GeminiResult(False, "", error, self.model, web_search=web_search)
            delay = retry_delay_seconds(
                attempt,
                base_delay=self.retry_base_delay,
                max_delay=self.retry_max_delay,
                retry_after=retry_after,
                rng=self._rng,
            )
            logger.warning(
                "gemini transient error on attempt %s/%s: %s; retrying in %.2fs",
                attempt,
                self.max_attempts,
                last.error,
                delay,
            )
            self._sleeper(delay)
        return last

    def _generate_once(
        self,
        prompt: str,
        *,
        web_search: bool = False,
    ) -> tuple[GeminiResult, bool, float | None]:
        if self._http is None:
            return (
                GeminiResult(False, "", "Gemini HTTP client is not ready", self.model, web_search=web_search),
                False,
                None,
            )
        url = f"{GEMINI_API_ROOT}/models/{self.model}:generateContent"
        max_output_tokens = (
            self.web_search_max_output_tokens
            if web_search
            else DEFAULT_GEMINI_MAX_OUTPUT_TOKENS
        )
        body: dict[str, object] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.4, "maxOutputTokens": max_output_tokens},
        }
        if web_search:
            body["tools"] = [{"google_search": {}}]
        timeout = max(self.timeout, GEMINI_WEB_SEARCH_TIMEOUT) if web_search else self.timeout
        try:
            response = self._http.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.api_key,
                },
                json=body,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            error = f"Gemini request failed: {type(exc).__name__}"
            return (
                GeminiResult(False, "", error, self.model, web_search=web_search),
                is_transient_gemini_error(exc),
                None,
            )
        if response.status_code != 200:
            retryable = is_transient_gemini_status(response.status_code)
            retry_after = parse_retry_after(response.headers.get("retry-after")) if retryable else None
            error = f"Gemini HTTP {response.status_code}"
            return GeminiResult(False, "", error, self.model, web_search=web_search), retryable, retry_after
        try:
            payload = response.json()
        except ValueError:
            return GeminiResult(False, "", "Gemini returned non-JSON", self.model, web_search=web_search), False, None
        text = _candidate_text(payload)
        if not text:
            return GeminiResult(False, "", "Gemini returned no text", self.model, web_search=web_search), False, None
        sources, queries = parse_grounding(payload) if web_search else ((), ())
        return (
            GeminiResult(
                True,
                text[:OUTPUT_LIMIT],
                "",
                self.model,
                sources=sources,
                search_queries=queries,
                web_search=web_search,
            ),
            False,
            None,
        )

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()
            self._http = None


def gemini_from_settings(settings: Settings, http: httpx.Client | None = None) -> GeminiClient:
    return GeminiClient(
        settings.gemini_api_key,
        settings.gemini_model,
        http=http,
        max_attempts=settings.gemini_max_attempts,
        retry_base_delay=settings.gemini_retry_base_delay,
        retry_max_delay=settings.gemini_retry_max_delay,
        web_search_max_output_tokens=settings.gemini_web_search_max_output_tokens,
    )


def is_transient_gemini_status(status_code: int) -> bool:
    return status_code in TRANSIENT_GEMINI_STATUSES or status_code >= 500


def is_transient_gemini_error(exc: BaseException) -> bool:
    return isinstance(exc, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        return seconds if seconds >= 0 else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delay = (when - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, delay)


def retry_delay_seconds(
    attempt: int,
    *,
    base_delay: float,
    max_delay: float,
    retry_after: float | None,
    rng: random.Random,
) -> float:
    if retry_after is not None:
        return min(max(retry_after, 0.0), max_delay)
    ceiling = min(max_delay, base_delay * (2 ** max(attempt - 1, 0)))
    if ceiling <= 0:
        return 0.0
    return ceiling * (0.5 + 0.5 * rng.random())


class StageWorker:
    """Single-worker queue so webhook threads return before Gemini finishes."""

    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        gemini: GeminiClient,
        telegram: TelegramClient,
        artifacts_dir: Path | None = None,
        vikunja: VikunjaClient | None = None,
    ):
        self.settings = settings
        self.store = store
        self.gemini = gemini
        self.telegram = telegram
        self.vikunja = vikunja
        self.artifacts_dir = artifacts_dir or artifacts_dir_for(settings)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gemini-stage")
        self._futures: list[Future[None]] = []
        self._lock = threading.Lock()
        self._closed = False

    def submit(self, job: StageJob) -> None:
        if self._closed:
            logger.warning("stage worker is closed; dropped task %s", job.task_id)
            return
        if not is_automated_stage(job.stage):
            logger.info("skipping non-automated stage %s for task %s", job.stage, job.task_id)
            return
        try:
            from decision_gate import product_is_terminated
        except Exception:
            product_is_terminated = None  # type: ignore[assignment]
        if product_is_terminated and product_is_terminated(
            self.settings, job.task_id, job.identifier, job.title
        ):
            logger.info("skipping terminated product task %s", job.task_id)
            return
        with self.store.lock:
            active = self.store.active_stage_run(job.task_id, job.stage)
            if active is not None:
                logger.info("stage run already active for task %s %s", job.task_id, job.stage)
                return
            run_id = self.store.insert_stage_run(
                task_id=job.task_id,
                identifier=job.identifier,
                track=job.track,
                stage=job.stage,
                model=self.gemini.model,
                status="queued",
            )
        future = self._pool.submit(self._run_safe, run_id, job)
        with self._lock:
            self._futures.append(future)

    def wait_idle(self, timeout: float = 10.0) -> bool:
        with self._lock:
            pending = list(self._futures)
        for future in pending:
            future.result(timeout=timeout)
        with self._lock:
            self._futures = [future for future in self._futures if not future.done()]
            return not self._futures

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=True, cancel_futures=False)
        self.gemini.close()

    def _run_safe(self, run_id: int, job: StageJob) -> None:
        try:
            self._run(run_id, job)
        except Exception:
            logger.exception("stage worker crashed for task %s %s", job.task_id, job.stage)
            try:
                self._fail(run_id, job, "stage worker crashed")
            except Exception:
                logger.exception("could not record stage worker crash")

    def _run(self, run_id: int, job: StageJob) -> None:
        with self.store.lock:
            self.store.connect().execute(
                "UPDATE stage_runs SET status = ? WHERE id = ?",
                ("running", run_id),
            )
            self.store.connect().commit()
            prior_rows = self.store.successful_stage_outputs(job.task_id)
        prior = [
            {
                "stage": row["stage"] or "",
                "summary": row["summary"] or "",
                "output": row["output"] or "",
            }
            for row in prior_rows
        ]
        if not self.gemini.configured:
            self._fail(run_id, job, "GEMINI_API_KEY is missing or still CHANGE_ME")
            return
        _track_stage(self.settings, job, "running", event_key=f"stage-run:{run_id}:running")
        use_search = web_search_enabled_for(job.stage, self.settings)
        prompt = build_prompt(job, prior, web_search=use_search)
        landscape = _landscape_notes(self.settings, job)
        if landscape:
            prompt += "\n\nMarket landscape findings from the earlier stage:\n" + landscape
        business = _landscape_business_context(self.settings, job)
        if business:
            prompt = business + "\n\n" + prompt
        challenge = _differentiator_context(self.settings, job)
        if challenge:
            prompt = challenge + "\n\n" + prompt
        later = _differentiator_notes(self.settings, job)
        if later:
            prompt += "\n\nKey differentiator findings from the earlier stage:\n" + later
        result = self.gemini.generate(prompt, web_search=use_search)
        if not result.ok:
            self._fail(run_id, job, result.error or "Gemini call failed")
            return
        summary = extract_summary(result.text)
        path = artifact_path_for(self.artifacts_dir, job)
        path.parent.mkdir(parents=True, exist_ok=True)
        artifact_text = _artifact_body(job, result, summary)
        path.write_text(artifact_text, encoding="utf-8")
        with self.store.lock:
            self.store.finish_stage_run(
                run_id,
                status="succeeded",
                artifact_path=str(path),
                summary=summary,
                output=result.text,
                telegram_sent=False,
            )
        _track_stage(
            self.settings,
            job,
            "succeeded",
            summary=summary,
            artifact_text=artifact_text,
            source_count=len(result.sources),
            event_key=f"stage-run:{run_id}:succeeded",
            gemini=self.gemini,
        )
        _write_decision_gate_memo(
            self.settings,
            self.gemini,
            self.vikunja,
            job,
            artifact_text,
            event_key=f"stage-run:{run_id}:succeeded",
        )
        _post_pricing_card_summary(self.settings, self.vikunja, job)
        _post_landscape_card_summary(self.settings, self.vikunja, job)
        _post_differentiator_card_summary(self.settings, self.vikunja, job)
        notes = publish_stage_writeup(
            self.vikunja,
            task_id=job.task_id,
            identifier=job.identifier,
            stage=job.stage,
            artifact_text=artifact_text,
            artifact_path=path,
            settings=self.settings,
            artifacts_root=self.artifacts_dir,
        )
        telegram = self._notify_success(job, summary, path, notes)
        with self.store.lock:
            self.store.finish_stage_run(
                run_id,
                status="succeeded",
                artifact_path=str(path),
                summary=summary,
                output=result.text,
                telegram_sent=telegram.sent,
            )
        logger.info("stage succeeded task=%s stage=%s", job.task_id, job.stage)

    def _fail(self, run_id: int, job: StageJob, error: str) -> None:
        message = (
            f"Gemini stage failed on Track {job.track} {job.stage}. "
            f"Task {job.identifier}. {error}"
        )
        telegram = self._notify(f"Factory stage on {os.uname().nodename}\n{message}")
        with self.store.lock:
            self.store.insert_alert(
                task_id=job.task_id,
                track=job.track,
                stage=job.stage,
                alert_type="gemini_error",
                message=message,
                telegram_sent=telegram.sent,
            )
            self.store.finish_stage_run(
                run_id,
                status="failed",
                error=error,
                telegram_sent=telegram.sent,
            )
        _track_stage(self.settings, job, "failed", summary=error, event_key=f"stage-run:{run_id}:failed")
        logger.warning("stage failed task=%s stage=%s error=%s", job.task_id, job.stage, error)

    def _notify_success(
        self,
        job: StageJob,
        summary: str,
        path: Path,
        notes: list[str] | None = None,
    ) -> SendResult:
        upcoming = next_stage(job.track, job.stage)
        lines = [
            f"Factory stage on {os.uname().nodename}",
            f"Track {job.track} {job.identifier} finished {job.stage}.",
            summary,
            f"Artifact: {path}",
        ]
        for note in notes or []:
            lines.append(note)
        if upcoming and is_human_gate(upcoming):
            lines.append(
                f"Next is a human gate: {upcoming}. The factory will not advance the card. "
                "Move it when you are ready to review."
            )
        elif upcoming:
            lines.append(f"Next column: {upcoming}. Move the card when you accept this work.")
        return self._notify(_clip("\n".join(lines), TELEGRAM_LIMIT))

    def _notify(self, text: str) -> SendResult:
        return self.telegram.send(text)


def job_from_task(task: dict, track: str, stage: str) -> StageJob | None:
    task_id = task.get("id")
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        return None
    identifier = task.get("identifier") if isinstance(task.get("identifier"), str) else ""
    title = task.get("title") if isinstance(task.get("title"), str) else ""
    description = task.get("description") if isinstance(task.get("description"), str) else ""
    label = identifier.strip() or f"task-{task_id}"
    return StageJob(
        task_id=task_id,
        identifier=label,
        title=title.strip(),
        description=description,
        track=track,
        stage=stage,
    )


def _landscape_instructions() -> list[str]:
    return [
        "",
        "Write markdown tables for value-chain players, market size, demand, technologies, and dependencies.",
        "Keep sourced TAM, SAM, and SOM separate from guesses.",
        "After the write-up, add one fenced JSON block named landscape_data.",
        "Use exactly these keys. Do not rename them.",
        "players items: name, role, classification, trend, evidence, source_url, confidence.",
        "market_size.tam, market_size.sam, and market_size.som: value, method, sources, guess, trend, confidence, source_url.",
        "demand and technologies items: name, kind, trend, evidence, source_url, confidence. technologies also use effect.",
        "dependencies items: name, kind, trend, evidence, source_url, confidence, impact, mitigation.",
        "kind is the factor type, for example driver, signal, hardware, software_platform, economic, political, or regulatory_legal.",
        "value is the market-size figure. guess is empty when the figure is sourced, otherwise a short note that it is a guess.",
        "trend is Growing, Stable, Shrinking, or Unknown. confidence is high, medium, or low.",
        "```json landscape_data",
        json.dumps(
            {
                "players": [
                    {
                        "name": "Example Host",
                        "role": "platform owner",
                        "classification": "other",
                        "trend": "Growing",
                        "evidence": "Public pricing page",
                        "source_url": "https://example.test/host",
                        "confidence": "medium",
                    }
                ],
                "market_size": {
                    "tam": {
                        "value": "$1.2B",
                        "method": "top-down industry report",
                        "sources": "Example Research 2026",
                        "guess": "",
                        "trend": "Growing",
                        "confidence": "medium",
                        "source_url": "https://example.test/tam",
                    },
                    "sam": {
                        "value": "$80M",
                        "method": "segment share of TAM",
                        "sources": "Example Research 2026",
                        "guess": "",
                        "trend": "Stable",
                        "confidence": "low",
                        "source_url": "https://example.test/sam",
                    },
                    "som": {
                        "value": "$2M",
                        "method": "year-1 reachable share",
                        "sources": "",
                        "guess": "early planning guess",
                        "trend": "Unknown",
                        "confidence": "low",
                        "source_url": "",
                    },
                },
                "demand": [
                    {
                        "name": "Example demand driver",
                        "kind": "driver",
                        "trend": "Growing",
                        "evidence": "Buyer survey",
                        "source_url": "https://example.test/demand",
                        "confidence": "medium",
                    }
                ],
                "technologies": [
                    {
                        "name": "Example technology",
                        "kind": "related",
                        "effect": "help",
                        "trend": "Growing",
                        "evidence": "Vendor release notes",
                        "source_url": "https://example.test/tech",
                        "confidence": "medium",
                    }
                ],
                "dependencies": [
                    {
                        "name": "Example dependency",
                        "kind": "regulatory_legal",
                        "trend": "Stable",
                        "evidence": "Published rule",
                        "source_url": "https://example.test/rule",
                        "confidence": "high",
                        "impact": "Launch delay",
                        "mitigation": "Check the rule before launch",
                    }
                ],
            },
            indent=2,
        ),
        "```",
    ]


def _differentiator_instructions() -> list[str]:
    example = {
        "differentiators": [
            {
                "id": "diff-001",
                "name": "Example advantage",
                "type": "novel_delivery_or_ux",
                "source": "Stage 01",
                "impact_rating": "medium",
                "recommendation": "strengthen",
                "trend_check": "Growing in Stage 02, not yet common in Stage 03",
            }
        ],
        "assumptions": [
            {
                "id": "asm-001",
                "differentiator_id": "diff-001",
                "statement": "Customers would prefer this delivery method.",
                "verdict": "unknown",
                "evidence": "No direct study yet",
                "confidence": "low",
                "test_plan": "Check public reviews and search trends first",
            }
        ],
        "analogs": [
            {
                "id": "ana-001",
                "differentiator_id": "diff-001",
                "case_name": "Example historical case",
                "outcome": "did not pay off",
                "lesson": "Preference was assumed, not measured",
                "source_url": "https://example.test/case",
            }
        ],
        "mvp_proposals": [
            {
                "id": "mvp-001",
                "differentiator_id": "diff-001",
                "assumption_id": "asm-001",
                "scope": "Offer the method to 20 existing customers",
                "success_metric": "At least 8 choose it",
                "time_estimate": "2 weeks",
                "cost_estimate": "under $500",
                "ecosystem": "one neighborhood",
            }
        ],
        "alternatives": [
            {
                "id": "diff-alt-001",
                "name": "Example alternative",
                "type": "cost_structure",
                "source": "competitor gap",
            }
        ],
    }
    return [
        "",
        "Take a challenger role. Do not use a harsher label in the write-up.",
        "After the write-up, add one fenced JSON block named differentiator_data.",
        "Use exactly these keys. Do not rename them.",
        "differentiators: id, name, type, source, impact_rating, recommendation, trend_check.",
        "assumptions: id, differentiator_id, statement, verdict, evidence, confidence, test_plan.",
        "analogs: id, differentiator_id, case_name, outcome, lesson, source_url.",
        "mvp_proposals: id, differentiator_id, assumption_id, scope, success_metric, time_estimate, cost_estimate, ecosystem.",
        "alternatives: id, name, type, source.",
        "```json differentiator_data",
        json.dumps(example, indent=2),
        "```",
    ]


def _differentiator_context(settings: Settings, job: StageJob) -> str:
    from gatekeeper import stage_key

    if stage_key(job.stage) != "differentiator":
        return ""
    try:
        from decision_gate import _tracker_for_job
        from differentiator_stage import differentiator_business_context
    except Exception:
        return ""
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return ""
    try:
        return differentiator_business_context(tracker)
    except Exception:
        logger.exception("differentiator context could not be read")
        return ""


def _differentiator_notes(settings: Settings, job: StageJob) -> str:
    from gatekeeper import stage_key

    if stage_key(job.stage) not in {"unit_economics", "technical_feasibility", "go_to_market", "risk_legal"}:
        return ""
    try:
        from decision_gate import _tracker_for_job
        from differentiator_stage import differentiator_prompt_notes
    except Exception:
        return ""
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return ""
    try:
        return differentiator_prompt_notes(tracker)[:4000]
    except Exception:
        logger.exception("differentiator notes could not be read")
        return ""


def _landscape_business_context(settings: Settings, job: StageJob) -> str:
    from gatekeeper import stage_key

    if stage_key(job.stage) != "market_landscape":
        return ""
    try:
        from decision_gate import _tracker_for_job
        from landscape_stage import landscape_business_context
    except Exception:
        return ""
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return ""
    try:
        return landscape_business_context(tracker)
    except Exception:
        logger.exception("landscape business context could not be read")
        return ""


def _landscape_notes(settings: Settings, job: StageJob) -> str:
    from gatekeeper import stage_key

    if stage_key(job.stage) not in {
        "competitor_scan",
        "icp",
        "unit_economics",
        "technical_feasibility",
        "risk_legal",
    }:
        return ""
    try:
        from decision_gate import _tracker_for_job
        from landscape_stage import landscape_prompt_notes
    except Exception:
        return ""
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return ""
    try:
        return landscape_prompt_notes(tracker)[:4000]
    except Exception:
        logger.exception("landscape notes could not be read")
        return ""


def _stage_02_pricing_instructions() -> list[str]:
    return [
        "",
        "Competitive pricing analysis requirements:",
        "- Report the total quantity of competitors analyzed as N.",
        "- Quantify the price distribution with low, high, mean, and median separately for each pricing basis.",
        "- Never mix one-time prices with recurring monthly prices. Normalize recurring prices to a monthly amount. Keep usage-based, hybrid, and custom-quote prices in their own distributions.",
        "- If competitors split into product-type or market-segment groups whose prices are tighter than the combined pool, show the same stats for each group, still within one pricing basis.",
        "- Show actual numbers for up to 5 featured competitors: the 3 largest companies when size is known, the highest-priced competitor, and the lowest-priced competitor. Deduplicate if one company is both large and high or low priced.",
        "- Aim to collect up to COMPETITOR_LARGE_CAP large or well-known competitors first (default 20), then up to COMPETITOR_SMALL_CAP smaller competitors (default 20). Report counts per tier: large_well_known, smaller, unclassified.",
        "- Set competitor_tier to large_well_known, smaller, or unclassified, and give tier_basis.",
        "- Include a feature matrix: a features list and plan_features rows with coverage full, partial, none, or unknown. Partial counts as having the feature.",
        "- A feature is noteworthy when 30 percent or more of assessed competitors offer it. Noteworthy does not mean required. Where evidence exists, note whether a noteworthy feature looks like it is growing or being phased out.",
        "- A feature offered by 80 percent or more of assessed competitors is widespread. Treat widespread the same way: review whether to match, differentiate, or avoid. Do not call these requirements or gaps that must be filled.",
        "- For each competitor, collect size signals when they are public: estimated revenue, employee count, funding, and market cap. If none of those are known, say size unknown and do not label anyone largest.",
        "- For each featured competitor include the company name, an executive summary of the company, the product, the value proposition, estimated market cap, and the target customer.",
        "- After the write-up, add an optional fenced JSON block named pricing_data so the factory can store every scraped competitor in competitor.db.",
        "- Use this fence exactly:",
        "```json pricing_data",
        "{",
        '  "competitors": [',
        "    {",
        '      "name": "Example Co",',
        '      "website_url": "https://example.test",',
        '      "segment_group": "product-type or market segment",',
        '      "executive_summary": "Short company summary.",',
        '      "product_summary": "Short product summary.",',
        '      "value_proposition": "Why customers buy it.",',
        '      "estimated_market_cap": "Unknown or a USD estimate",',
        '      "estimated_revenue": "Unknown or a USD estimate",',
        '      "employee_count": null,',
        '      "funding": "Unknown or a USD estimate",',
        '      "target_customer": "Who they sell to",',
        '      "size_rank": 1,',
        '      "competitor_tier": "large_well_known",',
        '      "tier_basis": "market leader",',
        '      "source_url": "https://example.test/pricing",',
        '      "pricing_scenarios": [',
        "        {",
        '          "scenario_type": "recurring",',
        '          "label": "Pro",',
        '          "normalized_amount_usd": 29,',
        '          "billing_interval": "month",',
        '          "currency": "USD",',
        '          "scenario": {"label": "Pro", "amount": 29, "currency": "USD", "billing_interval": "month", "setup_fee": 0, "minimum_term_months": 0, "features": []}',
        "        }",
        "      ]",
        "    }",
        "  ]",
        "}",
        "```",
        "- scenario_type must be one of: one_time, recurring, tiered, usage_based, hybrid, freemium_or_trial, custom_quote.",
        "- If you cannot collect structured pricing, omit the pricing_data block. Do not invent a fake JSON block.",
        "- Inside pricing_data also include features and plan_features when you can support them.",
    ]


def _stage_outputs_instructions() -> list[str]:
    return [
        "",
        "After the write-up, add a fenced JSON block named stage_outputs with keys metrics, decisions, and open_questions.",
        "metrics items use name, value, unit, source, source_url, and confidence (high, medium, low, or unknown).",
        "Use this fence exactly:",
        "```json stage_outputs",
        '{"metrics": [], "decisions": [], "open_questions": []}',
        "```",
    ]


def _exclusion_instructions() -> list[str]:
    return [
        "",
        "Read approved exclusion decisions for this product. Do not propose a gap or offer that breaks an approved exclusion.",
    ]


def _post_differentiator_card_summary(settings: Settings, vikunja: VikunjaClient | None, job: StageJob) -> None:
    from gatekeeper import stage_key

    if stage_key(job.stage) != "differentiator" or vikunja is None or not vikunja.enabled:
        return
    if getattr(settings, "factory_decision_gate", False):
        return
    try:
        from decision_gate import _tracker_for_job
        from differentiator_stage import differentiator_card_summary
    except Exception:
        logger.exception("differentiator card summary could not be imported")
        return
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return
    summary = differentiator_card_summary(tracker)
    if summary and not vikunja.add_comment(job.task_id, summary):
        logger.warning("differentiator card summary failed for task %s", job.task_id)


def _post_landscape_card_summary(settings: Settings, vikunja: VikunjaClient | None, job: StageJob) -> None:
    from gatekeeper import stage_key

    if stage_key(job.stage) != "market_landscape" or vikunja is None or not vikunja.enabled:
        return
    if getattr(settings, "factory_decision_gate", False):
        return
    try:
        from decision_gate import _tracker_for_job
        from landscape_stage import landscape_card_summary
    except Exception:
        logger.exception("landscape card summary could not be imported")
        return
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return
    summary = landscape_card_summary(tracker)
    if summary and not vikunja.add_comment(job.task_id, summary):
        logger.warning("landscape card summary failed for task %s", job.task_id)


def _post_pricing_card_summary(settings: Settings, vikunja: VikunjaClient | None, job: StageJob) -> None:
    """List noteworthy features on the Stage 02 card, even when the gate is off."""
    from gatekeeper import stage_key

    if stage_key(job.stage) != "competitor_scan" or vikunja is None or not vikunja.enabled:
        return
    if getattr(settings, "factory_decision_gate", False):
        return
    try:
        from decision_gate import _pricing_card_summary, _tracker_for_job
    except Exception:
        logger.exception("pricing card summary could not be imported")
        return
    tracker = _tracker_for_job(settings, job)
    if tracker is None:
        return
    summary = _pricing_card_summary(tracker, job.stage)
    if summary and not vikunja.add_comment(job.task_id, summary):
        logger.warning("pricing card summary failed for task %s", job.task_id)


def _write_decision_gate_memo(
    settings: Settings,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    job: StageJob,
    artifact_text: str,
    event_key: str | None = None,
) -> None:
    try:
        from decision_gate import after_track_a_stage
    except Exception:
        logger.exception("decision gate could not be imported")
        return
    after_track_a_stage(
        settings=settings,
        gemini=gemini,
        vikunja=vikunja,
        job=job,
        artifact_text=artifact_text,
        event_key=event_key,
    )


def _track_stage(
    settings: Settings,
    job: StageJob,
    status: str,
    *,
    summary: str = "",
    artifact_text: str | None = None,
    source_count: int = 0,
    event_key: str | None = None,
    gemini: Any = None,
) -> None:
    """Best-effort product tracking. A tracker failure never fails the stage."""
    try:
        from product_tracker import maybe_track_stage_event
    except Exception:
        logger.exception("product tracker could not be imported")
        return
    maybe_track_stage_event(
        task_id=job.task_id,
        identifier=job.identifier,
        title=job.title,
        track=job.track,
        stage=job.stage,
        status=status,
        summary=summary,
        artifact_text=artifact_text,
        source_count=source_count,
        settings=settings,
        event_key=event_key,
        gemini=gemini,
    )


def _candidate_text(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0]
    if not isinstance(first, dict):
        return ""
    content = first.get("content")
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        if part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str) and text.strip():
            chunks.append(text)
    return "\n".join(chunks).strip()


def parse_grounding(payload: object) -> tuple[tuple[GroundingSource, ...], tuple[str, ...]]:
    """Read source URLs/titles and search queries from a generateContent payload.

    Missing or malformed grounding metadata returns empty tuples.
    """
    candidate = _first_candidate(payload)
    if candidate is None:
        return (), ()
    sources: list[GroundingSource] = []
    seen: set[str] = set()
    metadata = _mapping(candidate, "groundingMetadata", "grounding_metadata")
    if metadata is not None:
        chunks = metadata.get("groundingChunks")
        if not isinstance(chunks, list):
            chunks = metadata.get("grounding_chunks")
        if isinstance(chunks, list):
            for chunk in chunks:
                _collect_source(sources, seen, chunk)
    citations = _mapping(candidate, "citationMetadata", "citation_metadata")
    if citations is not None:
        raw_sources = citations.get("citationSources")
        if not isinstance(raw_sources, list):
            raw_sources = citations.get("citation_sources")
        if isinstance(raw_sources, list):
            for item in raw_sources:
                _collect_source(sources, seen, item)
    content = candidate.get("content")
    if isinstance(content, dict):
        parts = content.get("parts")
        if isinstance(parts, list):
            for part in parts:
                if not isinstance(part, dict):
                    continue
                annotations = part.get("annotations")
                if isinstance(annotations, list):
                    for annotation in annotations:
                        _collect_source(sources, seen, annotation)
                citation = part.get("urlCitation") or part.get("url_citation")
                if citation is not None:
                    _collect_source(sources, seen, citation)
    queries: list[str] = []
    if metadata is not None:
        raw_queries = metadata.get("webSearchQueries")
        if not isinstance(raw_queries, list):
            raw_queries = metadata.get("web_search_queries")
        if isinstance(raw_queries, list):
            seen_queries: set[str] = set()
            for item in raw_queries:
                if not isinstance(item, str):
                    continue
                query = " ".join(item.split())
                if not query or query in seen_queries:
                    continue
                seen_queries.add(query)
                queries.append(query)
    return tuple(sources[:MAX_GROUNDING_SOURCES]), tuple(queries)


def format_sources_section(result: GeminiResult) -> str:
    """Markdown Sources block. Empty when search was off and no sources exist."""
    if not result.web_search and not result.sources:
        return ""
    lines = ["## Sources", ""]
    if result.sources:
        lines.append("Live web search sources returned by Gemini:")
        lines.append("")
        for source in result.sources:
            label = _markdown_label(source.title or source.url)
            lines.append(f"- [{label}]({source.url})")
    elif result.web_search:
        lines.append("No live web sources were returned for this run.")
    if result.search_queries:
        lines.extend(["", "Search queries: " + "; ".join(result.search_queries)])
    return "\n".join(lines).rstrip() + "\n"


def _artifact_body(job: StageJob, result: GeminiResult, summary: str) -> str:
    body = (
        f"# {job.identifier} — {job.stage}\n\n"
        f"- Track: {job.track}\n"
        f"- Title: {job.title or '(untitled)'}\n"
        f"- Model: {result.model}\n"
        f"- Saved: {utc_now()}\n"
        f"- Summary: {summary}\n\n"
        f"{result.text.rstrip()}\n"
    )
    sources = format_sources_section(result)
    if sources:
        return body.rstrip() + "\n\n" + sources
    return body


def _first_candidate(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    first = candidates[0]
    return first if isinstance(first, dict) else None


def _mapping(payload: dict, *names: str) -> dict | None:
    for name in names:
        value = payload.get(name)
        if isinstance(value, dict):
            return value
    return None


def _collect_source(sources: list[GroundingSource], seen: set[str], item: object) -> None:
    if not isinstance(item, dict) or len(sources) >= MAX_GROUNDING_SOURCES:
        return
    web = item.get("web") if isinstance(item.get("web"), dict) else None
    retrieved = item.get("retrievedContext")
    if not isinstance(retrieved, dict):
        retrieved = item.get("retrieved_context") if isinstance(item.get("retrieved_context"), dict) else None
    nested = web or retrieved or item
    url = _http_url(
        nested.get("uri")
        or nested.get("url")
        or nested.get("sourceUri")
        or nested.get("source_uri")
    )
    if not url or url in seen:
        return
    title = nested.get("title")
    label = title.strip() if isinstance(title, str) and title.strip() else url
    seen.add(url)
    sources.append(GroundingSource(label, url))


def _http_url(value: object) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if url.startswith(("https://", "http://")):
        return url
    return ""


def _markdown_label(value: str) -> str:
    return value.replace("[", "\\[").replace("]", "\\]").replace("\n", " ").strip() or "source"


def _clip(value: str, limit: int) -> str:
    text = " ".join(value.split()) if "\n" not in value else value.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _delimited_executive_summary(text: str) -> str | None:
    start = text.find(EXECUTIVE_SUMMARY_START)
    end = text.find(EXECUTIVE_SUMMARY_END)
    if start == -1 or end == -1 or end <= start:
        return None
    return text[start + len(EXECUTIVE_SUMMARY_START) : end].strip()


def _heading_executive_summary(text: str) -> str | None:
    lines = text.splitlines()
    start = None
    for index, raw in enumerate(lines):
        if _EXEC_HEADING.match(raw.strip()):
            start = index + 1
            break
    if start is None:
        return None
    collected: list[str] = []
    for raw in lines[start:]:
        stripped = raw.strip()
        if stripped == EXECUTIVE_SUMMARY_END:
            break
        if _MD_HEADING.match(stripped) and not _EXEC_HEADING.match(stripped):
            break
        collected.append(raw)
    body = "\n".join(collected).strip()
    return body or None


def _normalize_outline(section: str) -> str:
    bullets: list[str] = []
    loose: list[str] = []
    for raw in section.splitlines():
        if not raw.strip() or raw.strip() in {EXECUTIVE_SUMMARY_START, EXECUTIVE_SUMMARY_END}:
            continue
        match = _BULLET_LINE.match(raw.rstrip())
        if match:
            indent = match.group(1).replace("\t", "  ")
            level = min(3, len(indent) // 2)
            bullets.append(f"{'  ' * level}- {match.group(3).strip()}")
            continue
        if bullets:
            bullets[-1] = f"{bullets[-1]} {raw.strip()}"
        else:
            loose.append(raw.strip())
    if bullets:
        return "\n".join(bullets)
    return _lines_to_bullets(loose)


def _fallback_outline(text: str) -> str:
    summary = extract_summary(text)
    bullets = [f"- {summary}"] if summary else []
    body = _strip_prompt_preamble(text)
    sentences: list[str] = []
    for paragraph in re.split(r"\n\s*\n", body):
        compact = " ".join(paragraph.split())
        if not compact or compact.upper().startswith("SUMMARY:"):
            continue
        if compact in {EXECUTIVE_SUMMARY_START, EXECUTIVE_SUMMARY_END}:
            continue
        for sentence in _SENTENCE_SPLIT.split(compact):
            piece = sentence.strip(" -*")
            if piece and piece != summary:
                sentences.append(piece)
        if len(sentences) >= 4:
            break
    for sentence in sentences[:4]:
        bullets.append(f"- {sentence}")
    if not bullets:
        bullets.append("- Stage output saved.")
    return "\n".join(bullets)


def _strip_prompt_preamble(text: str) -> str:
    lines = []
    skipping_summary_block = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped == EXECUTIVE_SUMMARY_START:
            skipping_summary_block = True
            continue
        if stripped == EXECUTIVE_SUMMARY_END:
            skipping_summary_block = False
            continue
        if skipping_summary_block:
            continue
        if stripped.upper().startswith("SUMMARY:"):
            continue
        if _EXEC_HEADING.match(stripped):
            continue
        lines.append(raw)
    return "\n".join(lines).strip()


def _lines_to_bullets(lines: list[str]) -> str:
    bullets = [f"- {line.lstrip('-*• ').strip()}" for line in lines if line.strip()]
    return "\n".join(item for item in bullets if item != "- ")


def _outline_items(outline: str) -> list[tuple[int, str]]:
    items: list[tuple[int, str]] = []
    for raw in outline.splitlines():
        match = _BULLET_LINE.match(raw.rstrip())
        if match:
            indent = match.group(1).replace("\t", "  ")
            items.append((min(3, len(indent) // 2), match.group(3).strip()))
            continue
        text = raw.strip()
        if text:
            items.append((0, text))
    return items


def _outline_words(line: str) -> list[str]:
    match = _BULLET_LINE.match(line.rstrip())
    text = match.group(3) if match else line.strip()
    return text.split()


def _trim_outline_line(line: str, remaining: int) -> str:
    match = _BULLET_LINE.match(line.rstrip())
    words = _outline_words(line)[:remaining]
    if not words:
        return ""
    body = " ".join(words)
    if match:
        indent = match.group(1).replace("\t", "  ")
        level = min(3, len(indent) // 2)
        return f"{'  ' * level}- {body}"
    return f"- {body}"
