"""Per-product Git tracker for factory discovery and delivery work.

Each product gets a local working copy with ``PROJECT_STATE.yaml``,
``ACTIVITY_LOG.md``, ``STATUS.md``, ``docs/PRD.md``, ``docs/discovery/``,
and ``data/competitor.db``. Every recorded action updates those files, commits
locally, and pushes to GitHub only when ``PRODUCT_GIT_SYNC=true``. A failed
or disabled push never crashes a stage run: the local commit stays, and
``sync.pending_push`` is set so a later ``sync`` can retry.

The factory runner calls this module only when a product repo mapping or
``PRODUCT_REPOS_DIR`` is configured. Existing deployments stay unchanged
when those settings are empty.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from gatekeeper import HUMAN_GATES, TRACKS, is_placeholder
from competitor_db import PricingDatabase, default_competitor_db_path, parse_pricing_data_block

logger = logging.getLogger("product_tracker")

SCHEMA_VERSION = "1.6.0"
DEFAULT_REPOS_DIR = "/srv/factory/repos"
DEFAULT_ENV_FILE = "/srv/factory/.env"
DEFAULT_OWNER = "David Austin"
DEFAULT_PRD_PATH = "docs/PRD.md"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema" / "PRODUCT_STATE_SCHEMA.yaml"

STAGE_STATUS_VALUES = (
    "not_started",
    "running",
    "succeeded",
    "failed",
    "skipped",
    "blocked",
    "awaiting_review",
)
PRODUCT_STATUS_VALUES = ("in_play", "on_hold", "killed", "launched")
STATUS_MAP = {
    "discovery": "in_play",
    "building": "in_play",
    "gate_review": "in_play",
    "in_play": "in_play",
    "paused": "on_hold",
    "pending": "on_hold",
    "on_hold": "on_hold",
    "killed": "killed",
    "terminated": "killed",
    "launched": "launched",
}
SCENARIO_KEYS = (
    "one_time",
    "recurring",
    "tiered",
    "usage_based",
    "hybrid",
    "freemium_or_trial",
    "custom_quote",
)

_SLUG = re.compile(r"[^a-z0-9]+")
_SAFE_FILE = re.compile(r"[^A-Za-z0-9._-]+")

PRD_TEMPLATE = """# {name}

## Problem
Describe the problem this product solves.

## Users
Who has this problem, and who pays.

## Scope
What the first version includes.

## Non-goals
What this product will not do yet.

## Acceptance criteria
- [ ] Criterion 1
- [ ] Criterion 2
"""


class ProductTrackerError(RuntimeError):
    """A product tracking update could not be finished."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(value: str) -> str:
    text = _SLUG.sub("-", (value or "").strip().lower()).strip("-")
    return text or "product"


def load_factory_env(path: str | Path | None = None) -> Path | None:
    """Load the factory env file without overriding variables already set.

    The runner itself does not read ``.env``; systemd injects it. CLI commands
    such as ``sync`` and ``backfill`` are often run by hand, so they load the
    same file. Missing files are ignored. Secret values are never logged.
    """
    raw = str(path or os.environ.get("FACTORY_ENV_FILE") or DEFAULT_ENV_FILE).strip()
    if not raw or is_placeholder(raw):
        return None
    env_path = Path(raw).expanduser()
    if not env_path.is_file():
        return None
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        logger.warning("could not read factory env file")
        return None
    for line in text.splitlines():
        parsed = _parse_env_line(line)
        if parsed is None:
            continue
        key, value = parsed
        if key not in os.environ:
            os.environ[key] = value
    return env_path


def repos_dir_from_env(override: str | None = None) -> Path:
    raw = (override or os.environ.get("PRODUCT_REPOS_DIR", "")).strip()
    if not raw or is_placeholder(raw):
        raw = DEFAULT_REPOS_DIR
    return Path(raw).expanduser()


def git_sync_enabled(override: bool | None = None) -> bool:
    if override is not None:
        return bool(override)
    return _env_flag("PRODUCT_GIT_SYNC", default=False)


def tracking_configured(
    *,
    repos_dir: str | None = None,
    repo_map: str | None = None,
) -> bool:
    """True when the runner should write per-product tracking files."""
    directory = (repos_dir if repos_dir is not None else os.environ.get("PRODUCT_REPOS_DIR", "")).strip()
    mapping = (repo_map if repo_map is not None else os.environ.get("PRODUCT_REPO_MAP", "")).strip()
    if directory and not is_placeholder(directory):
        return True
    if mapping and not is_placeholder(mapping):
        return True
    return False


def parse_repo_map(value: str | None = None) -> dict[str, str]:
    """Read PRODUCT_REPO_MAP as JSON or ``key:slug`` pairs."""
    raw = (value if value is not None else os.environ.get("PRODUCT_REPO_MAP", "")).strip()
    if not raw or is_placeholder(raw):
        return {}
    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("PRODUCT_REPO_MAP is not valid JSON")
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {str(key).strip(): slugify(str(item)) for key, item in loaded.items() if str(key).strip()}
    mapping: dict[str, str] = {}
    for chunk in re.split(r"[,;]", raw):
        piece = chunk.strip()
        if not piece or ":" not in piece:
            continue
        key, slug = piece.split(":", 1)
        if key.strip() and slug.strip():
            mapping[key.strip()] = slugify(slug)
    return mapping


def resolve_product_slug(
    *,
    task_id: int | None = None,
    identifier: str = "",
    title: str = "",
    repo_map: dict[str, str] | None = None,
) -> str:
    mapping = repo_map if repo_map is not None else parse_repo_map()
    keys = []
    if task_id is not None:
        keys.append(str(task_id))
    if identifier.strip():
        keys.append(identifier.strip())
    if title.strip():
        keys.append(title.strip())
    for key in keys:
        if key in mapping:
            return mapping[key]
        lowered = key.casefold()
        for mapped_key, slug in mapping.items():
            if mapped_key.casefold() == lowered:
                return slug
    if identifier.strip():
        return slugify(identifier)
    if title.strip():
        return slugify(title)
    if task_id is not None:
        return f"task-{task_id}"
    return "product"


def product_repo_path(slug: str, repos_dir: str | Path | None = None) -> Path:
    root = Path(repos_dir) if repos_dir is not None else repos_dir_from_env()
    return root / slugify(slug)


def load_schema(path: Path | None = None) -> dict[str, Any]:
    schema_path = path or SCHEMA_PATH
    loaded = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ProductTrackerError("PRODUCT_STATE_SCHEMA.yaml must be a mapping")
    return loaded


def validate_product_state(data: dict[str, Any], schema: dict[str, Any] | None = None) -> list[str]:
    """Return plain-language problems. An empty list means the file is valid."""
    document = schema or load_schema()
    definitions = document.get("definitions") if isinstance(document.get("definitions"), dict) else {}
    product_schema = definitions.get("productState")
    if not isinstance(product_schema, dict):
        return ["schema is missing definitions.productState"]
    return _validate(data, product_schema, document, "$")


def validate_pricing_scenarios(data: dict[str, Any], schema: dict[str, Any] | None = None) -> list[str]:
    document = schema or load_schema()
    definitions = document.get("definitions") if isinstance(document.get("definitions"), dict) else {}
    pricing_schema = definitions.get("pricingScenarios")
    if not isinstance(pricing_schema, dict):
        return ["schema is missing definitions.pricingScenarios"]
    return _validate(data, pricing_schema, document, "$.pricing_scenarios")


def empty_stage_progress() -> dict[str, Any]:
    return {
        "status": "not_started",
        "run_count": 0,
        "last_run_at": None,
        "artifact_path": None,
        "source_count": 0,
        "summary": "",
        "artifact_history": [],
        "model_run_id": None,
        "deeper_focus": [],
    }


def empty_pricing_scenarios() -> dict[str, list]:
    return {key: [] for key in SCENARIO_KEYS}


def all_stage_titles() -> list[str]:
    titles: list[str] = []
    for track in ("A", "B"):
        titles.extend(TRACKS[track])
    return titles


def default_product_state(
    *,
    slug: str,
    name: str,
    owner: str = DEFAULT_OWNER,
    github_repo: str = "",
    vikunja_project_id: int | None = None,
    vikunja_task_id: int | None = None,
    vikunja_card_url: str = "",
    google_drive_folder_id: str = "",
    product_id: str = "",
) -> dict[str, Any]:
    now = utc_now()
    clean_slug = slugify(slug)
    return {
        "schema_version": SCHEMA_VERSION,
        "product_id": product_id or clean_slug,
        "slug": clean_slug,
        "name": name.strip() or clean_slug,
        "description": "",
        "analysis_focus": "",
        "owner": owner.strip() or DEFAULT_OWNER,
        "created_at": now,
        "updated_at": now,
        "status": "in_play",
        "current_track": "A",
        "current_stage": TRACKS["A"][0],
        "next_gate": "10. Human Go/No-Go Review Gate",
        "key_differentiators": [],
        "parent_product_slug": "",
        "parent_task_id": None,
        "repo_needed": False,
        "blocked_on": None,
        "github_repo": github_repo,
        "vikunja_project_id": vikunja_project_id,
        "vikunja_task_id": vikunja_task_id,
        "vikunja_card_url": vikunja_card_url,
        "google_drive_folder_id": google_drive_folder_id,
        "prd_path": DEFAULT_PRD_PATH,
        "prd_version": "0.1.0",
        "prd_updated_at": None,
        "prd_commit_sha": None,
        "source_of_truth": "github",
        "drive_assets": [],
        "stages": {title: empty_stage_progress() for title in all_stage_titles()},
        "metrics": {
            "target_icp_revenue_min_usd": None,
            "target_icp_revenue_max_usd": None,
            "estimated_gross_margin_pct": {"low": None, "base": None, "high": None, "notes": ""},
            "validation_interviews_target": 0,
            "validation_interviews_completed": 0,
            "target_conversion_rate_pct": None,
            "custom_metrics": [],
        },
        "pricing_scenarios": empty_pricing_scenarios(),
        "pricing_strategy": {
            "selected_scenario_type": None,
            "selected_label": "",
            "positioning": None,
            "rationale": "",
            "decided_by": "",
            "decided_at": None,
            "decision_id": None,
        },
        "pricing_comparison": {
            "price_basis": "",
            "our_normalized_amount_usd": None,
            "market_median_usd": None,
            "market_low_usd": None,
            "market_high_usd": None,
            "percentile_vs_market": None,
            "analysis_run_id": None,
            "compared_at": None,
        },
        "icp": {"name": "", "description": "", "segment_label": "", "decided_at": None},
        "feature_summary": {
            "feature_count": 0,
            "noteworthy_features": [],
            "white_space_features": [],
            "widespread_features": [],
            "our_offer_unmatched_noteworthy": [],
            "our_advantages": [],
            "scan_id": None,
            "large_competitor_count": 0,
            "smaller_competitor_count": 0,
            "unclassified_competitor_count": 0,
        },
        "value_chain": {
            "mapped_at": None,
            "run_number": 0,
            "step_count": 0,
            "player_count": 0,
            "approved_exclusion_count": 0,
        },
        "decisions": [],
        "open_questions": [],
        "gate_reviews": [],
        "pivots": [],
        "status_history": [],
        "model_runs": [],
        "prd_consistency_checks": [],
        "repo_provisioning": {
            "created_by": "manual",
            "created_at": None,
            "visibility": "private",
            "default_branch": "main",
            "auth_method": "fine_grained_token",
            "last_push_status": "not_configured",
            "last_push_error": "",
        },
        "sources": [],
        "assumptions": [],
        "risks": [],
        "validation_experiments": [],
        "market": {"target_regions": [], "base_currency": "USD"},
        "data_freshness": {"pricing_last_scraped_at": None, "stale_after_days": 90},
        "approvals": [],
        "manual_steps_remaining": [],
        "authored_by": "factory_model",
        "sync": {
            "last_synced_at": None,
            "last_commit_sha": None,
            "pending_push": False,
        },
    }


def next_decision_id(decisions: list[Any]) -> str:
    highest = 0
    for item in decisions:
        if not isinstance(item, dict):
            continue
        raw = str(item.get("decision_id") or "")
        match = re.fullmatch(r"dec-(\d+)", raw)
        if match:
            highest = max(highest, int(match.group(1)))
    return f"dec-{highest + 1:04d}"


def next_gate_id(reviews: list[Any]) -> str:
    highest = 0
    for item in reviews:
        if not isinstance(item, dict):
            continue
        match = re.fullmatch(r"gate-(\d+)", str(item.get("gate_id") or ""))
        if match:
            highest = max(highest, int(match.group(1)))
    return f"gate-{highest + 1:04d}"


def _apply_title_remap(state: dict[str, Any], remap: dict[str, str], inserted: str) -> None:
    from gatekeeper import TRACKS

    stages = state.get("stages")
    if not isinstance(stages, dict):
        return
    remapped: dict[str, Any] = {}
    for title, entry in stages.items():
        dest = remap.get(title, title)
        if dest in remapped and title not in remap:
            continue
        remapped[dest] = entry
    for title in TRACKS["A"]:
        remapped.setdefault(title, empty_stage_progress())
    fresh = remapped.get(inserted)
    if isinstance(fresh, dict) and not fresh.get("artifact_path") and not fresh.get("run_count"):
        fresh["status"] = "not_started"
    remapped[inserted] = remapped.get(inserted) or empty_stage_progress()
    state["stages"] = remapped
    history = state.get("stage_title_history")
    if not isinstance(history, list):
        history = []
    history.extend({"from": old, "to": new} for old, new in remap.items())
    state["stage_title_history"] = history
    current = str(state.get("current_stage") or "")
    if current in remap:
        state["current_stage"] = remap[current]
    next_gate = str(state.get("next_gate") or "")
    if next_gate in remap:
        state["next_gate"] = remap[next_gate]
    for collection in ("decisions", "open_questions", "gate_reviews"):
        rows = state.get(collection)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("stage") in remap:
                row["stage"] = remap[str(row.get("stage"))]


def _remap_track_a_stages(state: dict[str, Any]) -> None:
    """Move old Track A titles forward. Safe to run twice."""
    from gatekeeper import TRACK_A_TITLE_REMAP, TRACK_A_TITLE_REMAP_150

    stages = state.get("stages")
    if not isinstance(stages, dict):
        return
    if "02. Market & Competitor Wide Scan" in stages and "02. Market Landscape & Trends" not in stages:
        _apply_title_remap(state, TRACK_A_TITLE_REMAP_150, "02. Market Landscape & Trends")
        stages = state.get("stages") if isinstance(state.get("stages"), dict) else {}
    if "04. ICP & Pain-Point Validation" in stages:
        _apply_title_remap(state, TRACK_A_TITLE_REMAP, "04. Key Differentiator Stress-Test")


def migrate_product_state(state: dict[str, Any]) -> dict[str, Any]:
    """Upgrade a 1.1.0 product state to 1.2.0 without dropping recorded facts."""
    migrated = dict(state)
    old_status = str(migrated.get("status") or "")
    mapped = STATUS_MAP.get(old_status, old_status if old_status in PRODUCT_STATUS_VALUES else "in_play")
    migrated["status"] = mapped
    migrated["schema_version"] = SCHEMA_VERSION
    defaults = default_product_state(
        slug=str(migrated.get("slug") or "product"),
        name=str(migrated.get("name") or migrated.get("slug") or "product"),
    )
    for key, value in defaults.items():
        if key not in migrated or migrated[key] is None:
            migrated[key] = value
    _remap_track_a_stages(migrated)
    stages = migrated.get("stages")
    if isinstance(stages, dict):
        for title, entry in list(stages.items()):
            if not isinstance(entry, dict):
                stages[title] = empty_stage_progress()
                continue
            entry.setdefault("artifact_history", [])
            entry.setdefault("model_run_id", None)
            entry.setdefault("deeper_focus", [])
            if old_status == "gate_review" and title == migrated.get("current_stage"):
                entry["status"] = "awaiting_review"
            stages[title] = entry
    decisions = migrated.get("decisions")
    if isinstance(decisions, list):
        rewritten = []
        for index, item in enumerate(decisions, start=1):
            if not isinstance(item, dict):
                continue
            row = dict(item)
            raw_id = str(row.get("decision_id") or "")
            if not re.fullmatch(r"dec-\d+", raw_id):
                if raw_id.startswith("gate-") and not row.get("gate_id"):
                    row["gate_id"] = raw_id
                row["decision_id"] = f"dec-{index:04d}"
            if not row.get("choice") and row.get("decision"):
                row["choice"] = row.get("decision")
            if row.get("choice") == "terminate":
                row["choice"] = "kill"
            reason = row.get("reason") if isinstance(row.get("reason"), dict) else {}
            text = str(reason.get("reason_text") or row.get("rationale") or row.get("choice") or "recorded")
            row["reason"] = {
                "reason_category": reason.get("reason_category"),
                "reason_text": text,
                "evidence_refs": list(reason.get("evidence_refs") or row.get("evidence_refs") or []),
                "pattern_ids": list(reason.get("pattern_ids") or []),
            }
            row.setdefault("authored_by", "owner")
            for legacy in ("decision", "decided_at", "approved_changes", "rationale"):
                row.pop(legacy, None)
            rewritten.append(row)
        migrated["decisions"] = rewritten
    questions = migrated.get("open_questions")
    if isinstance(questions, list):
        for item in questions:
            if isinstance(item, dict):
                item.setdefault("raised_at", None)
                item.setdefault("owner", "")
    summary = migrated.get("feature_summary")
    if isinstance(summary, dict):
        if "noteworthy_features" not in summary and "requisite_features" in summary:
            summary["noteworthy_features"] = summary.get("requisite_features") or []
        if "widespread_features" not in summary and "table_stakes_features" in summary:
            summary["widespread_features"] = summary.get("table_stakes_features") or []
        if "our_offer_unmatched_noteworthy" not in summary:
            summary["our_offer_unmatched_noteworthy"] = (
                summary.get("our_missing_requisites") or summary.get("our_gaps") or []
            )
        for legacy in (
            "requisite_features",
            "table_stakes_features",
            "our_gaps",
            "our_missing_requisites",
        ):
            summary.pop(legacy, None)
        migrated["feature_summary"] = summary
    scenarios = migrated.get("pricing_scenarios")
    if isinstance(scenarios, dict):
        for rows in scenarios.values():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict) and "target_segment" in row and "plan_audience" not in row:
                    row["plan_audience"] = row.pop("target_segment")
    if mapped != old_status and old_status:
        history = migrated.setdefault("status_history", [])
        if isinstance(history, list):
            history.append(
                {
                    "from": old_status,
                    "to": mapped,
                    "changed_at": utc_now(),
                    "decision_id": None,
                }
            )
    return migrated


def parse_stage_outputs_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    marker = "```json stage_outputs"
    start = text.find(marker)
    if start == -1:
        start = text.find("```stage_outputs")
        marker = "```stage_outputs" if start != -1 else marker
    if start == -1:
        return None
    body_start = start + len(marker)
    end = text.find("```", body_start)
    if end == -1:
        return None
    try:
        loaded = json.loads(text[body_start:end].strip())
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def render_status_md(state: dict[str, Any]) -> str:
    """Human-readable dashboard generated from PROJECT_STATE.yaml."""
    lines = [
        f"# {state.get('name') or state.get('slug') or 'Product'}",
        "",
        f"- Product id: {state.get('product_id')}",
        f"- Slug: {state.get('slug')}",
        f"- Owner: {state.get('owner')}",
        f"- Status: {state.get('status')}",
        f"- Track: {state.get('current_track')}",
        f"- Current stage: {state.get('current_stage')}",
        f"- Next gate: {state.get('next_gate') or 'none'}",
        f"- Blocked on: {state.get('blocked_on') or 'none'}",
        f"- Updated: {state.get('updated_at')}",
        "",
        "## Links",
        "",
        f"- GitHub: {state.get('github_repo') or 'not set'}",
        f"- Vikunja card: {state.get('vikunja_card_url') or 'not set'}",
        f"- Drive folder: {state.get('google_drive_folder_id') or 'not set'}",
        f"- PRD: {state.get('prd_path')} (version {state.get('prd_version')})",
        "",
        "## Stage progress",
        "",
        "| Stage | Status | Runs | Last run | Summary |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    stages = state.get("stages") if isinstance(state.get("stages"), dict) else {}
    for title in all_stage_titles():
        entry = stages.get(title) if isinstance(stages.get(title), dict) else empty_stage_progress()
        summary = str(entry.get("summary") or "").replace("|", "/")
        lines.append(
            f"| {title} | {entry.get('status')} | {entry.get('run_count')} | "
            f"{entry.get('last_run_at') or ''} | {summary} |"
        )
    metrics = state.get("metrics") if isinstance(state.get("metrics"), dict) else {}
    margin = metrics.get("estimated_gross_margin_pct")
    lines.extend(
        [
            "",
            "## Metrics",
            "",
            f"- Target ICP revenue: {metrics.get('target_icp_revenue_min_usd')} to {metrics.get('target_icp_revenue_max_usd')} USD",
            f"- Estimated gross margin: {margin}",
            f"- Validation interviews: {metrics.get('validation_interviews_completed')} / {metrics.get('validation_interviews_target')}",
            f"- Target conversion rate: {metrics.get('target_conversion_rate_pct')}",
            "",
            "## Decisions",
            "",
        ]
    )
    decisions = state.get("decisions") if isinstance(state.get("decisions"), list) else []
    if not decisions:
        lines.append("No decisions recorded yet.")
    else:
        for item in decisions:
            if not isinstance(item, dict):
                continue
            gate = "gate" if item.get("is_gate") else "stage"
            lines.append(
                f"- {item.get('decision_id')}: {item.get('topic')} -> {item.get('choice')} "
                f"({gate}, {item.get('stage')})"
            )
    questions = state.get("open_questions") if isinstance(state.get("open_questions"), list) else []
    lines.extend(["", "## Open questions", ""])
    open_items = [item for item in questions if isinstance(item, dict) and item.get("status") == "open"]
    if not open_items:
        lines.append("No open questions.")
    else:
        for item in open_items:
            lines.append(f"- {item.get('id')}: {item.get('question')}")
    sync = state.get("sync") if isinstance(state.get("sync"), dict) else {}
    lines.extend(
        [
            "",
            "## Sync",
            "",
            f"- Previous content commit: {sync.get('last_commit_sha') or 'none'}",
            f"- Last GitHub sync: {sync.get('last_synced_at') or 'none'}",
            f"- Pending push: {sync.get('pending_push')}",
            "- Current HEAD is `git rev-parse HEAD`. A commit cannot store its own SHA.",
            "",
        ]
    )
    return "\n".join(lines)


class ProductTracker:
    """Read and write one product working copy."""

    def __init__(
        self,
        repo: str | Path,
        *,
        git_sync: bool | None = None,
        schema_path: Path | None = None,
    ):
        self.repo = Path(repo)
        self.git_sync = git_sync_enabled(git_sync)
        self.schema_path = schema_path or SCHEMA_PATH

    @property
    def state_path(self) -> Path:
        return self.repo / "PROJECT_STATE.yaml"

    @property
    def activity_path(self) -> Path:
        return self.repo / "ACTIVITY_LOG.md"

    @property
    def status_path(self) -> Path:
        return self.repo / "STATUS.md"

    @property
    def competitor_path(self) -> Path:
        return default_competitor_db_path(self.repo)

    @property
    def pricing_path(self) -> Path:
        return self.competitor_path

    def load_state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            raise ProductTrackerError(f"PROJECT_STATE.yaml not found at {self.state_path}")
        loaded = yaml.safe_load(self.state_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ProductTrackerError("PROJECT_STATE.yaml must be a mapping")
        return migrate_product_state(loaded)

    def save_state(self, state: dict[str, Any]) -> None:
        problems = validate_product_state(state, load_schema(self.schema_path))
        if problems:
            raise ProductTrackerError("PROJECT_STATE.yaml failed schema checks: " + "; ".join(problems[:8]))
        self.state_path.write_text(
            yaml.safe_dump(state, sort_keys=False, allow_unicode=True, default_flow_style=False),
            encoding="utf-8",
        )

    def append_activity(self, action: str, detail: str = "", *, event_key: str | None = None) -> None:
        """Append one timestamped line.

        Events without a key are always written, so a later rerun with the same
        summary is kept. When an event key is present, skip only if that exact
        key was already logged.
        """
        stamp = utc_now()
        payload = action.strip()
        if detail.strip():
            payload += f" | {detail.strip()}"
        key = (event_key or "").strip()
        if key:
            payload += f" | key={key}"
        line = f"- {stamp} | {payload}"
        if not self.activity_path.is_file():
            self.activity_path.write_text("# Activity log\n\n", encoding="utf-8")
        existing = self.activity_path.read_text(encoding="utf-8")
        if key and _activity_key_logged(existing, key):
            return
        with self.activity_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def render_status(self, state: dict[str, Any] | None = None) -> None:
        current = state if state is not None else self.load_state()
        self.status_path.write_text(render_status_md(current), encoding="utf-8")

    def ensure_layout(self, state: dict[str, Any]) -> None:
        self.repo.mkdir(parents=True, exist_ok=True)
        (self.repo / "docs" / "discovery").mkdir(parents=True, exist_ok=True)
        gitkeep = self.repo / "docs" / "discovery" / ".gitkeep"
        if not gitkeep.exists():
            gitkeep.write_text("", encoding="utf-8")
        prd = self.repo / DEFAULT_PRD_PATH
        if not prd.exists():
            prd.write_text(PRD_TEMPLATE.format(name=state.get("name") or state.get("slug")), encoding="utf-8")
        gitignore = self.repo / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text("__pycache__/\n*.py[cod]\n*.db-wal\n*.db-shm\n", encoding="utf-8")
        db = PricingDatabase(self.pricing_path)
        try:
            db.init()
        finally:
            db.close()
        if not self.activity_path.exists():
            self.activity_path.write_text("# Activity log\n\n", encoding="utf-8")

    def commit_and_sync(self, message: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
        """Write state, log, and STATUS.md, then make one commit for this action.

        ``last_commit_sha`` stores the parent content commit. A commit cannot
        contain its own hash. When Git sync is on, the pushed commit already
        records ``pending_push: false``. If the push fails, one follow-up local
        commit records ``pending_push: true``.
        """
        current = state if state is not None else self.load_state()
        self._ensure_git()
        parent = self._git_stdout("rev-parse", "HEAD") if self._git_ok() else None
        current["updated_at"] = utc_now()
        sync = current.setdefault("sync", {})
        previous_synced_at = sync.get("last_synced_at")
        sync["last_commit_sha"] = parent
        if self.git_sync:
            sync["pending_push"] = False
            sync["last_synced_at"] = utc_now()
        else:
            sync["pending_push"] = True
        self.save_state(current)
        self.render_status(current)
        self._git_commit(message)
        if self.git_sync and not self._git_push():
            current = self.load_state()
            current["updated_at"] = utc_now()
            current.setdefault("sync", {})
            current["sync"]["pending_push"] = True
            current["sync"]["last_synced_at"] = previous_synced_at
            current["sync"]["last_commit_sha"] = self._git_stdout("rev-parse", "HEAD")
            self.save_state(current)
            self.render_status(current)
            self._git_commit("product: record pending push")
        return self.load_state()

    def record_action(self, action: str, detail: str = "", *, commit: bool = True) -> dict[str, Any]:
        state = self.load_state()
        self.append_activity(action, detail)
        if not commit:
            state["updated_at"] = utc_now()
            self.save_state(state)
            self.render_status(state)
            return state
        return self.commit_and_sync(f"product: {action}", state)

    def record_stage(
        self,
        stage: str,
        status: str,
        *,
        summary: str = "",
        artifact_path: str | None = None,
        source_count: int = 0,
        artifact_text: str | None = None,
        track: str | None = None,
        event_key: str | None = None,
        gemini: Any = None,
    ) -> dict[str, Any]:
        if status not in STAGE_STATUS_VALUES:
            raise ProductTrackerError(f"unknown stage status: {status}")
        state = self.load_state()
        stages = state.setdefault("stages", {})
        entry = stages.get(stage) if isinstance(stages.get(stage), dict) else empty_stage_progress()
        if status == "running":
            entry["run_count"] = int(entry.get("run_count") or 0) + 1
        entry["status"] = status
        entry["last_run_at"] = utc_now()
        if summary:
            entry["summary"] = summary
        if source_count:
            entry["source_count"] = int(source_count)
        copied = None
        if artifact_text is not None:
            copied = self.copy_discovery_writeup(stage, artifact_text)
        if artifact_path or copied:
            entry["artifact_path"] = copied or artifact_path
        stages[stage] = entry
        if track in {"A", "B"}:
            state["current_track"] = track
        state["current_stage"] = stage
        state["next_gate"] = _next_gate(state.get("current_track"), stage)
        if state.get("status") not in {"killed", "launched", "on_hold"}:
            state["status"] = "in_play"
        if stage in HUMAN_GATES:
            entry["status"] = "awaiting_review"
            stages[stage] = entry
            state["blocked_on"] = f"awaiting review at {stage}"
        elif status == "failed":
            state["blocked_on"] = f"{stage} failed"
        elif status == "succeeded":
            state["blocked_on"] = None
        if artifact_text:
            self.apply_stage_outputs(state, stage, artifact_text)
        from gatekeeper import stage_key

        if artifact_text and stage_key(stage) == "market_landscape":
            self.ingest_landscape(artifact_text)
        if artifact_text and stage_key(stage) == "differentiator":
            self.ingest_differentiator(artifact_text)
        if artifact_text and stage_key(stage) == "competitor_scan":
            counts = self.ingest_stage_pricing(artifact_text, event_key=event_key, gemini=gemini)
            if counts:
                self.refresh_pricing_summaries(state)
        self.append_activity("stage", f"{stage} {status}", event_key=event_key)
        return self.commit_and_sync(f"product: {stage} {status}", state)

    def record_decision(
        self,
        *,
        topic: str,
        choice: str,
        rationale: str,
        decided_by: str,
        stage: str = "",
        is_gate: bool = False,
        quantifiable_impact: str = "",
    ) -> dict[str, Any]:
        state = self.load_state()
        decisions = state.setdefault("decisions", [])
        decision_id = next_decision_id(decisions)
        decisions.append(
            {
                "decision_id": decision_id,
                "date": utc_now(),
                "stage": stage or str(state.get("current_stage") or ""),
                "is_gate": bool(is_gate),
                "topic": topic,
                "choice": choice,
                "reason": {
                    "reason_category": None,
                    "reason_text": rationale or choice,
                    "evidence_refs": [],
                    "pattern_ids": [],
                },
                "decided_by": decided_by,
                "authored_by": "owner",
                "quantifiable_impact": quantifiable_impact,
            }
        )
        self.append_activity("decision", f"{decision_id} {topic}")
        return self.commit_and_sync(f"product: decision {decision_id}", state)

    def copy_discovery_writeup(self, stage: str, text: str) -> str:
        discovery = self.repo / "docs" / "discovery"
        discovery.mkdir(parents=True, exist_ok=True)
        from gatekeeper import stage_key

        if stage_key(stage) == "market_landscape":
            filename = "02-market-landscape-trends.md"
        elif stage_key(stage) == "differentiator":
            filename = "04-key-differentiator-stress-test.md"
        else:
            filename = _SAFE_FILE.sub("-", stage).strip("-").lower() + ".md"
        path = discovery / filename
        path.write_text(text, encoding="utf-8")
        return f"docs/discovery/{filename}"

    def ingest_differentiator(self, artifact_text: str) -> None:
        from differentiator_stage import ingest_differentiator_writeup

        ingest_differentiator_writeup(self, artifact_text)

    def ingest_landscape(self, artifact_text: str) -> None:
        from landscape_stage import ingest_landscape_writeup

        ingest_landscape_writeup(self, artifact_text)

    def ingest_stage_pricing(
        self,
        artifact_text: str,
        *,
        event_key: str | None = None,
        gemini: Any = None,
    ) -> dict[str, int] | None:
        payload = parse_pricing_data_block(artifact_text)
        if payload is None:
            return None
        db = PricingDatabase(self.pricing_path)
        try:
            db.init()
            counts = db.ingest_pricing_data(payload, replace=False)
            from feature_trends import analyze_feature_trends

            analyze_feature_trends(db, gemini=gemini)
            analysis = db.analyze()
            db.record_analysis_run(analysis)
            report = db.render_markdown_report(analysis)
            self._last_pricing_counts = counts
        finally:
            db.close()
        report_path = self.repo / "docs" / "discovery" / "02-competitive-pricing.md"
        report_path.write_text(report, encoding="utf-8")
        pricing_key = f"pricing:{event_key}" if event_key else None
        self.append_activity(
            "pricing",
            f"ingested {counts['competitors']} competitors and {counts['scenarios']} scenarios",
            event_key=pricing_key,
        )
        return counts

    def refresh_pricing_summaries(self, state: dict[str, Any]) -> None:
        db = PricingDatabase(self.pricing_path)
        try:
            db.init()
            state["feature_summary"] = db.feature_summary()
            analysis = db.analyze()
            comparison = state.get("pricing_comparison") if isinstance(state.get("pricing_comparison"), dict) else {}
            comparison.update(
                {
                    "price_basis": analysis.primary_basis,
                    "market_median_usd": analysis.stats.median,
                    "market_low_usd": analysis.stats.low,
                    "market_high_usd": analysis.stats.high,
                    "compared_at": utc_now(),
                }
            )
            state["pricing_comparison"] = comparison
            freshness = state.get("data_freshness") if isinstance(state.get("data_freshness"), dict) else {}
            freshness["pricing_last_scraped_at"] = utc_now()
            freshness.setdefault("stale_after_days", 90)
            state["data_freshness"] = freshness
            state["value_chain"] = {
                "mapped_at": utc_now(),
                "run_number": int((state.get("value_chain") or {}).get("run_number") or 0),
                "step_count": int(db.connect().execute("SELECT COUNT(*) FROM value_chain_steps").fetchone()[0]),
                "player_count": int(db.connect().execute("SELECT COUNT(*) FROM ecosystem_players").fetchone()[0]),
                "approved_exclusion_count": len(db.approved_exclusions()),
            }
        finally:
            db.close()

    def apply_stage_outputs(self, state: dict[str, Any], stage: str, artifact_text: str) -> None:
        payload = parse_stage_outputs_block(artifact_text)
        entry = state.setdefault("stages", {}).get(stage)
        if isinstance(entry, dict) and entry.get("artifact_path"):
            history = entry.setdefault("artifact_history", [])
            if isinstance(history, list):
                history.append(
                    {
                        "run_number": int(entry.get("run_count") or 0),
                        "artifact_path": entry.get("artifact_path"),
                        "run_at": entry.get("last_run_at") or utc_now(),
                        "summary": entry.get("summary") or "",
                        "trigger": "deeper" if entry.get("deeper_focus") else "initial",
                        "status": "current",
                    }
                )
        if not payload:
            return
        metrics = payload.get("metrics")
        if isinstance(metrics, list):
            custom = state.setdefault("metrics", {}).setdefault("custom_metrics", [])
            run_number = int(entry.get("run_count") or 0) if isinstance(entry, dict) else 0
            for item in metrics:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                custom.append(
                    {
                        "name": str(item.get("name")),
                        "value": item.get("value") if item.get("value") is not None else "",
                        "unit": str(item.get("unit") or ""),
                        "stage": stage,
                        "recorded_at": utc_now(),
                        "source": str(item.get("source") or "stage_outputs"),
                        "source_url": str(item.get("source_url") or ""),
                        "confidence": str(item.get("confidence") or "unknown"),
                        "run_number": run_number,
                    }
                )
        questions = payload.get("open_questions")
        if isinstance(questions, list):
            existing = state.setdefault("open_questions", [])
            for item in questions:
                text = item if isinstance(item, str) else (item.get("question") if isinstance(item, dict) else "")
                if not text:
                    continue
                existing.append(
                    {
                        "id": f"q-{len(existing) + 1:04d}",
                        "stage": stage,
                        "question": str(text),
                        "status": "open",
                        "resolved_decision_id": None,
                        "raised_at": utc_now(),
                        "owner": "",
                    }
                )
        decisions = payload.get("decisions")
        if isinstance(decisions, list):
            rows = state.setdefault("decisions", [])
            for item in decisions:
                if not isinstance(item, dict):
                    continue
                rows.append(
                    {
                        "decision_id": next_decision_id(rows),
                        "date": utc_now(),
                        "stage": stage,
                        "is_gate": False,
                        "topic": str(item.get("topic") or "stage decision"),
                        "choice": str(item.get("choice") or ""),
                        "reason": {
                            "reason_category": None,
                            "reason_text": str(item.get("reason") or item.get("rationale") or item.get("choice") or "recorded"),
                            "evidence_refs": [],
                            "pattern_ids": [],
                        },
                        "decided_by": str(item.get("decided_by") or "factory"),
                        "authored_by": "factory_model",
                        "quantifiable_impact": str(item.get("quantifiable_impact") or ""),
                    }
                )

    def record_model_run(self, state: dict[str, Any], run: dict[str, Any]) -> None:
        runs = state.setdefault("model_runs", [])
        if isinstance(runs, list):
            runs.append(run)

    def rename_competitor_database(self) -> bool:
        """Rename data/pricing.db to data/competitor.db, keeping Git history."""
        legacy = self.repo / "data" / "pricing.db"
        current = self.repo / "data" / "competitor.db"
        if current.exists() or not legacy.exists():
            return False
        current.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_git()
        moved = self._git("mv", "data/pricing.db", "data/competitor.db")
        if moved.returncode != 0:
            legacy.rename(current)
        for suffix in ("-wal", "-shm"):
            extra = self.repo / "data" / f"pricing.db{suffix}"
            if extra.exists() and not (self.repo / "data" / f"competitor.db{suffix}").exists():
                extra.rename(self.repo / "data" / f"competitor.db{suffix}")
        return True

    def backfill_landscape(self) -> dict[str, Any]:
        """Run Stage 02 landscape for a product that already moved past it. Does not move the card."""
        from stage_executor import GeminiClient, StageJob, build_prompt

        state = self.load_state()
        stage = "02. Market Landscape & Trends"
        entry = (state.get("stages") or {}).get(stage) or empty_stage_progress()
        if entry.get("status") == "succeeded" and entry.get("artifact_path"):
            self.remove_stray_landscape_copy()
            self.post_landscape_card_summary()
            return self.load_state()
        previous_stage = str(state.get("current_stage") or "")
        gemini = GeminiClient(os.environ.get("GEMINI_API_KEY", ""), os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen"))
        job = StageJob(0, str(state.get("product_id") or ""), str(state.get("name") or ""), "", "A", stage)
        from landscape_stage import landscape_business_context

        prompt = build_prompt(job, [], web_search=True)
        context = landscape_business_context(self)
        if context:
            prompt = context + "\n\n" + prompt
        result = gemini.generate(prompt, web_search=True)
        text = result.text if result.ok else "SUMMARY: Landscape backfill did not return text.\n"
        self.record_stage(stage, "succeeded" if result.ok else "failed", summary="Landscape backfill.", artifact_text=text, track="A")
        state = self.load_state()
        if previous_stage and previous_stage != stage:
            state["current_stage"] = previous_stage
            self.append_activity("backfill", "landscape stage recorded without moving the card")
            state = self.commit_and_sync("product: landscape backfill", state)
        self.remove_stray_landscape_copy()
        self.post_landscape_card_summary()
        self._maybe_write_landscape_gate_memo(text)
        return self.load_state()

    def backfill_differentiator(self) -> dict[str, Any]:
        """Run Stage 04 without moving the card. Posts the card summary when Vikunja is configured."""
        from stage_executor import GeminiClient, StageJob, build_prompt
        from differentiator_stage import differentiator_business_context

        state = self.load_state()
        stage = "04. Key Differentiator Stress-Test"
        entry = (state.get("stages") or {}).get(stage) or empty_stage_progress()
        if entry.get("status") == "succeeded" and entry.get("artifact_path"):
            self.post_differentiator_card_summary()
            return self.load_state()
        previous_stage = str(state.get("current_stage") or "")
        gemini = GeminiClient(os.environ.get("GEMINI_API_KEY", ""), os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen"))
        job = StageJob(0, str(state.get("product_id") or ""), str(state.get("name") or ""), "", "A", stage)
        prompt = build_prompt(job, [], web_search=True)
        context = differentiator_business_context(self)
        if context:
            prompt = context + "\n\n" + prompt
        result = gemini.generate(prompt, web_search=True)
        text = result.text if result.ok else "SUMMARY: Differentiator backfill did not return text.\n"
        self.record_stage(stage, "succeeded" if result.ok else "failed", summary="Differentiator backfill.", artifact_text=text, track="A")
        state = self.load_state()
        if previous_stage and previous_stage != stage:
            state["current_stage"] = previous_stage
            self.append_activity("backfill", "differentiator stage recorded without moving the card")
            self.commit_and_sync("product: differentiator backfill", state)
        self.post_differentiator_card_summary()
        return self.load_state()

    def reparse_differentiator(self) -> dict[str, Any]:
        from differentiator_stage import find_saved_differentiator_output

        text = find_saved_differentiator_output(self)
        if not text:
            raise ProductTrackerError(
                "Saved differentiator output was not found. The raw stage write-up was not saved, so it cannot be reparsed."
            )
        previous = str(self.load_state().get("current_stage") or "")
        self.ingest_differentiator(text)
        state = self.load_state()
        if previous:
            state["current_stage"] = previous
        self.append_activity("reparse", "differentiator output reparsed without calling Gemini")
        self.commit_and_sync("product: reparse differentiator", state)
        self.post_differentiator_card_summary()
        return self.load_state()

    def post_differentiator_card_summary(self) -> bool:
        try:
            from gatekeeper import VikunjaClient
            from differentiator_stage import differentiator_card_summary

            state = self.load_state()
            task_id = state.get("vikunja_task_id")
            if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
                return False
            client = VikunjaClient(os.environ.get("VIKUNJA_API_URL", ""), os.environ.get("VIKUNJA_API_TOKEN", ""))
            if not client.enabled:
                return False
            summary = differentiator_card_summary(self)
            if not summary:
                return False
            return bool(client.add_comment(task_id, summary))
        except Exception:
            logger.exception("differentiator card summary could not be posted")
            return False

    def reparse_landscape(self) -> dict[str, Any]:
        """Rebuild the landscape DB and report from saved raw output. Does not call Gemini."""
        from landscape_stage import find_saved_landscape_output

        text = find_saved_landscape_output(self)
        if not text:
            raise ProductTrackerError(
                "Saved landscape output was not found. The raw stage write-up was not saved, so it cannot be reparsed."
            )
        previous = str(self.load_state().get("current_stage") or "")
        self.ingest_landscape(text)
        state = self.load_state()
        entry = (state.get("stages") or {}).get("02. Market Landscape & Trends")
        if isinstance(entry, dict):
            entry["artifact_path"] = "docs/discovery/02-market-landscape-trends.md"
        if previous:
            state["current_stage"] = previous
        self.append_activity("reparse", "landscape output reparsed without calling Gemini")
        state = self.commit_and_sync("product: reparse landscape", state)
        self.remove_stray_landscape_copy()
        self.post_landscape_card_summary()
        return self.load_state()

    def remove_stray_landscape_copy(self) -> bool:
        """Remove the slug-named landscape copy when the canonical report exists."""
        stray = self.repo / "docs" / "discovery" / "02.-market-landscape-trends.md"
        canonical = self.repo / "docs" / "discovery" / "02-market-landscape-trends.md"
        if not stray.is_file() or not canonical.is_file():
            return False
        if self.git_sync or (self.repo / ".git").exists():
            tracked = self._git("ls-files", "--error-unmatch", "docs/discovery/02.-market-landscape-trends.md")
            if tracked.returncode == 0:
                removed = self._git("rm", "-f", "docs/discovery/02.-market-landscape-trends.md")
                if removed.returncode != 0:
                    logger.warning("could not git rm stray landscape copy: %s", removed.stderr.strip())
                    return False
            elif stray.exists():
                stray.unlink()
        elif stray.exists():
            stray.unlink()
        state = self.load_state()
        entry = (state.get("stages") or {}).get("02. Market Landscape & Trends")
        if isinstance(entry, dict) and entry.get("artifact_path") == "docs/discovery/02.-market-landscape-trends.md":
            entry["artifact_path"] = "docs/discovery/02-market-landscape-trends.md"
            self.save_state(state)
        return True

    def post_landscape_card_summary(self) -> bool:
        """Post the landscape card summary. A Vikunja failure does not fail the stage."""
        try:
            from gatekeeper import VikunjaClient
            from landscape_stage import landscape_card_summary

            state = self.load_state()
            task_id = state.get("vikunja_task_id")
            if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
                return False
            client = VikunjaClient(
                os.environ.get("VIKUNJA_API_URL", ""),
                os.environ.get("VIKUNJA_API_TOKEN", ""),
            )
            if not client.enabled:
                return False
            summary = landscape_card_summary(self)
            if not summary:
                return False
            return bool(client.add_comment(task_id, summary))
        except Exception:
            logger.exception("landscape card summary could not be posted")
            return False

    def _maybe_write_landscape_gate_memo(self, artifact_text: str) -> None:
        flag = os.environ.get("FACTORY_DECISION_GATE", "").strip().casefold()
        if flag not in {"1", "true", "yes", "on"}:
            return
        try:
            from decision_gate import after_track_a_stage
            from gatekeeper import Settings, VikunjaClient
            from stage_executor import GeminiClient, StageJob

            state = self.load_state()
            previous_stage = str(state.get("current_stage") or "")
            previous_blocked = state.get("blocked_on")
            previous_status = state.get("status")
            task_id = state.get("vikunja_task_id")
            settings = Settings(
                product_repos_dir=str(self.repo.parent),
                factory_decision_gate=True,
                vikunja_api_url=os.environ.get("VIKUNJA_API_URL", ""),
                vikunja_api_token=os.environ.get("VIKUNJA_API_TOKEN", ""),
                gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            )
            client = VikunjaClient(settings.vikunja_api_url, settings.vikunja_api_token)
            job = StageJob(
                int(task_id) if isinstance(task_id, int) else 0,
                str(state.get("slug") or state.get("product_id") or ""),
                str(state.get("name") or ""),
                "",
                "A",
                "02. Market Landscape & Trends",
            )
            gemini = GeminiClient(settings.gemini_api_key, os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen"))
            after_track_a_stage(
                settings=settings,
                gemini=gemini,
                vikunja=client if client.enabled else None,
                job=job,
                artifact_text=artifact_text,
            )
            state = self.load_state()
            if previous_stage and previous_stage != "02. Market Landscape & Trends":
                state["current_stage"] = previous_stage
                state["blocked_on"] = previous_blocked
                if previous_status in {"in_play", "on_hold", "killed", "launched"}:
                    state["status"] = previous_status
                self.commit_and_sync("product: landscape gate memo without moving the card", state)
        except Exception:
            logger.exception("landscape gate memo could not be written")

    def migrate(self) -> dict[str, Any]:
        """Upgrade state and the competitor database in place. Safe to run twice."""
        renamed = self.rename_competitor_database()
        state = self.load_state()
        db = PricingDatabase(self.competitor_path)
        try:
            db.init()
            if db.latest_scan_id() is not None:
                db.compute_feature_prevalence()
                state["feature_summary"] = db.feature_summary()
        finally:
            db.close()
        self.remove_stray_landscape_copy()
        state = self.load_state()
        detail = f"schema {SCHEMA_VERSION}"
        if renamed:
            detail += "; renamed data/pricing.db to data/competitor.db"
        self.append_activity("migrate", detail, event_key=f"migrate:{SCHEMA_VERSION}")
        return self.commit_and_sync(f"product: migrate schema {SCHEMA_VERSION}", state)

    def sync(self) -> dict[str, Any]:
        state = self.load_state()
        self._ensure_git()
        self.append_activity("sync", "retry pending push")
        return self.commit_and_sync("product: sync", state)

    def _ensure_git(self) -> None:
        if (self.repo / ".git").exists():
            return
        self.repo.mkdir(parents=True, exist_ok=True)
        result = self._git("init", "-b", "main")
        if result.returncode != 0:
            raise ProductTrackerError(result.stderr.strip() or "git init failed")

    def _git_ok(self) -> bool:
        result = self._git("rev-parse", "HEAD")
        return result.returncode == 0

    def _has_uncommitted(self) -> bool:
        self._git("add", "-A")
        staged = self._git("diff", "--cached", "--quiet")
        return staged.returncode == 1

    def _git_commit(self, message: str) -> None:
        added = self._git("add", "-A")
        if added.returncode != 0:
            raise ProductTrackerError(added.stderr.strip() or "git add failed")
        staged = self._git("diff", "--cached", "--quiet")
        if staged.returncode == 0:
            return
        if staged.returncode != 1:
            raise ProductTrackerError(staged.stderr.strip() or "git diff failed")
        committed = self._git(
            "-c",
            "user.name=factory-product-tracker",
            "-c",
            "user.email=factory-product-tracker@localhost",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message[:120],
        )
        if committed.returncode != 0:
            detail = committed.stderr.strip() or committed.stdout.strip() or "git commit failed"
            raise ProductTrackerError(detail)

    def _git_push(self) -> bool:
        remote = self._git("remote")
        if remote.returncode != 0 or not remote.stdout.strip():
            logger.warning("product git push skipped: no remote for %s", self.repo)
            return False
        pushed = self._git("push", "-u", "origin", "HEAD")
        if pushed.returncode != 0:
            logger.warning("product git push failed for %s", self.repo)
            return False
        return True

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
        )

    def _git_stdout(self, *args: str) -> str:
        result = self._git(*args)
        if result.returncode != 0:
            raise ProductTrackerError(result.stderr.strip() or f"git {' '.join(args)} failed")
        return result.stdout.strip()


def init_product(
    *,
    slug: str,
    name: str,
    repo: str = "",
    repos_dir: str | Path | None = None,
    owner: str = DEFAULT_OWNER,
    vikunja_project_id: int | None = None,
    vikunja_task_id: int | None = None,
    vikunja_card_url: str = "",
    google_drive_folder_id: str = "",
    product_id: str = "",
    git_sync: bool | None = None,
) -> Path:
    """Create the product working copy and required files if they are missing."""
    clean_slug = slugify(slug)
    dest = Path(repo).expanduser() if repo and not _looks_like_git_url(repo) else product_repo_path(clean_slug, repos_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    github_repo = repo if _looks_like_git_url(repo) else str(dest)
    if _looks_like_git_url(repo) and not dest.exists():
        cloned = subprocess.run(
            ["git", "clone", repo, str(dest)],
            capture_output=True,
            text=True,
            check=False,
        )
        if cloned.returncode != 0:
            logger.warning("git clone failed for %s; creating a local repo instead", clean_slug)
            dest.mkdir(parents=True, exist_ok=True)
    tracker = ProductTracker(dest, git_sync=git_sync)
    if tracker.state_path.is_file():
        state = tracker.load_state()
        tracker.ensure_layout(state)
        tracker.render_status(state)
        return dest
    state = default_product_state(
        slug=clean_slug,
        name=name,
        owner=owner,
        github_repo=github_repo,
        vikunja_project_id=vikunja_project_id,
        vikunja_task_id=vikunja_task_id,
        vikunja_card_url=vikunja_card_url,
        google_drive_folder_id=google_drive_folder_id,
        product_id=product_id or clean_slug,
    )
    tracker.ensure_layout(state)
    tracker.save_state(state)
    tracker.append_activity("init", f"created product {clean_slug}")
    tracker.render_status(state)
    tracker.commit_and_sync("product: init", state)
    if github_repo and _looks_like_git_url(github_repo):
        remotes = tracker._git("remote")
        if remotes.returncode == 0 and "origin" not in remotes.stdout.split():
            tracker._git("remote", "add", "origin", github_repo)
    return dest


def maybe_track_card_move(
    *,
    task_id: int,
    identifier: str,
    title: str,
    track: str,
    stage: str,
    project_id: int | None = None,
    settings: Any = None,
) -> None:
    """Update a product repo after a Vikunja card move. Never raises to the caller."""
    try:
        if not _tracking_enabled(settings):
            return
        tracker = _tracker_for_task(
            task_id=task_id,
            identifier=identifier,
            title=title,
            project_id=project_id,
            settings=settings,
            create=True,
        )
        if tracker is None:
            return
        state = tracker.load_state()
        state["current_track"] = track
        state["current_stage"] = stage
        state["next_gate"] = _next_gate(track, stage)
        if project_id is not None:
            state["vikunja_project_id"] = project_id
        state["vikunja_task_id"] = task_id
        if stage in HUMAN_GATES:
            if state.get("status") not in {"killed", "launched"}:
                state["status"] = "in_play"
            stages = state.setdefault("stages", {})
            entry = stages.get(stage) if isinstance(stages.get(stage), dict) else empty_stage_progress()
            entry["status"] = "awaiting_review"
            stages[stage] = entry
            state["blocked_on"] = f"awaiting review at {stage}"
        tracker.append_activity("card_move", f"Track {track} {stage}")
        tracker.commit_and_sync(f"product: card moved to {stage}", state)
    except Exception:
        logger.exception("product tracker card move failed for task %s", task_id)


def maybe_track_stage_event(
    *,
    task_id: int,
    identifier: str,
    title: str,
    track: str,
    stage: str,
    status: str,
    summary: str = "",
    artifact_text: str | None = None,
    source_count: int = 0,
    settings: Any = None,
    event_key: str | None = None,
    gemini: Any = None,
) -> None:
    """Record a stage start, success, or failure. Never raises to the caller."""
    try:
        if not _tracking_enabled(settings):
            return
        tracker = _tracker_for_task(
            task_id=task_id,
            identifier=identifier,
            title=title,
            settings=settings,
            create=True,
        )
        if tracker is None:
            return
        tracker.record_stage(
            stage,
            status,
            summary=summary,
            source_count=source_count,
            artifact_text=artifact_text,
            track=track,
            event_key=event_key,
            gemini=gemini,
        )
    except Exception:
        logger.exception("product tracker stage update failed for task %s %s", task_id, stage)


def backfill_product(
    *,
    slug: str,
    artifacts_dir: str | Path,
    identifier: str = "",
    repos_dir: str | Path | None = None,
    git_sync: bool | None = None,
) -> Path:
    """Copy saved stage write-ups into an existing product repo."""
    dest = product_repo_path(slug, repos_dir)
    tracker = ProductTracker(dest, git_sync=git_sync)
    if not tracker.state_path.is_file():
        raise ProductTrackerError(f"product repo is not initialized: {dest}")
    root = Path(artifacts_dir)
    ident = identifier.strip() or slug
    copied = 0
    for path in sorted(root.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        stage = _stage_from_artifact(path, text)
        if not stage:
            continue
        if ident and ident not in str(path) and ident not in text[:200]:
            continue
        tracker.copy_discovery_writeup(stage, text)
        from gatekeeper import stage_key

        if stage_key(stage) == "competitor_scan":
            tracker.ingest_stage_pricing(text)
        if stage_key(stage) == "market_landscape":
            tracker.ingest_landscape(text)
        copied += 1
    tracker.append_activity("backfill", f"copied {copied} write-ups")
    tracker.commit_and_sync("product: backfill", tracker.load_state())
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="product_tracker")
    parser.add_argument("--repos-dir", default="", help="Override PRODUCT_REPOS_DIR")
    parser.add_argument("--git-sync", action="store_true", help="Push after local commits")
    parser.add_argument(
        "--env-file",
        default="",
        help="Factory env file. Default /srv/factory/.env. Existing environment variables win.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_parser = sub.add_parser("init", help="Create a product working copy")
    init_parser.add_argument("--slug", required=True)
    init_parser.add_argument("--name", required=True)
    init_parser.add_argument("--repo", default="")
    init_parser.add_argument("--owner", default=DEFAULT_OWNER)
    init_parser.add_argument("--vikunja-project-id", type=int, default=None)
    init_parser.add_argument("--vikunja-task-id", type=int, default=None)
    init_parser.add_argument("--vikunja-card-url", default="")
    init_parser.add_argument("--google-drive-folder-id", default="")
    init_parser.add_argument("--product-id", default="")

    action_parser = sub.add_parser("record-action", help="Append an activity log entry")
    action_parser.add_argument("--slug", required=True)
    action_parser.add_argument("--action", required=True)
    action_parser.add_argument("--detail", default="")

    stage_parser = sub.add_parser("record-stage", help="Update one stage progress record")
    stage_parser.add_argument("--slug", required=True)
    stage_parser.add_argument("--stage", required=True)
    stage_parser.add_argument("--status", required=True, choices=STAGE_STATUS_VALUES)
    stage_parser.add_argument("--summary", default="")
    stage_parser.add_argument("--artifact", default="")
    stage_parser.add_argument("--track", default="")

    decision_parser = sub.add_parser("record-decision", help="Save a decision or gate outcome")
    decision_parser.add_argument("--slug", required=True)
    decision_parser.add_argument("--topic", required=True)
    decision_parser.add_argument("--choice", required=True)
    decision_parser.add_argument("--rationale", default="")
    decision_parser.add_argument("--decided-by", default=DEFAULT_OWNER)
    decision_parser.add_argument("--stage", default="")
    decision_parser.add_argument("--gate", action="store_true")
    decision_parser.add_argument("--impact", default="")

    sync_parser = sub.add_parser("sync", help="Retry a pending GitHub push")
    sync_parser.add_argument("--slug", required=True)

    migrate_parser = sub.add_parser("migrate", help="Upgrade PROJECT_STATE.yaml and competitor.db in place")
    migrate_parser.add_argument("--slug", required=True)

    landscape_parser = sub.add_parser(
        "backfill-landscape",
        help="Run the market landscape stage for an existing product without moving its card",
    )
    landscape_parser.add_argument("--slug", required=True)

    reparse_parser = sub.add_parser(
        "reparse-landscape",
        help="Rebuild the landscape report and database from saved stage output without calling Gemini",
    )
    reparse_parser.add_argument("--slug", required=True)

    diff_parser = sub.add_parser(
        "backfill-differentiator",
        help="Run the key differentiator stage without moving the card",
    )
    diff_parser.add_argument("--slug", required=True)

    diff_reparse = sub.add_parser(
        "reparse-differentiator",
        help="Rebuild the differentiator report from saved stage output without calling Gemini",
    )
    diff_reparse.add_argument("--slug", required=True)

    backfill_parser = sub.add_parser("backfill", help="Copy saved stage write-ups into the product repo")
    backfill_parser.add_argument("--slug", required=True)
    backfill_parser.add_argument("--artifacts-dir", required=True)
    backfill_parser.add_argument("--identifier", default="")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    load_factory_env(args.env_file or None)
    repos_dir = args.repos_dir or None
    git_sync = True if args.git_sync else None
    try:
        if args.command == "init":
            path = init_product(
                slug=args.slug,
                name=args.name,
                repo=args.repo,
                repos_dir=repos_dir,
                owner=args.owner,
                vikunja_project_id=args.vikunja_project_id,
                vikunja_task_id=args.vikunja_task_id,
                vikunja_card_url=args.vikunja_card_url,
                google_drive_folder_id=args.google_drive_folder_id,
                product_id=args.product_id,
                git_sync=git_sync,
            )
            print(f"product_tracker: initialized {path}")
            return 0
        tracker = ProductTracker(product_repo_path(args.slug, repos_dir), git_sync=git_sync)
        if args.command == "record-action":
            tracker.record_action(args.action, args.detail)
        elif args.command == "record-stage":
            text = Path(args.artifact).read_text(encoding="utf-8") if args.artifact else None
            tracker.record_stage(
                args.stage,
                args.status,
                summary=args.summary,
                artifact_text=text,
                track=args.track or None,
            )
        elif args.command == "migrate":
            tracker.migrate()
        elif args.command == "backfill-landscape":
            tracker.backfill_landscape()
        elif args.command == "reparse-landscape":
            tracker.reparse_landscape()
        elif args.command == "backfill-differentiator":
            tracker.backfill_differentiator()
        elif args.command == "reparse-differentiator":
            tracker.reparse_differentiator()
        elif args.command == "record-decision":
            tracker.record_decision(
                topic=args.topic,
                choice=args.choice,
                rationale=args.rationale,
                decided_by=args.decided_by,
                stage=args.stage,
                is_gate=args.gate,
                quantifiable_impact=args.impact,
            )
        elif args.command == "sync":
            tracker.sync()
        elif args.command == "backfill":
            backfill_product(
                slug=args.slug,
                artifacts_dir=args.artifacts_dir,
                identifier=args.identifier,
                repos_dir=repos_dir,
                git_sync=git_sync,
            )
        print(f"product_tracker: {args.command} finished")
        return 0
    except (ProductTrackerError, OSError, ValueError) as exc:
        print(f"product_tracker: {exc}", file=sys.stderr)
        return 1


def _tracker_for_task(
    *,
    task_id: int,
    identifier: str,
    title: str,
    project_id: int | None = None,
    settings: Any = None,
    create: bool = False,
) -> ProductTracker | None:
    repos_dir = _setting(settings, "product_repos_dir") or os.environ.get("PRODUCT_REPOS_DIR", "")
    repo_map = parse_repo_map(_setting(settings, "product_repo_map") or None)
    slug = resolve_product_slug(task_id=task_id, identifier=identifier, title=title, repo_map=repo_map)
    dest = product_repo_path(slug, repos_dir or None)
    git_sync = None
    if settings is not None and hasattr(settings, "product_git_sync"):
        git_sync = bool(settings.product_git_sync)
    if not dest.exists() or not (dest / "PROJECT_STATE.yaml").is_file():
        if not create:
            return None
        init_product(
            slug=slug,
            name=title or identifier or slug,
            repos_dir=repos_dir or None,
            vikunja_project_id=project_id,
            vikunja_task_id=task_id,
            product_id=identifier or slug,
            git_sync=git_sync,
        )
    return ProductTracker(dest, git_sync=git_sync)


def _tracking_enabled(settings: Any) -> bool:
    if settings is not None:
        repos_dir = getattr(settings, "product_repos_dir", "")
        repo_map = getattr(settings, "product_repo_map", "")
        return tracking_configured(repos_dir=str(repos_dir or ""), repo_map=str(repo_map or ""))
    return tracking_configured()


def _setting(settings: Any, name: str) -> str:
    if settings is None:
        return ""
    value = getattr(settings, name, "")
    return str(value or "").strip()


def _next_gate(track: str | None, stage: str | None) -> str | None:
    if not track or track not in TRACKS or not stage:
        return None
    stages = TRACKS[track]
    try:
        index = stages.index(stage)
    except ValueError:
        return None
    for upcoming in stages[index:]:
        if upcoming in HUMAN_GATES:
            return upcoming
    return None


def _stage_from_artifact(path: Path, text: str) -> str:
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("# ") and " — " in line:
            return line.split(" — ", 1)[1].strip()
        if line.startswith("# ") and " - " in line:
            return line.split(" - ", 1)[1].strip()
    name = path.stem.replace("-", " ")
    for title in all_stage_titles():
        if title.casefold() in name.casefold() or slugify(title) in path.stem:
            return title
    return ""


def _looks_like_git_url(value: str) -> bool:
    text = (value or "").strip()
    return text.startswith(("https://", "http://", "git@", "ssh://"))


def _parse_env_line(line: str) -> tuple[str, str] | None:
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export "):
        text = text[7:].strip()
    if "=" not in text:
        return None
    key, value = text.split("=", 1)
    key = key.strip()
    if not key or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    return key, value


def _activity_key_logged(existing: str, event_key: str) -> bool:
    marker = f"key={event_key.strip()}"
    if marker == "key=":
        return False
    for raw in existing.splitlines():
        line = raw.strip()
        if line.startswith("- ") and line.endswith(marker):
            return True
        if f" | {marker}" in line:
            return True
    return False


def _env_flag(name: str, *, default: bool) -> bool:
    text = os.environ.get(name, "").strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _validate(value: Any, schema: dict[str, Any], root: dict[str, Any], path: str) -> list[str]:
    problems: list[str] = []
    if "$ref" in schema:
        resolved = _resolve_ref(str(schema["$ref"]), root)
        if resolved is None:
            return [f"{path}: could not resolve {schema['$ref']}"]
        return _validate(value, resolved, root, path)
    expected = schema.get("type")
    if expected is not None and not _type_ok(value, expected):
        problems.append(f"{path}: expected {expected}, got {type(value).__name__}")
        return problems
    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path}: {value!r} is not an allowed value")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            problems.append(f"{path}: shorter than {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            problems.append(f"{path}: longer than {schema['maxLength']}")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, value) is None:
            problems.append(f"{path}: does not match {pattern}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path}: below minimum {schema['minimum']}")
    if isinstance(value, dict):
        required = schema.get("required") if isinstance(schema.get("required"), list) else []
        for key in required:
            if key not in value:
                problems.append(f"{path}: missing required field {key}")
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            child = f"{path}.{key}"
            if key in properties and isinstance(properties[key], dict):
                problems.extend(_validate(item, properties[key], root, child))
            elif additional is False:
                problems.append(f"{child}: unexpected field")
            elif isinstance(additional, dict):
                problems.extend(_validate(item, additional, root, child))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            problems.append(f"{path}: needs at least {schema['minItems']} items")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                problems.extend(_validate(item, item_schema, root, f"{path}[{index}]"))
    return problems


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any] | None:
    if not ref.startswith("#/"):
        return None
    current: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current if isinstance(current, dict) else None


def _type_ok(value: Any, expected: Any) -> bool:
    names = expected if isinstance(expected, list) else [expected]
    for name in names:
        if name == "null" and value is None:
            return True
        if name == "string" and isinstance(value, str):
            return True
        if name == "boolean" and isinstance(value, bool):
            return True
        if name == "integer" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if name == "number" and isinstance(value, (int, float)) and not isinstance(value, bool):
            return True
        if name == "object" and isinstance(value, dict):
            return True
        if name == "array" and isinstance(value, list):
            return True
    return False


if __name__ == "__main__":
    raise SystemExit(main())
