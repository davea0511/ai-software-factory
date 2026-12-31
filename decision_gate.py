"""End-of-phase decision gate for Track A discovery.

After a Track A stage finishes, the factory's selected Gemini model writes a
gate memo. David then chooses one of four decisions on the Vikunja card.
Grok Bot does not run these steps.

The gate is off unless ``FACTORY_DECISION_GATE=true``. Comment commands are
the main way to decide, because the current hermes-bot token can already post
and read comments. Labels are accepted as a fallback.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gatekeeper import HUMAN_GATES, TRACKS, VikunjaClient, identify_stage
from product_tracker import (
    ProductTracker,
    maybe_track_stage_event,
    product_repo_path,
    resolve_product_slug,
    slugify,
    tracking_configured,
)
from stage_executor import GeminiClient, StageJob, is_automated_stage, next_stage

logger = logging.getLogger("decision_gate")

GATE_COMMAND = re.compile(
    r"(?im)^\s*/gate\s+(deeper|pivot|proceed|terminate|approve-pivot)\b(.*)$"
)
GATE_LABELS = {
    "gate:deeper": "deeper",
    "gate:pivot": "pivot",
    "gate:proceed": "proceed",
    "gate:terminate": "terminate",
    "gate:approve-pivot": "approve-pivot",
}
TERMINAL_STAGE = "09. Graduated to PRD / Archived"
PIVOT_DIMENSIONS = (
    "strategy",
    "product",
    "features",
    "scope",
    "customer segment",
    "competition",
    "pricing",
    "partners",
)
MOVE_PERMISSION = "views_buckets_tasks_update"
COMMENT_EVENT = "task.comment.created"


@dataclass(frozen=True)
class GateDecision:
    action: str
    notes: str
    source: str


def decision_gate_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "factory_decision_gate", False))


def parse_gate_command(text: str) -> GateDecision | None:
    if not text:
        return None
    match = GATE_COMMAND.search(text)
    if not match:
        return None
    return GateDecision(match.group(1), match.group(2).strip(), "comment")


def parse_gate_labels(task: dict[str, Any] | None) -> GateDecision | None:
    if not isinstance(task, dict):
        return None
    labels = task.get("labels")
    if not isinstance(labels, list):
        return None
    for item in labels:
        title = ""
        if isinstance(item, str):
            title = item
        elif isinstance(item, dict):
            raw = item.get("title") or item.get("name")
            title = raw if isinstance(raw, str) else ""
        action = GATE_LABELS.get(title.strip().casefold())
        if action:
            return GateDecision(action, "", "label")
    return None


def comment_text_from_payload(payload: dict[str, Any]) -> str:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    comment = data.get("comment")
    if isinstance(comment, dict):
        for key in ("comment", "text", "body"):
            value = comment.get(key)
            if isinstance(value, str) and value.strip():
                return value
    if isinstance(comment, str):
        return comment
    return ""


def gate_memo_filename(stage: str) -> str:
    prefix = stage.split(".", 1)[0].strip()
    if prefix.isdigit():
        return f"{int(prefix):02d}-gate-memo.md"
    return f"{slugify(stage)}-gate-memo.md"


def build_gate_memo_prompt(*, stage: str, title: str, writeup: str) -> str:
    dimensions = ", ".join(PIVOT_DIMENSIONS)
    return "\n".join(
        [
            "You are the Leanative factory decision-gate worker.",
            "Write a gate memo for David, the product owner. He makes the decision.",
            "Do not move cards and do not claim a decision was already made.",
            f"Product: {title or '(untitled)'}",
            f"Stage: {stage}",
            "",
            "Use these markdown headings exactly:",
            "## Patterns worth drilling into",
            "## Pivot options",
            "## Recommended decision",
            "",
            "In Patterns, list interesting or concerning findings from this stage.",
            f"In Pivot options, cover these dimensions: {dimensions}.",
            "In Recommended decision, pick one of: deeper, pivot, proceed, terminate.",
            "Give the reasoning in plain language.",
            "",
            "Stage write-up:",
            writeup[:12000],
        ]
    )


def build_deeper_prompt(*, stage: str, title: str, memo: str, notes: str, prior: str) -> str:
    focus = notes.strip() or "all patterns flagged in the gate memo"
    return "\n".join(
        [
            "You are the Leanative factory stage worker.",
            "Rerun this stage with a focused drill-down. Keep the prior write-up for comparison.",
            "Start with one line: SUMMARY: <one sentence>.",
            f"Product: {title or '(untitled)'}",
            f"Stage: {stage}",
            f"Focus: {focus}",
            "",
            "Gate memo:",
            memo[:6000],
            "",
            "Prior stage write-up:",
            prior[:8000],
        ]
    )


def build_pivot_prompt(*, stage: str, title: str, memo: str, notes: str, prd: str) -> str:
    dimensions = ", ".join(PIVOT_DIMENSIONS)
    return "\n".join(
        [
            "You are the Leanative factory pivot worker.",
            "Draft concrete proposed changes. Do not apply them.",
            f"Product: {title or '(untitled)'}",
            f"Stage: {stage}",
            f"David's notes: {notes or '(none)'}",
            f"Pivot dimensions to consider: {dimensions}.",
            "",
            "Write a proposal with:",
            "- The dimensions that should change",
            "- A full replacement draft of docs/PRD.md inside a fenced markdown block labeled prd",
            "- Any other affected markdown files, each with its path and full proposed text",
            "",
            "Gate memo:",
            memo[:6000],
            "",
            "Current PRD:",
            prd[:8000],
        ]
    )


def write_gate_memo(
    *,
    tracker: ProductTracker,
    gemini: GeminiClient,
    stage: str,
    title: str,
    writeup: str,
) -> str:
    prompt = build_gate_memo_prompt(stage=stage, title=title, writeup=writeup)
    result = gemini.generate(prompt, web_search=False)
    if result.ok and result.text.strip():
        body = result.text.strip()
    else:
        body = (
            f"# Gate memo: {stage}\n\n"
            "The model did not return a memo. David can still choose a decision.\n"
        )
    filename = gate_memo_filename(stage)
    path = tracker.repo / "docs" / "discovery" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"# Gate memo — {stage}\n\n{body.rstrip()}\n"
    path.write_text(text, encoding="utf-8")
    return text


def after_track_a_stage(
    *,
    settings: Any,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    job: StageJob,
    artifact_text: str,
    event_key: str | None = None,
) -> None:
    """Write and post a gate memo after a successful Track A stage. Never raises."""
    try:
        if not decision_gate_enabled(settings) or job.track != "A":
            return
        if not tracking_configured(
            repos_dir=str(getattr(settings, "product_repos_dir", "") or ""),
            repo_map=str(getattr(settings, "product_repo_map", "") or ""),
        ):
            logger.info("decision gate skipped: product tracking is not configured")
            return
        tracker = _tracker_for_job(settings, job)
        if tracker is None:
            return
        state = tracker.load_state()
        if state.get("status") == "terminated":
            return
        memo = write_gate_memo(
            tracker=tracker,
            gemini=gemini,
            stage=job.stage,
            title=job.title,
            writeup=artifact_text,
        )
        state = tracker.load_state()
        state["status"] = "pending"
        state["blocked_on"] = f"decision gate after {job.stage}"
        tracker.append_activity(
            "gate_memo",
            f"{job.stage} memo saved",
            event_key=f"{event_key}:memo" if event_key else None,
        )
        tracker.commit_and_sync(f"product: gate memo {job.stage}", state)
        if vikunja is not None and vikunja.enabled:
            comment = (
                f"<h3>Decision gate: {job.stage}</h3>"
                "<p>Read the gate memo, then comment one of:</p>"
                "<ul>"
                "<li><code>/gate deeper</code> optional notes</li>"
                "<li><code>/gate pivot</code> optional notes</li>"
                "<li><code>/gate proceed</code> optional notes</li>"
                "<li><code>/gate terminate</code> optional notes</li>"
                "</ul>"
                "<p>A pivot stays a proposal until you comment <code>/gate approve-pivot</code>.</p>"
            )
            if not vikunja.add_comment(job.task_id, comment):
                logger.warning("decision gate memo comment failed for task %s", job.task_id)
            vikunja.add_comment(job.task_id, f"<pre>{_escape(memo[:3500])}</pre>")
    except Exception:
        logger.exception("decision gate memo failed for task %s", job.task_id)


def handle_gate_decision(
    *,
    settings: Any,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    stage_worker: Any,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
) -> StageJob | None:
    """Apply one human gate decision. Returns a stage job to run, if any."""
    if not decision_gate_enabled(settings):
        return None
    task_id = task.get("id")
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        return None
    identifier = task.get("identifier") if isinstance(task.get("identifier"), str) else f"task-{task_id}"
    title = task.get("title") if isinstance(task.get("title"), str) else identifier
    tracker = _tracker_for_task(settings, task_id, identifier, title)
    if tracker is None:
        logger.warning("decision gate could not find a product repo for task %s", task_id)
        return None
    state = tracker.load_state()
    if state.get("status") == "terminated" and decision.action != "terminate":
        logger.info("decision gate ignored: product already terminated")
        return None
    stage = str(state.get("current_stage") or "")
    if decision.action == "deeper":
        return _do_deeper(tracker, gemini, vikunja, task, decision, decided_by, stage, title)
    if decision.action == "pivot":
        _do_pivot(tracker, gemini, vikunja, task, decision, decided_by, stage, title)
        return None
    if decision.action == "approve-pivot":
        _do_approve_pivot(tracker, vikunja, task, decision, decided_by, stage)
        return None
    if decision.action == "proceed":
        return _do_proceed(tracker, vikunja, stage_worker, task, decision, decided_by, stage, title)
    if decision.action == "terminate":
        _do_terminate(tracker, vikunja, task, decision, decided_by, stage)
        return None
    return None


def product_is_terminated(settings: Any, task_id: int, identifier: str, title: str) -> bool:
    if not decision_gate_enabled(settings):
        return False
    tracker = _tracker_for_task(settings, task_id, identifier, title)
    if tracker is None:
        return False
    try:
        return tracker.load_state().get("status") == "terminated"
    except Exception:
        return False


def _do_deeper(
    tracker: ProductTracker,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
    title: str,
) -> StageJob | None:
    memo = _read_memo(tracker, stage)
    prior_path = _stage_writeup_path(tracker, stage)
    prior = prior_path.read_text(encoding="utf-8") if prior_path.is_file() else ""
    if prior_path.is_file():
        backup = prior_path.with_name(prior_path.stem + "-prior.md")
        backup.write_text(prior, encoding="utf-8")
    prompt = build_deeper_prompt(
        stage=stage,
        title=title,
        memo=memo,
        notes=decision.notes,
        prior=prior,
    )
    result = gemini.generate(prompt, web_search=False)
    text = result.text if result.ok else "SUMMARY: Deeper run did not return text.\n"
    if prior:
        text = text.rstrip() + "\n\n## Prior write-up kept for comparison\n\n" + prior
    tracker.copy_discovery_writeup(stage, text)
    _record_gate(
        tracker,
        stage=stage,
        action="deeper",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Dig deeper recorded. The focused rerun is saved in the product repo. "
            "The prior write-up was kept for comparison.</p>",
        )
    return None


def _do_pivot(
    tracker: ProductTracker,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
    title: str,
) -> None:
    memo = _read_memo(tracker, stage)
    prd_path = tracker.repo / "docs" / "PRD.md"
    prd = prd_path.read_text(encoding="utf-8") if prd_path.is_file() else ""
    prompt = build_pivot_prompt(stage=stage, title=title, memo=memo, notes=decision.notes, prd=prd)
    result = gemini.generate(prompt, web_search=False)
    proposal = result.text if result.ok else "The model did not return a pivot proposal.\n"
    path = tracker.repo / "docs" / "discovery" / f"{gate_memo_filename(stage).replace('-gate-memo.md', '')}-pivot-proposal.md"
    path.write_text(proposal, encoding="utf-8")
    _record_gate(
        tracker,
        stage=stage,
        action="pivot",
        decision=decision,
        decided_by=decided_by,
        status="pending",
        blocked_on="pivot proposal waiting for /gate approve-pivot",
        pivot_dimensions=_guess_dimensions(decision.notes + "\n" + proposal),
        approved_changes="",
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Pivot proposal saved. Nothing was applied. "
            "Comment <code>/gate approve-pivot</code> to apply it.</p>"
            f"<pre>{_escape(proposal[:3500])}</pre>",
        )


def _do_approve_pivot(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    proposal_path = tracker.repo / "docs" / "discovery" / (
        gate_memo_filename(stage).replace("-gate-memo.md", "") + "-pivot-proposal.md"
    )
    if not proposal_path.is_file():
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(int(task["id"]), "<p>No pivot proposal is waiting for approval.</p>")
        return
    proposal = proposal_path.read_text(encoding="utf-8")
    applied = _apply_pivot_proposal(tracker, proposal)
    _record_gate(
        tracker,
        stage=stage,
        action="approve-pivot",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        pivot_dimensions=_guess_dimensions(proposal),
        approved_changes=", ".join(applied) if applied else "proposal recorded",
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Pivot approved and applied: " + _escape(", ".join(applied) or "proposal recorded") + ".</p>",
        )


def _do_proceed(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    stage_worker: Any,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
    title: str,
) -> StageJob | None:
    upcoming = next_stage("A", stage)
    _record_gate(
        tracker,
        stage=stage,
        action="proceed",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        next_stage_title=upcoming,
    )
    moved, error = _move_card(vikunja, task, upcoming)
    if not moved and vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Proceed was recorded, but the factory could not move the card. "
            f"{_escape(error)} Grant <code>{MOVE_PERMISSION}</code> to the hermes-bot token, "
            "or move the card yourself.</p>",
        )
    if upcoming and is_automated_stage(upcoming):
        return StageJob(
            task_id=int(task["id"]),
            identifier=str(task.get("identifier") or f"task-{task['id']}"),
            title=title,
            description=str(task.get("description") or ""),
            track="A",
            stage=upcoming,
        )
    return None


def _do_terminate(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    _record_gate(
        tracker,
        stage=stage,
        action="terminate",
        decision=decision,
        decided_by=decided_by,
        status="terminated",
        blocked_on="terminated",
        next_stage_title=TERMINAL_STAGE,
    )
    moved, error = _move_card(vikunja, task, TERMINAL_STAGE)
    if vikunja is not None and vikunja.enabled:
        if moved:
            vikunja.add_comment(int(task["id"]), "<p>Product terminated. No further stages will run.</p>")
        else:
            vikunja.add_comment(
                int(task["id"]),
                "<p>Product terminated. No further stages will run. "
                f"The card was not moved: {_escape(error)} Grant <code>{MOVE_PERMISSION}</code> "
                "or move the card to the archived column yourself.</p>",
            )


def _record_gate(
    tracker: ProductTracker,
    *,
    stage: str,
    action: str,
    decision: GateDecision,
    decided_by: str,
    status: str,
    blocked_on: str | None,
    pivot_dimensions: list[str] | None = None,
    approved_changes: str = "",
    next_stage_title: str | None = None,
) -> None:
    state = tracker.load_state()
    decisions = state.setdefault("decisions", [])
    gate_id = f"gate-{len(decisions) + 1:04d}"
    decisions.append(
        {
            "decision_id": gate_id,
            "date": tracker_now(),
            "stage": stage,
            "is_gate": True,
            "topic": f"Decision gate: {action}",
            "choice": action,
            "rationale": decision.notes or f"David chose {action}.",
            "decided_by": decided_by or "David Austin",
            "quantifiable_impact": "",
            "gate_id": gate_id,
            "decision": action,
            "pivot_dimensions": pivot_dimensions or [],
            "approved_changes": approved_changes,
            "decided_at": tracker_now(),
        }
    )
    state["status"] = status
    state["blocked_on"] = blocked_on
    if next_stage_title:
        state["current_stage"] = next_stage_title
        state["next_gate"] = next_stage_title if next_stage_title in HUMAN_GATES else state.get("next_gate")
    tracker.append_activity("gate", f"{gate_id} {action}", event_key=gate_id)
    tracker.commit_and_sync(f"product: gate {action}", state)


def tracker_now() -> str:
    from product_tracker import utc_now

    return utc_now()


def _apply_pivot_proposal(tracker: ProductTracker, proposal: str) -> list[str]:
    applied: list[str] = []
    prd = _fenced_block(proposal, "prd")
    if prd:
        path = tracker.repo / "docs" / "PRD.md"
        path.write_text(prd, encoding="utf-8")
        applied.append("docs/PRD.md")
    for match in re.finditer(r"(?im)^###\s+(docs/[^\n]+)\n+```(?:markdown|md)?\n(.*?)```", proposal, re.S):
        relative = match.group(1).strip()
        if ".." in Path(relative).parts:
            continue
        target = tracker.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(match.group(2).strip() + "\n", encoding="utf-8")
        applied.append(relative)
    return applied


def _fenced_block(text: str, label: str) -> str:
    pattern = re.compile(rf"```(?:{label}|markdown|md)\n(.*?)```", re.S | re.I)
    match = pattern.search(text)
    return match.group(1).strip() + "\n" if match else ""


def _guess_dimensions(text: str) -> list[str]:
    found = []
    lowered = text.casefold()
    for item in PIVOT_DIMENSIONS:
        if item in lowered:
            found.append(item)
    return found


def _read_memo(tracker: ProductTracker, stage: str) -> str:
    path = tracker.repo / "docs" / "discovery" / gate_memo_filename(stage)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return ""


def _stage_writeup_path(tracker: ProductTracker, stage: str) -> Path:
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", stage).strip("-").lower() + ".md"
    return tracker.repo / "docs" / "discovery" / filename


def _move_card(vikunja: VikunjaClient | None, task: dict[str, Any], stage: str | None) -> tuple[bool, str]:
    if not stage:
        return False, "There is no next column."
    if vikunja is None or not vikunja.enabled:
        return False, "Vikunja API is not configured."
    project_id = task.get("project_id")
    view_id, _bucket_id = _view_and_bucket(task)
    if not isinstance(project_id, int) or view_id is None:
        remote = vikunja.get_task(int(task["id"]))
        if isinstance(remote, dict):
            task = remote
            project_id = remote.get("project_id")
            view_id, _bucket_id = _view_and_bucket(remote)
    if not isinstance(project_id, int) or view_id is None:
        return False, "The card's project view could not be read."
    bucket_id = vikunja.find_bucket_id(project_id, view_id, stage)
    if bucket_id is None:
        return False, f"Could not find the Vikunja column {stage}."
    return vikunja.move_task_to_bucket(project_id, view_id, bucket_id, int(task["id"]))


def _view_and_bucket(task: dict[str, Any]) -> tuple[int | None, int | None]:
    buckets = task.get("buckets") or []
    if isinstance(buckets, dict):
        buckets = [buckets]
    if not isinstance(buckets, list):
        return None, None
    for item in buckets:
        if not isinstance(item, dict):
            continue
        view_id = item.get("project_view_id")
        bucket_id = item.get("id") or item.get("bucket_id")
        if isinstance(view_id, int) and view_id > 0:
            return view_id, bucket_id if isinstance(bucket_id, int) else None
    return None, None


def _tracker_for_job(settings: Any, job: StageJob) -> ProductTracker | None:
    return _tracker_for_task(settings, job.task_id, job.identifier, job.title)


def _tracker_for_task(settings: Any, task_id: int, identifier: str, title: str) -> ProductTracker | None:
    repos_dir = str(getattr(settings, "product_repos_dir", "") or "")
    repo_map_raw = str(getattr(settings, "product_repo_map", "") or "")
    from product_tracker import parse_repo_map

    slug = resolve_product_slug(
        task_id=task_id,
        identifier=identifier,
        title=title,
        repo_map=parse_repo_map(repo_map_raw or None),
    )
    dest = product_repo_path(slug, repos_dir or None)
    if not (dest / "PROJECT_STATE.yaml").is_file():
        return None
    git_sync = bool(getattr(settings, "product_git_sync", False))
    return ProductTracker(dest, git_sync=git_sync)


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# Imported by stage_executor after a successful stage. Kept here so the
# tracker helper stays available if a later caller wants it.
_ = (identify_stage, maybe_track_stage_event, TRACKS)
