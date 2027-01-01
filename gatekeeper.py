"""Track A / Track B gate checks for the always-on factory floor.

Imported by ``factory_runner.py``. Also runs as a dry check after a restore:

    /srv/factory/venv/bin/python3 /srv/factory/gatekeeper.py --verify-only

Git (``PROJECT_STATE.yaml`` in ``REPO_ROOT``) is the only state that is
committed. Vikunja is read with a bearer token when a bucket title or WIP
count is missing from the webhook. After a successful Gemini stage, the
runner may post a comment and attach the markdown write-up. It still never
moves cards (ADR-001, one-way mirror, ``hermes-bot`` loop exclusion).

A git commit cannot store its own hash. ``commit_project_state`` commits the
stage update, then commits ``post_effort_sha`` set to that first commit.
``HEAD~1`` is the stage update. ``HEAD`` records its SHA.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sqlite3
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

logger = logging.getLogger("gatekeeper")

# httpx logs the full request URL at INFO. Telegram puts the bot token in that URL.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# Live Vikunja column titles. Track A is project 3 view 20. Track B is
# project 4 view 24. Match is case-insensitive and ignores the numeric
# prefix, so "5. Sub-MVP Build Queue" hits the same stage.
TRACKS: dict[str, tuple[str, ...]] = {
    "A": (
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
    "B": (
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
}

HUMAN_GATES = {
    "10. Human Go/No-Go Review Gate",
    "04. Human Gate: Contract Sign-Off",
    "07. Human Gate: Diff & Demo Review",
    "09. Mandatory Staging Gate Approval & Release",
}

# Board policy. A positive ``limit`` on the webhook bucket overrides this.
WIP_LIMITS = {
    "05. Sub-MVP Build Queue": 2,
}

_STAGE_PREFIX = re.compile(r"^\d+\.\s*")

SCHEMA = """
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    event_name TEXT NOT NULL,
    received_at TEXT NOT NULL,
    task_id INTEGER,
    doer TEXT,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id INTEGER PRIMARY KEY,
    title TEXT,
    identifier TEXT,
    project_id INTEGER,
    track TEXT,
    stage TEXT,
    bucket_id INTEGER,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_track_stage ON tasks(track, stage);

CREATE TABLE IF NOT EXISTS gate_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    task_id INTEGER,
    track TEXT,
    stage TEXT,
    alert_type TEXT NOT NULL,
    message TEXT NOT NULL,
    telegram_sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stage_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    task_id INTEGER,
    identifier TEXT,
    track TEXT,
    stage TEXT,
    model TEXT,
    status TEXT NOT NULL,
    artifact_path TEXT,
    summary TEXT,
    output TEXT,
    error TEXT,
    telegram_sent INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_stage_runs_task_stage ON stage_runs(task_id, stage, id);
"""


class GatekeeperError(RuntimeError):
    """A state update could not be finished. The webhook should be retried."""


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 8001
    webhook_secret: str = ""
    state_db_path: str = "/srv/factory/data/factory_state.db"
    repo_root: str = "/srv/projects/repo"
    vikunja_api_url: str = ""
    vikunja_api_token: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    hermes_bot_username: str = "hermes-bot"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_max_attempts: int = 4
    gemini_retry_base_delay: float = 1.0
    gemini_retry_max_delay: float = 16.0
    gemini_web_search: bool = True
    gemini_web_search_stages: tuple[str, ...] = ()
    gemini_web_search_max_output_tokens: int = 32768
    artifacts_dir: str = ""
    artifacts_public_url: str = ""
    product_repos_dir: str = ""
    product_git_sync: bool = False
    product_repo_map: str = ""
    factory_decision_gate: bool = False

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            host=_env_or_default("FACTORY_BIND_HOST", "127.0.0.1"),
            port=_parse_port(_env_or_default("FACTORY_BIND_PORT", "8001")),
            webhook_secret=os.environ.get("VIKUNJA_WEBHOOK_SECRET", ""),
            state_db_path=_env_or_default("STATE_DB_PATH", "/srv/factory/data/factory_state.db"),
            repo_root=_env_or_default("REPO_ROOT", "/srv/projects/repo"),
            vikunja_api_url=os.environ.get("VIKUNJA_API_URL", ""),
            vikunja_api_token=os.environ.get("VIKUNJA_API_TOKEN", ""),
            telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            hermes_bot_username=_env_or_default("HERMES_BOT_USERNAME", "hermes-bot"),
            gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            gemini_model=_env_or_default("GEMINI_MODEL", "gemini-4-hydrogen"),
            gemini_max_attempts=_parse_gemini_max_attempts(
                _env_or_default("GEMINI_MAX_ATTEMPTS", "4")
            ),
            gemini_retry_base_delay=_parse_gemini_delay(
                "GEMINI_RETRY_BASE_DELAY",
                _env_or_default("GEMINI_RETRY_BASE_DELAY", "1"),
            ),
            gemini_retry_max_delay=_parse_gemini_delay(
                "GEMINI_RETRY_MAX_DELAY",
                _env_or_default("GEMINI_RETRY_MAX_DELAY", "16"),
            ),
            gemini_web_search=_parse_gemini_flag(
                "GEMINI_WEB_SEARCH",
                os.environ.get("GEMINI_WEB_SEARCH", ""),
                default=True,
            ),
            gemini_web_search_stages=_parse_gemini_web_search_stages(
                os.environ.get("GEMINI_WEB_SEARCH_STAGES", "")
            ),
            gemini_web_search_max_output_tokens=_parse_gemini_web_search_max_output_tokens(
                _env_or_default("GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS", "32768")
            ),
            artifacts_dir=os.environ.get("ARTIFACTS_DIR", "").strip(),
            artifacts_public_url=_artifacts_public_url_from_env(),
            product_repos_dir=_optional_env("PRODUCT_REPOS_DIR"),
            product_git_sync=_parse_gemini_flag(
                "PRODUCT_GIT_SYNC",
                os.environ.get("PRODUCT_GIT_SYNC", ""),
                default=False,
            ),
            product_repo_map=_optional_env("PRODUCT_REPO_MAP"),
            factory_decision_gate=_parse_gemini_flag(
                "FACTORY_DECISION_GATE",
                os.environ.get("FACTORY_DECISION_GATE", ""),
                default=False,
            ),
        )


@dataclass(frozen=True)
class BucketRef:
    bucket_id: int | None
    title: str | None
    project_view_id: int | None
    limit: int | None


@dataclass(frozen=True)
class GateResult:
    action: str
    committed: bool = False
    track: str | None = None
    stage: str | None = None
    alerted: bool = False
    telegram: str = "not_requested"


@dataclass(frozen=True)
class SendResult:
    sent: bool
    reason: str


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_placeholder(value: str | None) -> bool:
    """True when a secret is unset or still a ``CHANGE_ME`` stand-in."""
    if value is None:
        return True
    text = value.strip()
    return text == "" or text.startswith("CHANGE_ME")


def normalize_title(title: str) -> str:
    return _STAGE_PREFIX.sub("", title.strip()).casefold()


STAGE_KEYS = {
    "raw concept & thesis": "raw_concept",
    "market landscape & trends": "market_landscape",
    "market & competitor wide scan": "competitor_scan",
    "key differentiator stress-test": "differentiator",
    "icp & pain-point validation": "icp",
    "unit economics & pricing stress-test": "unit_economics",
    "technical feasibility & moat audit": "technical_feasibility",
    "go-to-market & distribution fit": "go_to_market",
    "risk, legal & compliance gate": "risk_legal",
    "human go/no-go review gate": "go_no_go",
    "graduated to prd / archived": "graduated",
}

# 1.4 titles -> 1.5 titles. Used only to remap saved product state.
TRACK_A_TITLE_REMAP_150 = {
    "02. Market & Competitor Wide Scan": "03. Market & Competitor Wide Scan",
    "03. ICP & Pain-Point Validation": "04. ICP & Pain-Point Validation",
    "04. Unit Economics & Pricing Stress-Test": "05. Unit Economics & Pricing Stress-Test",
    "05. Technical Feasibility & Moat Audit": "06. Technical Feasibility & Moat Audit",
    "06. Go-to-Market & Distribution Fit": "07. Go-to-Market & Distribution Fit",
    "07. Risk, Legal & Compliance Gate": "08. Risk, Legal & Compliance Gate",
    "08. Human Go/No-Go Review Gate": "09. Human Go/No-Go Review Gate",
    "09. Graduated to PRD / Archived": "10. Graduated to PRD / Archived",
}

# 1.5 titles -> 1.6 titles.
TRACK_A_TITLE_REMAP = {
    "04. ICP & Pain-Point Validation": "05. ICP & Pain-Point Validation",
    "05. Unit Economics & Pricing Stress-Test": "06. Unit Economics & Pricing Stress-Test",
    "06. Technical Feasibility & Moat Audit": "07. Technical Feasibility & Moat Audit",
    "07. Go-to-Market & Distribution Fit": "08. Go-to-Market & Distribution Fit",
    "08. Risk, Legal & Compliance Gate": "09. Risk, Legal & Compliance Gate",
    "09. Human Go/No-Go Review Gate": "10. Human Go/No-Go Review Gate",
    "10. Graduated to PRD / Archived": "11. Graduated to PRD / Archived",
}

# Bucket renames, highest current number first, covering a board that skipped 1.5.
TRACK_A_BUCKET_RENAMES = (
    ("10. Graduated to PRD / Archived", "11. Graduated to PRD / Archived"),
    ("09. Graduated to PRD / Archived", "11. Graduated to PRD / Archived"),
    ("09. Human Go/No-Go Review Gate", "10. Human Go/No-Go Review Gate"),
    ("08. Human Go/No-Go Review Gate", "10. Human Go/No-Go Review Gate"),
    ("08. Risk, Legal & Compliance Gate", "09. Risk, Legal & Compliance Gate"),
    ("07. Risk, Legal & Compliance Gate", "09. Risk, Legal & Compliance Gate"),
    ("07. Go-to-Market & Distribution Fit", "08. Go-to-Market & Distribution Fit"),
    ("06. Go-to-Market & Distribution Fit", "08. Go-to-Market & Distribution Fit"),
    ("06. Technical Feasibility & Moat Audit", "07. Technical Feasibility & Moat Audit"),
    ("05. Technical Feasibility & Moat Audit", "07. Technical Feasibility & Moat Audit"),
    ("05. Unit Economics & Pricing Stress-Test", "06. Unit Economics & Pricing Stress-Test"),
    ("04. Unit Economics & Pricing Stress-Test", "06. Unit Economics & Pricing Stress-Test"),
    ("04. ICP & Pain-Point Validation", "05. ICP & Pain-Point Validation"),
    ("03. ICP & Pain-Point Validation", "05. ICP & Pain-Point Validation"),
    ("02. Market & Competitor Wide Scan", "03. Market & Competitor Wide Scan"),
)


def stage_key(title: str | None) -> str:
    if not title:
        return ""
    return STAGE_KEYS.get(normalize_title(title), "")


def identify_stage(title: str | None) -> tuple[str, str] | None:
    if not title or not title.strip():
        return None
    wanted = normalize_title(title)
    for track, stages in TRACKS.items():
        for stage in stages:
            if normalize_title(stage) == wanted:
                return track, stage
    return None


def parse_buckets(task: dict) -> list[BucketRef]:
    """Read ``data.task.buckets`` (ADR-001). ``bucket_id`` on the task is not used.

    Vikunja leaves ``task.bucket_id`` at 0 for Kanban moves. The expanded
    ``buckets`` array is the current column on each view.
    """
    raw = task.get("buckets") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    refs: list[BucketRef] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        nested = item.get("bucket") if isinstance(item.get("bucket"), dict) else {}
        title = item.get("title") if isinstance(item.get("title"), str) else None
        if title is None and isinstance(nested.get("title"), str):
            title = nested.get("title")
        refs.append(
            BucketRef(
                bucket_id=_positive_int(item.get("id"), item.get("bucket_id"), nested.get("id")),
                title=title.strip() if isinstance(title, str) and title.strip() else None,
                project_view_id=_positive_int(item.get("project_view_id"), nested.get("project_view_id")),
                limit=_positive_int(item.get("limit"), nested.get("limit")),
            )
        )
    return refs


def choose_stage(buckets: list[BucketRef]) -> tuple[str, str, BucketRef] | None:
    matches: list[tuple[str, str, BucketRef]] = []
    for bucket in buckets:
        identified = identify_stage(bucket.title)
        if identified is not None:
            matches.append((identified[0], identified[1], bucket))
    if not matches:
        return None
    if len(matches) > 1:
        logger.info("task is in %s known stages; using %s", len(matches), matches[0][1])
    return matches[0]


class StateStore:
    """SQLite event, task, and ``gate_alerts`` store. One connection, caller-serialized."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=3000")
            self._conn = conn
        return self._conn

    def init(self) -> None:
        with self.lock:
            conn = self.connect()
            conn.executescript(SCHEMA)
            conn.commit()

    def ping(self) -> None:
        with self.lock:
            self.connect().execute("SELECT 1").fetchone()

    def integrity_ok(self) -> bool:
        with self.lock:
            row = self.connect().execute("PRAGMA integrity_check").fetchone()
        return row is not None and row[0] == "ok"

    def close(self) -> None:
        with self.lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def begin_event(self, event_id: str, event_name: str, task_id: int | None, doer: str | None) -> str:
        """Claim a delivery.

        Returns ``new`` (inserted), ``retry`` (a previous process died while this
        body was still ``processing``), or ``duplicate`` (already finished).
        """
        conn = self.connect()
        existing = conn.execute(
            "SELECT status FROM webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if existing is not None:
            return "retry" if existing["status"] == "processing" else "duplicate"
        before = conn.total_changes
        conn.execute(
            """
            INSERT INTO webhook_events
                (event_id, event_name, received_at, task_id, doer, status)
            VALUES (?, ?, ?, ?, ?, 'processing')
            """,
            (event_id, event_name, utc_now(), task_id, doer),
        )
        conn.commit()
        if conn.total_changes == before:
            return "duplicate"
        return "new"

    def finish_event(self, event_id: str, status: str) -> None:
        self.connect().execute(
            "UPDATE webhook_events SET status = ? WHERE event_id = ?",
            (status, event_id),
        )
        self.connect().commit()

    def delete_event(self, event_id: str) -> None:
        self.connect().execute("DELETE FROM webhook_events WHERE event_id = ?", (event_id,))
        self.connect().commit()

    def get_task(self, task_id: int) -> sqlite3.Row | None:
        return self.connect().execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()

    def count_tasks(self, track: str, stage: str, exclude_task_id: int | None) -> int:
        row = self.connect().execute(
            """
            SELECT COUNT(*) AS n FROM tasks
            WHERE track = ? AND stage = ? AND task_id != ?
            """,
            (track, stage, exclude_task_id if exclude_task_id is not None else -1),
        ).fetchone()
        return int(row["n"]) if row is not None else 0

    def upsert_task(
        self,
        task_id: int,
        *,
        title: str | None,
        identifier: str | None,
        project_id: int | None,
        track: str | None,
        stage: str | None,
        bucket_id: int | None,
    ) -> None:
        self.connect().execute(
            """
            INSERT INTO tasks (
                task_id, title, identifier, project_id, track, stage, bucket_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id) DO UPDATE SET
                title = excluded.title,
                identifier = excluded.identifier,
                project_id = excluded.project_id,
                track = excluded.track,
                stage = excluded.stage,
                bucket_id = excluded.bucket_id,
                updated_at = excluded.updated_at
            """,
            (task_id, title, identifier, project_id, track, stage, bucket_id, utc_now()),
        )
        self.connect().commit()

    def insert_alert(
        self,
        *,
        task_id: int | None,
        track: str | None,
        stage: str | None,
        alert_type: str,
        message: str,
        telegram_sent: bool,
    ) -> int:
        cur = self.connect().execute(
            """
            INSERT INTO gate_alerts (
                created_at, task_id, track, stage, alert_type, message, telegram_sent
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), task_id, track, stage, alert_type, message, 1 if telegram_sent else 0),
        )
        self.connect().commit()
        return int(cur.lastrowid)

    def insert_stage_run(
        self,
        *,
        task_id: int | None,
        identifier: str | None,
        track: str | None,
        stage: str | None,
        model: str | None,
        status: str,
    ) -> int:
        cur = self.connect().execute(
            """
            INSERT INTO stage_runs (
                created_at, task_id, identifier, track, stage, model, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), task_id, identifier, track, stage, model, status),
        )
        self.connect().commit()
        return int(cur.lastrowid)

    def finish_stage_run(
        self,
        run_id: int,
        *,
        status: str,
        artifact_path: str | None = None,
        summary: str | None = None,
        output: str | None = None,
        error: str | None = None,
        telegram_sent: bool = False,
    ) -> None:
        self.connect().execute(
            """
            UPDATE stage_runs
            SET finished_at = ?, status = ?, artifact_path = ?, summary = ?,
                output = ?, error = ?, telegram_sent = ?
            WHERE id = ?
            """,
            (
                utc_now(),
                status,
                artifact_path,
                summary,
                output,
                error,
                1 if telegram_sent else 0,
                run_id,
            ),
        )
        self.connect().commit()

    def active_stage_run(self, task_id: int, stage: str) -> sqlite3.Row | None:
        return self.connect().execute(
            """
            SELECT * FROM stage_runs
            WHERE task_id = ? AND stage = ? AND status IN ('queued', 'running')
            ORDER BY id DESC LIMIT 1
            """,
            (task_id, stage),
        ).fetchone()

    def successful_stage_outputs(self, task_id: int) -> list[sqlite3.Row]:
        return list(
            self.connect().execute(
                """
                SELECT stage, summary, output, artifact_path, finished_at
                FROM stage_runs
                WHERE task_id = ? AND status = 'succeeded'
                ORDER BY id ASC
                """,
                (task_id,),
            ).fetchall()
        )

    def latest_stage_run(self, task_id: int, stage: str | None = None) -> sqlite3.Row | None:
        if stage is None:
            return self.connect().execute(
                "SELECT * FROM stage_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return self.connect().execute(
            """
            SELECT * FROM stage_runs
            WHERE task_id = ? AND stage = ?
            ORDER BY id DESC LIMIT 1
            """,
            (task_id, stage),
        ).fetchone()


class TelegramClient:
    def __init__(self, token: str, chat_id: str, http: httpx.Client | None = None):
        self.token = token.strip() if token else ""
        self.chat_id = chat_id.strip() if chat_id else ""
        self._http = http
        self._owns_http = False

    @property
    def configured(self) -> bool:
        return not is_placeholder(self.token) and not is_placeholder(self.chat_id)

    def send(self, text: str) -> SendResult:
        if not self.configured:
            logger.info("telegram skipped (empty or CHANGE_ME)")
            return SendResult(False, "skipped")
        if self._http is None:
            self._http = httpx.Client(timeout=10.0)
            self._owns_http = True
        try:
            response = self._http.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text},
            )
        except httpx.HTTPError as exc:
            logger.warning("telegram request failed: %s", type(exc).__name__)
            return SendResult(False, "error")
        if response.status_code != 200:
            logger.warning("telegram request failed: HTTP %s", response.status_code)
            return SendResult(False, "error")
        logger.info("telegram sent")
        return SendResult(True, "sent")

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()
            self._http = None


class VikunjaClient:
    """Vikunja v2 API. Authorization: Bearer ``VIKUNJA_API_TOKEN``.

    Reads stay the default. ``add_comment`` and ``upload_attachment`` write
    stage output onto a card. They never move the card.
    """

    def __init__(self, base_url: str, token: str, http: httpx.Client | None = None):
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self.enabled = not is_placeholder(self.base_url) and not is_placeholder(self.token)
        self._http = http
        self._owns_http = False

    def close(self) -> None:
        if self._owns_http and self._http is not None:
            self._http.close()
            self._http = None

    def create_task(self, project_id: int, title: str, description: str) -> int | None:
        """Create a task. Returns the new task id, or None when Vikunja refuses."""
        if not self.enabled:
            return None
        response = self._request(
            "PUT",
            f"/projects/{project_id}/tasks",
            json={"title": title, "description": description},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        if response is None or response.status_code not in {200, 201}:
            logger.warning("vikunja create task failed")
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        task_id = payload.get("id") if isinstance(payload, dict) else None
        return task_id if isinstance(task_id, int) and task_id > 0 else None

    def get_task(self, task_id: int) -> dict | None:
        payload = self._get(f"/tasks/{task_id}", params={"expand": "buckets"})
        return payload if isinstance(payload, dict) else None

    def list_comments(self, task_id: int) -> list[dict] | None:
        payload = self._get(f"/tasks/{task_id}/comments")
        if payload is None:
            return None
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            nested = payload.get("comments") or payload.get("data") or []
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        return None

    def list_attachments(self, task_id: int) -> list[dict] | None:
        payload = self._get(f"/tasks/{task_id}/attachments")
        if payload is None:
            task = self.get_task(task_id)
            if not isinstance(task, dict):
                return None
            nested = task.get("attachments")
            if nested is None:
                return []
            payload = nested
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            nested = payload.get("attachments") or payload.get("data") or []
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
        return None

    def add_comment(self, task_id: int, comment_html: str) -> bool:
        """Create a task comment. Vikunja v2.8.0 returns HTTP 201."""
        if not self.enabled:
            logger.info("vikunja comment skipped (API URL or token unset)")
            return False
        if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
            logger.warning("vikunja comment skipped: invalid task id")
            return False
        response = self._request(
            "PUT",
            f"/tasks/{task_id}/comments",
            json={"comment": comment_html},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        if response is None:
            return False
        if response.status_code not in {200, 201}:
            logger.warning("vikunja comment for task %s HTTP %s", task_id, response.status_code)
            return False
        logger.info("vikunja comment posted for task %s", task_id)
        return True

    def upload_attachment(
        self,
        task_id: int,
        filename: str,
        content: str | bytes,
        content_type: str = "text/markdown",
    ) -> bool:
        """Attach a file. Vikunja expects multipart field ``files``."""
        if not self.enabled:
            logger.info("vikunja attachment skipped (API URL or token unset)")
            return False
        if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
            logger.warning("vikunja attachment skipped: invalid task id")
            return False
        safe_name = Path(filename or "stage.md").name or "stage.md"
        payload = content.encode("utf-8") if isinstance(content, str) else content
        response = self._request(
            "PUT",
            f"/tasks/{task_id}/attachments",
            files={"files": (safe_name, payload, content_type or "text/markdown")},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
            },
        )
        if response is None:
            return False
        if response.status_code not in {200, 201}:
            logger.warning("vikunja attachment for task %s HTTP %s", task_id, response.status_code)
            return False
        logger.info("vikunja attachment uploaded for task %s", task_id)
        return True

    def ensure_bucket(self, project_id: int, view_id: int, title: str) -> tuple[int | None, str]:
        """Return a bucket id, creating the column when the token is allowed to."""
        existing = self.find_bucket_id(project_id, view_id, title)
        if existing is not None:
            return existing, ""
        if not self.enabled:
            return None, "Vikunja API URL or token is unset."
        response = self._request(
            "PUT",
            f"/projects/{project_id}/views/{view_id}/buckets",
            json={"title": title},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        if response is None:
            return None, "Vikunja create-column request failed."
        if response.status_code in {401, 403}:
            return None, (
                "Vikunja refused to create the column. Grant views_buckets_create "
                "to the hermes-bot token, or add the Killed column yourself."
            )
        if response.status_code not in {200, 201}:
            return None, f"Vikunja create-column failed: HTTP {response.status_code}."
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        bucket_id = payload.get("id") if isinstance(payload, dict) else None
        if isinstance(bucket_id, int) and bucket_id > 0:
            return bucket_id, ""
        found = self.find_bucket_id(project_id, view_id, title)
        if found is not None:
            return found, ""
        return None, "Vikunja created the column but did not return its id."

    def find_bucket_id(self, project_id: int, view_id: int, stage: str) -> int | None:
        """Find a Kanban bucket id by stage title."""
        payload = self._get(f"/projects/{project_id}/views/{view_id}/tasks")
        rows: list = []
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            nested = payload.get("buckets") or payload.get("data") or []
            if isinstance(nested, list):
                rows = nested
        wanted = identify_stage(stage)
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = row.get("title") if isinstance(row.get("title"), str) else ""
            identified = identify_stage(title)
            if wanted and identified == wanted:
                bucket_id = row.get("id")
                if isinstance(bucket_id, int) and bucket_id > 0:
                    return bucket_id
            if title.strip().casefold() == stage.strip().casefold():
                bucket_id = row.get("id")
                if isinstance(bucket_id, int) and bucket_id > 0:
                    return bucket_id
        return None

    def move_task_to_bucket(
        self,
        project_id: int,
        view_id: int,
        bucket_id: int,
        task_id: int,
    ) -> tuple[bool, str]:
        """Move a card. Needs the Vikunja permission views_buckets_tasks_update."""
        if not self.enabled:
            return False, "Vikunja API URL or token is unset."
        response = self._request(
            "POST",
            f"/projects/{project_id}/views/{view_id}/buckets/{bucket_id}/tasks",
            json={"task_id": task_id},
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        if response is None:
            return False, "Vikunja move request failed."
        if response.status_code in {200, 201}:
            logger.info("vikunja moved task %s to bucket %s", task_id, bucket_id)
            return True, ""
        if response.status_code in {401, 403}:
            return False, (
                "Vikunja refused the card move. Grant views_buckets_tasks_update "
                "to the hermes-bot token."
            )
        return False, f"Vikunja move failed: HTTP {response.status_code}."

    def bucket_task_count(self, project_id: int, view_id: int, bucket_id: int) -> int | None:
        """Count tasks already in one bucket.

        Vikunja v2.8.0 ``GET /projects/{id}/views/{view}/buckets`` always
        returns ``count: 0``. ``GET /projects/{id}/views/{view}/tasks``
        returns the same bucket objects with a real ``count`` and a
        ``tasks`` array. An empty bucket omits ``tasks``.
        """
        payload = self._get(f"/projects/{project_id}/views/{view_id}/tasks")
        rows: list = []
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            nested = payload.get("buckets") or payload.get("data") or []
            if isinstance(nested, list):
                rows = nested
        for row in rows:
            if not isinstance(row, dict):
                continue
            if _positive_int(row.get("id")) != bucket_id:
                continue
            count = row.get("count")
            if isinstance(count, int) and not isinstance(count, bool):
                return count
            # Missing or null ``tasks`` is an empty bucket, not an error.
            if "tasks" not in row or row.get("tasks") is None:
                return 0
            tasks = row.get("tasks")
            if isinstance(tasks, list):
                return len(tasks)
            return None
        return None

    def _get(self, path: str, params: dict | None = None) -> object | None:
        response = self._request(
            "GET",
            path,
            params=params,
            headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"},
        )
        if response is None:
            return None
        if response.status_code != 200:
            logger.warning("vikunja %s HTTP %s", path, response.status_code)
            return None
        try:
            return response.json()
        except ValueError:
            logger.warning("vikunja %s returned non-JSON", path)
            return None

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        headers: dict | None = None,
        json: dict | None = None,
        files: dict | None = None,
    ) -> httpx.Response | None:
        if not self.enabled:
            return None
        if self._http is None:
            self._http = httpx.Client(timeout=15.0)
            self._owns_http = True
        try:
            return self._http.request(
                method,
                f"{self.base_url}{path}",
                params=params,
                headers=headers,
                json=json,
                files=files,
            )
        except httpx.HTTPError as exc:
            logger.warning("vikunja %s failed: %s", path, type(exc).__name__)
            return None


class Gatekeeper:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        vikunja: VikunjaClient | None = None,
        telegram: TelegramClient | None = None,
    ):
        self.settings = settings
        self.store = store
        self.vikunja = vikunja or VikunjaClient(settings.vikunja_api_url, settings.vikunja_api_token)
        self.telegram = telegram or TelegramClient(settings.telegram_bot_token, settings.telegram_chat_id)
        self._pending_state: dict | None = None

    def close(self) -> None:
        self.vikunja.close()
        self.telegram.close()

    def handle_task(self, task: dict) -> GateResult:
        task_id = _positive_int(task.get("id"))
        if task_id is None:
            return GateResult(action="unresolved")
        title = task.get("title") if isinstance(task.get("title"), str) else None
        identifier = task.get("identifier") if isinstance(task.get("identifier"), str) else None
        label = (identifier or "").strip() or f"task-{task_id}"
        project_id = _positive_int(task.get("project_id"))
        buckets = parse_buckets(task)
        chosen = choose_stage(buckets)
        if chosen is None and self.vikunja.enabled:
            remote = self.vikunja.get_task(task_id)
            if remote:
                buckets = parse_buckets(remote)
                chosen = choose_stage(buckets)
                if project_id is None:
                    project_id = _positive_int(remote.get("project_id"))
                if title is None and isinstance(remote.get("title"), str):
                    title = remote["title"]
                if not (identifier or "").strip() and isinstance(remote.get("identifier"), str):
                    identifier = remote["identifier"]
                    label = identifier.strip() or label
        if chosen is None:
            self.store.upsert_task(
                task_id,
                title=_clip(title),
                identifier=identifier,
                project_id=project_id,
                track=None,
                stage=None,
                bucket_id=buckets[0].bucket_id if buckets else None,
            )
            return GateResult(action="unresolved")

        track, stage, bucket = chosen
        previous = self.store.get_task(task_id)
        previous_stage = previous["stage"] if previous is not None else None
        limit = bucket.limit if bucket.limit is not None else WIP_LIMITS.get(stage)
        blocked = self._over_wip_limit(
            track=track,
            stage=stage,
            task_id=task_id,
            project_id=project_id,
            bucket=bucket,
            previous_stage=previous_stage,
            limit=limit,
        )
        if blocked:
            needs_human = True
            last_gate = {"type": "wip_limit", "track": track, "stage": stage, "task": label}
            active_task = None
            commit_message = f"factory: WIP block {label} at {stage}"
            alert_type = "wip_limit"
            alert_message = f"WIP limit {limit} reached for {stage}. {label} was not recorded as entered."
            action = "wip_blocked"
        else:
            needs_human = stage in HUMAN_GATES
            active_task = {
                "vikunja_id": task_id,
                "identifier": label,
                "title": _clip(title) or "",
                "track": track,
                "stage": stage,
                "bucket_id": bucket.bucket_id,
            }
            commit_message = f"factory: track {track} {label} -> {stage}"
            if needs_human:
                last_gate = {"type": "human_gate", "track": track, "stage": stage, "task": label}
                alert_type = "human_gate"
                alert_message = f"Human gate: Track {track} {stage}. Task {label}."
            else:
                last_gate = None
                alert_type = None
                alert_message = None
            action = "advanced"

        remembered = self._task_memory(
            blocked=blocked,
            previous=previous,
            title=title,
            identifier=identifier,
            project_id=project_id,
            track=track,
            stage=stage,
            bucket_id=bucket.bucket_id,
            previous_stage=previous_stage,
        )
        changed = self._prepare_state(needs_human, last_gate, active_task)
        if not changed:
            self.store.upsert_task(task_id, **remembered)
            return GateResult(
                action="unchanged" if not blocked else action,
                committed=False,
                track=track,
                stage=stage,
                alerted=False,
                telegram="not_requested",
            )

        telegram = SendResult(False, "not_requested")
        if alert_message is not None:
            telegram = self._notify(f"Factory gate on {os.uname().nodename}\n{alert_message}")
            self.store.insert_alert(
                task_id=task_id,
                track=track,
                stage=stage,
                alert_type=alert_type or "gate",
                message=alert_message,
                telegram_sent=telegram.sent,
            )
        if self._pending_state is None:
            raise GatekeeperError("state change was not prepared")
        self.commit_project_state(self._pending_state, commit_message)
        self.store.upsert_task(task_id, **remembered)
        if not blocked:
            self._track_card_move(
                task_id=task_id,
                identifier=label,
                title=title or "",
                track=track,
                stage=stage,
                project_id=project_id,
            )
        return GateResult(
            action=action,
            committed=True,
            track=track,
            stage=stage,
            alerted=alert_message is not None,
            telegram=telegram.reason,
        )

    def record_strike(self, reason: str, task_id: int | None = None) -> int:
        """Record a two-strike hit in ``PROJECT_STATE.yaml`` and ``gate_alerts``.

        Strike 1 is a localized retry. Strike 2 pauses the pipeline
        (``needs_human_gate``) and sends Telegram. The coding lane still owns
        the branch revert; this method does not run ``git revert``.
        """
        path = self._state_path()
        data = _load_state(path)
        milestone = data.get("active_milestone")
        if not isinstance(milestone, dict):
            milestone = {}
            data["active_milestone"] = milestone
        count = int(milestone.get("strike_count") or 0) + 1
        milestone["strike_count"] = count
        pause = count >= 2
        flags = _flags(data)
        if pause:
            flags["needs_human_gate"] = True
        message = f"Strike {count}: {reason}"
        telegram = self._notify(f"Factory gate on {os.uname().nodename}\n{message}")
        self.store.insert_alert(
            task_id=task_id,
            track=None,
            stage=None,
            alert_type="strike_2" if pause else "strike_1",
            message=message,
            telegram_sent=telegram.sent,
        )
        data["last_gate"] = {"type": "strike_2" if pause else "strike_1", "task": task_id, "detail": _clip(reason, 200)}
        self.commit_project_state(data, f"factory: strike {count}")
        return count

    def commit_project_state(self, data: dict, message: str) -> None:
        path = self._state_path()
        repo = Path(self.settings.repo_root)
        if not (repo / ".git").exists():
            raise GatekeeperError(f"{repo} is not a git checkout")
        head = self._git("rev-parse", "HEAD")
        if head.returncode != 0:
            raise GatekeeperError(head.stderr.strip() or "git rev-parse failed")
        now = utc_now()
        data["pre_effort_utc"] = now
        data["pre_effort_sha"] = head.stdout.strip()
        data["post_effort_utc"] = now
        data["post_effort_sha"] = ""
        _dump_state(path, data)
        self._commit(_commit_subject(message))
        stamped = self._git("rev-parse", "HEAD")
        if stamped.returncode != 0:
            raise GatekeeperError(stamped.stderr.strip() or "git rev-parse failed")
        data["post_effort_sha"] = stamped.stdout.strip()
        _dump_state(path, data)
        self._commit("factory: record post_effort_sha")

    def _over_wip_limit(
        self,
        *,
        track: str,
        stage: str,
        task_id: int,
        project_id: int | None,
        bucket: BucketRef,
        previous_stage: str | None,
        limit: int | None,
    ) -> bool:
        if limit is None or previous_stage == stage:
            return False
        if (
            self.vikunja.enabled
            and project_id is not None
            and bucket.project_view_id is not None
            and bucket.bucket_id is not None
        ):
            counted = self.vikunja.bucket_task_count(project_id, bucket.project_view_id, bucket.bucket_id)
            if counted is not None:
                # The move has already happened on the board, so the task is included.
                return counted > limit
        return self.store.count_tasks(track, stage, exclude_task_id=task_id) >= limit

    def _prepare_state(self, needs_human: bool, last_gate: dict | None, active_task: dict | None) -> bool:
        data = _load_state(self._state_path())
        before = _audit_view(data)
        flags = _flags(data)
        flags["needs_human_gate"] = needs_human
        if last_gate is None:
            data.pop("last_gate", None)
        else:
            data["last_gate"] = last_gate
        if active_task is not None:
            data["active_task"] = active_task
        if _audit_view(data) == before:
            self._pending_state = None
            return False
        self._pending_state = data
        return True

    def _task_memory(
        self,
        *,
        blocked: bool,
        previous: sqlite3.Row | None,
        title: str | None,
        identifier: str | None,
        project_id: int | None,
        track: str,
        stage: str,
        bucket_id: int | None,
        previous_stage: str | None,
    ) -> dict:
        if blocked:
            return {
                "title": _clip(title),
                "identifier": identifier,
                "project_id": project_id,
                "track": previous["track"] if previous is not None else None,
                "stage": previous_stage,
                "bucket_id": previous["bucket_id"] if previous is not None else None,
            }
        return {
            "title": _clip(title),
            "identifier": identifier,
            "project_id": project_id,
            "track": track,
            "stage": stage,
            "bucket_id": bucket_id,
        }

    def _notify(self, text: str) -> SendResult:
        return self.telegram.send(text)

    def _track_card_move(
        self,
        *,
        task_id: int,
        identifier: str,
        title: str,
        track: str,
        stage: str,
        project_id: int | None,
    ) -> None:
        """Best-effort product repo update. A tracker failure never fails the webhook."""
        try:
            from product_tracker import maybe_track_card_move
        except Exception:
            logger.exception("product tracker could not be imported")
            return
        maybe_track_card_move(
            task_id=task_id,
            identifier=identifier,
            title=title,
            track=track,
            stage=stage,
            project_id=project_id,
            settings=self.settings,
        )

    def _state_path(self) -> Path:
        return Path(self.settings.repo_root) / "PROJECT_STATE.yaml"

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.settings.repo_root,
            capture_output=True,
            text=True,
            check=False,
        )

    def _commit(self, message: str) -> None:
        added = self._git("add", "--", "PROJECT_STATE.yaml")
        if added.returncode != 0:
            raise GatekeeperError(added.stderr.strip() or "git add failed")
        staged = self._git("diff", "--cached", "--quiet")
        if staged.returncode == 0:
            return
        if staged.returncode != 1:
            raise GatekeeperError(staged.stderr.strip() or "git diff failed")
        committed = self._git(
            "-c",
            "user.name=factory-gatekeeper",
            "-c",
            "user.email=factory-gatekeeper@localhost",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        )
        if committed.returncode != 0:
            detail = committed.stderr.strip() or committed.stdout.strip() or "git commit failed"
            raise GatekeeperError(detail)


def verify_only(settings: Settings) -> int:
    """Dry run for the quarterly restore drill. Does not commit or send Telegram."""
    problems: list[str] = []
    db_path = Path(settings.state_db_path)
    state_path = Path(settings.repo_root) / "PROJECT_STATE.yaml"
    if not db_path.is_file():
        problems.append(f"missing state db: {db_path}")
    else:
        store = StateStore(str(db_path))
        try:
            if not store.integrity_ok():
                problems.append("sqlite integrity_check failed")
        finally:
            store.close()
    if not state_path.is_file():
        problems.append(f"missing PROJECT_STATE.yaml: {state_path}")
    else:
        try:
            loaded = yaml.safe_load(state_path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            problems.append("PROJECT_STATE.yaml did not parse")
        else:
            if not isinstance(loaded, dict):
                problems.append("PROJECT_STATE.yaml must be a mapping")
    telegram = "configured" if _telegram_configured(settings) else "skipped"
    gemini = "configured" if not is_placeholder(settings.gemini_api_key) else "skipped"
    if problems:
        print("verify: failed")
        for problem in problems:
            print(f"- {problem}")
        print(f"telegram={telegram}")
        print(f"gemini={gemini}")
        return 1
    print(f"verify: ok db={db_path} yaml={state_path} telegram={telegram} gemini={gemini}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gatekeeper")
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="check the state db and PROJECT_STATE.yaml; do not commit or alert",
    )
    args = parser.parse_args(argv)
    if not args.verify_only:
        parser.error("pass --verify-only (factory_runner imports the gate for live events)")
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"gatekeeper: {exc}")
        return 2
    return verify_only(settings)


def _telegram_configured(settings: Settings) -> bool:
    return not is_placeholder(settings.telegram_bot_token) and not is_placeholder(settings.telegram_chat_id)


def _env_or_default(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    if is_placeholder(value):
        return default
    return value


def _optional_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if is_placeholder(value):
        return ""
    return value


def _artifacts_public_url_from_env() -> str:
    for name in ("ARTIFACTS_PUBLIC_URL", "ARTIFACTS_BASE_URL"):
        value = os.environ.get(name, "").strip()
        if value and not is_placeholder(value):
            return value.rstrip("/")
    return ""


def _parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise ValueError(f"FACTORY_BIND_PORT must be an integer, got {value!r}") from exc
    if port < 1 or port > 65535:
        raise ValueError(f"FACTORY_BIND_PORT out of range: {port}")
    return port


def _parse_gemini_max_attempts(value: str) -> int:
    try:
        attempts = int(value)
    except ValueError as exc:
        raise ValueError(f"GEMINI_MAX_ATTEMPTS must be an integer, got {value!r}") from exc
    if attempts < 1 or attempts > 8:
        raise ValueError(f"GEMINI_MAX_ATTEMPTS out of range: {attempts}")
    return attempts


def _parse_gemini_web_search_max_output_tokens(value: str) -> int:
    try:
        tokens = int(value)
    except ValueError as exc:
        raise ValueError(
            f"GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS must be an integer, got {value!r}"
        ) from exc
    # Stay inside Gemini 4 Hydrogen's default single-segment output cap.
    if tokens < 1 or tokens > 65536:
        raise ValueError(f"GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS out of range: {tokens}")
    return tokens


def _parse_gemini_delay(name: str, value: str) -> float:
    try:
        delay = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if delay < 0 or delay > 120:
        raise ValueError(f"{name} out of range: {delay}")
    return delay


def _parse_gemini_flag(name: str, value: str, *, default: bool) -> bool:
    text = value.strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false, got {value!r}")


def _parse_gemini_web_search_stages(value: str) -> tuple[str, ...]:
    text = value.strip()
    if not text:
        return ()
    chunks = [part.strip() for part in re.split(r"[|;]", text) if part.strip()] if re.search(r"[|;]", text) else [text]
    stages: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        identified = identify_stage(chunk)
        matched = [identified[1]] if identified else _known_stages_in(chunk)
        if not matched:
            matched = [chunk]
        for canonical in matched:
            if canonical in seen:
                continue
            seen.add(canonical)
            stages.append(canonical)
    return tuple(stages)


def _known_stages_in(text: str) -> list[str]:
    """Find known board titles inside a free-form stage list.

    Stage titles can contain commas, so a comma-separated list cannot be
    split blindly. Longer titles are matched first.
    """
    haystack = text.casefold()
    ranked: list[tuple[int, str, str]] = []
    for stages in TRACKS.values():
        for stage in stages:
            ranked.append((len(stage), stage, stage.casefold()))
            short = _STAGE_PREFIX.sub("", stage).strip()
            if short and short != stage:
                ranked.append((len(short), stage, short.casefold()))
    ranked.sort(key=lambda item: item[0], reverse=True)
    found: list[tuple[int, str]] = []
    occupied = [False] * len(haystack)
    for _length, canonical, needle in ranked:
        start = 0
        while True:
            index = haystack.find(needle, start)
            if index < 0:
                break
            end = index + len(needle)
            if not any(occupied[index:end]):
                for pos in range(index, end):
                    occupied[pos] = True
                found.append((index, canonical))
                break
            start = index + 1
    found.sort(key=lambda item: item[0])
    ordered: list[str] = []
    seen: set[str] = set()
    for _index, canonical in found:
        if canonical in seen:
            continue
        seen.add(canonical)
        ordered.append(canonical)
    return ordered


def _positive_int(*values: object) -> int | None:
    for value in values:
        if isinstance(value, bool) or value is None:
            continue
        try:
            number = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if number > 0:
            return number
    return None


def _clip(value: str | None, limit: int = 120) -> str | None:
    if value is None:
        return None
    text = " ".join(value.split())
    return text[:limit]


def _commit_subject(message: str) -> str:
    text = " ".join(message.split())
    if not text.startswith("factory:"):
        text = f"factory: {text}"
    return text[:120]


def _flags(data: dict) -> dict:
    flags = data.get("recovery_flags")
    if not isinstance(flags, dict):
        flags = {}
        data["recovery_flags"] = flags
    return flags


def _audit_view(data: dict) -> object:
    flags = data.get("recovery_flags") if isinstance(data.get("recovery_flags"), dict) else {}
    milestone = data.get("active_milestone") if isinstance(data.get("active_milestone"), dict) else {}
    return (
        data.get("active_task"),
        flags.get("needs_human_gate"),
        data.get("last_gate"),
        milestone.get("strike_count"),
    )


def _load_state(path: Path) -> dict:
    if not path.is_file():
        raise GatekeeperError(f"PROJECT_STATE.yaml not found at {path}")
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise GatekeeperError("PROJECT_STATE.yaml did not parse") from exc
    if not isinstance(loaded, dict):
        raise GatekeeperError("PROJECT_STATE.yaml must be a mapping")
    return loaded


def _dump_state(path: Path, data: dict) -> None:
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
        encoding="utf-8",
    )


if __name__ == "__main__":
    raise SystemExit(main())
