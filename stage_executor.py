"""Gemini stage execution for Track A and Track B.

Imported by ``factory_runner.py``. A verified Vikunja webhook still returns
HTTP 202 after the gatekeeper records the move. Automated AI stages then run
in a background worker so the webhook is not held open for the model call.

Human gates are never executed here and the worker never writes Vikunja
cards or advances ``PROJECT_STATE.yaml`` past a gate (ADR-001).
"""

from __future__ import annotations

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

import httpx

from gatekeeper import (
    HUMAN_GATES,
    TRACKS,
    SendResult,
    Settings,
    StateStore,
    TelegramClient,
    is_placeholder,
    utc_now,
)

logger = logging.getLogger("stage_executor")

GEMINI_API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
DEFAULT_GEMINI_MAX_ATTEMPTS = 4
DEFAULT_GEMINI_RETRY_BASE_DELAY = 1.0
DEFAULT_GEMINI_RETRY_MAX_DELAY = 16.0
MAX_GEMINI_ATTEMPTS = 8
TRANSIENT_GEMINI_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
OUTPUT_LIMIT = 100_000
SUMMARY_LIMIT = 400
TELEGRAM_LIMIT = 900

TERMINAL_STAGES = {
    "09. Graduated to PRD / Archived",
    "08. Merged & Deployed",
}

# Stage-specific work. Keys are the canonical titles from ``TRACKS``.
STAGE_BRIEFS: dict[str, str] = {
    "01. Raw Concept & Thesis": (
        "Clarify the raw concept. State the thesis, the problem, who it is for, "
        "and the riskiest assumption. List what must be true for the idea to deserve a market scan."
    ),
    "02. Market & Competitor Wide Scan": (
        "Scan the market and competitors. Name the category, substitutes, and the "
        "gaps a new entrant could occupy. Separate evidence from guesses."
    ),
    "03. ICP & Pain-Point Validation": (
        "Define the ideal customer profile and the painful jobs-to-be-done. "
        "Say how the pain would be validated and what would falsify the ICP."
    ),
    "04. Unit Economics & Pricing Stress-Test": (
        "Stress-test pricing and unit economics. Cover willingness to pay, cost to serve, "
        "gross margin, and the conditions under which the model breaks."
    ),
    "05. Technical Feasibility & Moat Audit": (
        "Audit technical feasibility and defensibility. Note build complexity, "
        "dependencies, data or distribution moats, and the cheapest proof."
    ),
    "06. Go-to-Market & Distribution Fit": (
        "Propose a go-to-market path. Name the first channel, the buyer, the offer, "
        "and why that channel fits this ICP."
    ),
    "07. Risk, Legal & Compliance Gate": (
        "List material product, legal, privacy, and compliance risks. "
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


@dataclass(frozen=True)
class StageJob:
    task_id: int
    identifier: str
    title: str
    description: str
    track: str
    stage: str


@dataclass(frozen=True)
class GeminiResult:
    ok: bool
    text: str
    error: str
    model: str


def is_human_gate(stage: str | None) -> bool:
    return bool(stage) and stage in HUMAN_GATES


def is_terminal_stage(stage: str | None) -> bool:
    return bool(stage) and stage in TERMINAL_STAGES


def is_automated_stage(stage: str | None) -> bool:
    if not stage or is_human_gate(stage) or is_terminal_stage(stage):
        return False
    return stage in STAGE_BRIEFS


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


def build_prompt(job: StageJob, prior: list[dict[str, str]]) -> str:
    brief = STAGE_BRIEFS.get(job.stage, "Complete the work required by this factory stage.")
    lines = [
        "You are the Leanative factory stage worker.",
        "Produce the deliverable for the current Kanban stage.",
        "Do not move cards, do not approve human gates, and do not claim a deploy happened.",
        "Start with one line: SUMMARY: <one sentence>.",
        "Then write the stage deliverable in markdown.",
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
    ):
        self.api_key = api_key.strip() if api_key else ""
        self.model = (model or DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
        self.timeout = timeout
        self.max_attempts = min(MAX_GEMINI_ATTEMPTS, max(1, int(max_attempts)))
        self.retry_base_delay = max(0.0, float(retry_base_delay))
        self.retry_max_delay = max(self.retry_base_delay, float(retry_max_delay))
        self._http = http
        self._owns_http = False
        self._sleeper = sleeper or time.sleep
        self._rng = rng or random.Random()

    @property
    def configured(self) -> bool:
        return not is_placeholder(self.api_key)

    def generate(self, prompt: str) -> GeminiResult:
        if not self.configured:
            return GeminiResult(False, "", "GEMINI_API_KEY is missing or still CHANGE_ME", self.model)
        if self._http is None:
            self._http = httpx.Client(timeout=self.timeout)
            self._owns_http = True
        last = GeminiResult(False, "", "Gemini call failed", self.model)
        for attempt in range(1, self.max_attempts + 1):
            last, retryable, retry_after = self._generate_once(prompt)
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
                return GeminiResult(False, "", error, self.model)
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

    def _generate_once(self, prompt: str) -> tuple[GeminiResult, bool, float | None]:
        if self._http is None:
            return GeminiResult(False, "", "Gemini HTTP client is not ready", self.model), False, None
        url = f"{GEMINI_API_ROOT}/models/{self.model}:generateContent"
        try:
            response = self._http.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.api_key,
                },
                json={
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.4, "maxOutputTokens": 4096},
                },
            )
        except httpx.HTTPError as exc:
            error = f"Gemini request failed: {type(exc).__name__}"
            return GeminiResult(False, "", error, self.model), is_transient_gemini_error(exc), None
        if response.status_code != 200:
            retryable = is_transient_gemini_status(response.status_code)
            retry_after = parse_retry_after(response.headers.get("retry-after")) if retryable else None
            error = f"Gemini HTTP {response.status_code}"
            return GeminiResult(False, "", error, self.model), retryable, retry_after
        try:
            payload = response.json()
        except ValueError:
            return GeminiResult(False, "", "Gemini returned non-JSON", self.model), False, None
        text = _candidate_text(payload)
        if not text:
            return GeminiResult(False, "", "Gemini returned no text", self.model), False, None
        return GeminiResult(True, text[:OUTPUT_LIMIT], "", self.model), False, None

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
    ):
        self.settings = settings
        self.store = store
        self.gemini = gemini
        self.telegram = telegram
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
        prompt = build_prompt(job, prior)
        result = self.gemini.generate(prompt)
        if not result.ok:
            self._fail(run_id, job, result.error or "Gemini call failed")
            return
        summary = extract_summary(result.text)
        path = artifact_path_for(self.artifacts_dir, job)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_artifact_body(job, result, summary), encoding="utf-8")
        telegram = self._notify_success(job, summary, path)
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
        logger.warning("stage failed task=%s stage=%s error=%s", job.task_id, job.stage, error)

    def _notify_success(self, job: StageJob, summary: str, path: Path) -> SendResult:
        upcoming = next_stage(job.track, job.stage)
        lines = [
            f"Factory stage on {os.uname().nodename}",
            f"Track {job.track} {job.identifier} finished {job.stage}.",
            summary,
            f"Artifact: {path}",
        ]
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


def _artifact_body(job: StageJob, result: GeminiResult, summary: str) -> str:
    return (
        f"# {job.identifier} — {job.stage}\n\n"
        f"- Track: {job.track}\n"
        f"- Title: {job.title or '(untitled)'}\n"
        f"- Model: {result.model}\n"
        f"- Saved: {utc_now()}\n"
        f"- Summary: {summary}\n\n"
        f"{result.text.rstrip()}\n"
    )


def _clip(value: str, limit: int) -> str:
    text = " ".join(value.split()) if "\n" not in value else value.strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"
