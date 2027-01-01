"""End-of-phase decision gate for Track A discovery.

After a Track A stage finishes, the factory's selected Gemini model writes a
gate memo. David then chooses a decision on the Vikunja card.
Grok Bot does not run these steps.

The gate is off unless ``FACTORY_DECISION_GATE=true``. Comment commands are
the main way to decide. Labels that need a reason are rejected.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gatekeeper import HUMAN_GATES, TRACKS, VikunjaClient, identify_stage
from product_tracker import (
    ProductTracker,
    maybe_track_stage_event,
    next_decision_id,
    next_gate_id,
    product_repo_path,
    resolve_product_slug,
    slugify,
    tracking_configured,
    utc_now,
)
from stage_executor import GeminiClient, StageJob, is_automated_stage, next_stage

logger = logging.getLogger("decision_gate")

GATE_ACTIONS = (
    "deeper",
    "pivot",
    "approve-pivot",
    "reject-pivot",
    "proceed",
    "hold",
    "resume",
    "kill",
    "adopt",
    "spawn-mvp",
)
REASON_REQUIRED = {"deeper", "pivot", "hold", "kill", "adopt", "spawn-mvp"}
ACTION_ALIASES = {
    "terminate": "kill",
    "repeat": "deeper",
    "drill": "deeper",
    "stop": "hold",
    "pause": "hold",
}
GATE_COMMAND = re.compile(
    r"(?im)^\s*/gate\s+(deeper|pivot|approve-pivot|reject-pivot|proceed|hold|resume|kill|terminate|adopt|spawn-mvp)\b(.*)$"
)
GATE_LABELS = {
    "gate:deeper": "deeper",
    "gate:pivot": "pivot",
    "gate:proceed": "proceed",
    "gate:kill": "kill",
    "gate:terminate": "kill",
    "gate:approve-pivot": "approve-pivot",
    "gate:reject-pivot": "reject-pivot",
    "gate:hold": "hold",
    "gate:resume": "resume",
}
KILLED_COLUMN = "Killed"
PIVOT_DIMENSIONS = (
    "strategy",
    "product",
    "features",
    "scope",
    "customer_segment",
    "competition",
    "pricing",
    "partners",
    "business_model",
    "go_to_market",
    "technology",
)
REASON_CATEGORIES = {
    "kill": (
        "no_market_demand",
        "weak_unit_economics",
        "too_competitive",
        "partner_or_channel_conflict",
        "technical_infeasible",
        "legal_or_compliance",
        "strategic_misfit",
        "resource_priority",
        "superseded_by_other_product",
        "other",
    ),
    "deeper": (
        "interesting_pattern",
        "concerning_pattern",
        "insufficient_evidence",
        "conflicting_findings",
        "missing_competitors_or_data",
        "validate_assumption",
        "other",
    ),
    "pivot": (
        "strategy",
        "product",
        "features",
        "scope",
        "customer_segment",
        "competition",
        "pricing",
        "partners",
        "other",
    ),
    "hold": (
        "waiting_on_external_input",
        "waiting_on_david",
        "resource_priority",
        "timing_or_market",
        "dependency_on_other_product",
        "cost_or_budget",
        "other",
    ),
}
MOVE_PERMISSION = "views_buckets_tasks_update"
CREATE_BUCKET_PERMISSION = "views_buckets_create"
COMMENT_EVENT = "task.comment.created"


@dataclass(frozen=True)
class GateDecision:
    action: str
    notes: str
    source: str


def decision_gate_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "factory_decision_gate", False))


def canonical_action(action: str) -> str:
    text = (action or "").strip().casefold()
    return ACTION_ALIASES.get(text, text)


def parse_gate_command(text: str) -> GateDecision | None:
    if not text:
        return None
    match = GATE_COMMAND.search(text)
    if not match:
        return None
    return GateDecision(canonical_action(match.group(1)), match.group(2).strip(), "comment")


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


def reason_missing(decision: GateDecision) -> bool:
    return decision.action in REASON_REQUIRED and not decision.notes.strip()


def reason_prompt_text(action: str) -> str:
    return f"Please add a reason. Comment `/gate {action} <your reason>`."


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
            "Give each pattern an id such as pat-0001.",
            f"In Pivot options, cover these dimensions: {dimensions}.",
            "In Recommended decision, pick one of: deeper, pivot, proceed, hold, kill.",
            "If this stage tested key differentiators, include the differentiator results and any MVP proposals.",
            "An MVP proposal is only a recommendation. Do not say an MVP was started.",
            "David can later comment `/gate adopt <differentiator ids> <reason>` or `/gate spawn-mvp <mvp id> <reason>`.",
            "Give the reasoning in plain language.",
            "",
            "After the memo, add a fenced JSON block named gate_memo with keys",
            "recommended_decision, recommendation_rationale, patterns, and pivot_options.",
            "patterns items use pattern_id, description, kind (interesting, concerning, opportunity), evidence_refs.",
            "pivot_options items use option_id, dimension, proposal, expected_impact, risks.",
            "",
            "Stage write-up:",
            writeup[:12000],
        ]
    )


def build_reason_category_prompt(*, action: str, reason_text: str) -> str:
    categories = ", ".join(REASON_CATEGORIES.get(action, ("other",)))
    return "\n".join(
        [
            "You classify a product owner's gate reason.",
            "Return only one category token from the list. If none fit, return other.",
            f"Decision: {action}",
            f"Allowed categories: {categories}",
            "Reason:",
            reason_text[:2000],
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
            "- The dimensions that should change, using the snake_case names above",
            "- A fenced JSON block named pivot_proposal with key dimensions as a list of those names",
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


def classify_reason(gemini: GeminiClient | None, action: str, reason_text: str) -> str:
    allowed = REASON_CATEGORIES.get(action, ("other",))
    if gemini is None:
        return "other"
    result = gemini.generate(build_reason_category_prompt(action=action, reason_text=reason_text), web_search=False)
    token = ""
    if result.ok:
        for line in result.text.splitlines():
            candidate = line.strip().strip("`").casefold().replace(" ", "_")
            if candidate in allowed:
                token = candidate
                break
        if not token:
            blob = result.text.casefold()
            for item in allowed:
                if item in blob:
                    token = item
                    break
    return token or "other"


def parse_gate_memo_json(text: str) -> dict[str, Any]:
    return _fenced_json(text, "gate_memo") or {}


def write_gate_memo(
    *,
    tracker: ProductTracker,
    gemini: GeminiClient,
    stage: str,
    title: str,
    writeup: str,
) -> tuple[str, dict[str, Any], str]:
    prompt = build_gate_memo_prompt(stage=stage, title=title, writeup=writeup)
    started = utc_now()
    result = gemini.generate(prompt, web_search=False)
    model_run_id = _next_model_run_id(tracker)
    if result.ok and result.text.strip():
        body = result.text.strip()
        run_result = "ok"
    else:
        body = (
            f"# Gate memo: {stage}\n\n"
            "The model did not return a memo. David can still choose a decision.\n"
        )
        run_result = "failed"
    filename = gate_memo_filename(stage)
    path = tracker.repo / "docs" / "discovery" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"# Gate memo — {stage}\n\n{body.rstrip()}\n"
    path.write_text(text, encoding="utf-8")
    parsed = parse_gate_memo_json(body)
    state = tracker.load_state()
    tracker.record_model_run(
        state,
        {
            "model_run_id": model_run_id,
            "stage": stage,
            "gate_id": None,
            "purpose": "gate_memo",
            "provider": "gemini",
            "model": getattr(result, "model", "") or "",
            "model_version": "",
            "prompt_id": "gate_memo",
            "prompt_version": "1.2.0",
            "web_search": False,
            "started_at": started,
            "finished_at": utc_now(),
            "input_tokens": getattr(result, "input_tokens", None),
            "output_thinking_tokens": getattr(result, "output_tokens", None),
            "estimated_cost_usd": None,
            "attempts": 1,
            "result": run_result,
            "artifact_path": f"docs/discovery/{filename}",
        },
    )
    tracker.save_state(state)
    return text, parsed, model_run_id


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
        if state.get("status") in {"killed", "on_hold"}:
            return
        memo, parsed, model_run_id = write_gate_memo(
            tracker=tracker,
            gemini=gemini,
            stage=job.stage,
            title=job.title,
            writeup=artifact_text,
        )
        state = tracker.load_state()
        reviews = state.setdefault("gate_reviews", [])
        for item in reviews:
            if isinstance(item, dict) and item.get("status") == "awaiting_decision":
                item["status"] = "superseded"
        gate_id = next_gate_id(reviews if isinstance(reviews, list) else [])
        stage_entry = (state.get("stages") or {}).get(job.stage) or {}
        reviews.append(
            {
                "gate_id": gate_id,
                "stage": job.stage,
                "stage_run_number": int(stage_entry.get("run_count") or 0),
                "memo_path": f"docs/discovery/{gate_memo_filename(job.stage)}",
                "memo_written_at": utc_now(),
                "model_run_id": model_run_id,
                "recommended_decision": _recommended(parsed.get("recommended_decision")),
                "recommendation_rationale": str(parsed.get("recommendation_rationale") or ""),
                "status": "awaiting_decision",
                "patterns": _patterns(parsed.get("patterns")),
                "pivot_options": _pivot_options(parsed.get("pivot_options")),
            }
        )
        if state.get("status") not in {"killed", "launched"}:
            state["status"] = "in_play"
        state["blocked_on"] = f"decision gate after {job.stage}"
        stages = state.setdefault("stages", {})
        entry = stages.get(job.stage)
        if isinstance(entry, dict):
            entry["status"] = "awaiting_review"
            entry["model_run_id"] = model_run_id
            stages[job.stage] = entry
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
                "<li><code>/gate deeper &lt;your reason&gt;</code></li>"
                "<li><code>/gate pivot &lt;your reason&gt;</code></li>"
                "<li><code>/gate proceed</code></li>"
                "<li><code>/gate hold &lt;your reason&gt;</code></li>"
                "<li><code>/gate kill &lt;your reason&gt;</code></li>"
                "</ul>"
                "<p>A pivot stays a proposal until you comment <code>/gate approve-pivot</code> "
                "or <code>/gate reject-pivot</code>. Use <code>/gate resume</code> to take a held product back.</p>"
            )
            if not vikunja.add_comment(job.task_id, comment):
                logger.warning("decision gate memo comment failed for task %s", job.task_id)
            vikunja.add_comment(job.task_id, f"<pre>{_escape(memo[:3500])}</pre>")
            summary = _pricing_card_summary(tracker, job.stage)
            if summary:
                vikunja.add_comment(job.task_id, summary)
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
    decision = GateDecision(canonical_action(decision.action), decision.notes, decision.source)
    task_id = task.get("id")
    if not isinstance(task_id, int) or isinstance(task_id, bool) or task_id <= 0:
        return None
    identifier = task.get("identifier") if isinstance(task.get("identifier"), str) else f"task-{task_id}"
    title = task.get("title") if isinstance(task.get("title"), str) else identifier
    tracker = _tracker_for_task(settings, task_id, identifier, title)
    if tracker is None:
        logger.warning("decision gate could not find a product repo for task %s", task_id)
        return None
    if reason_missing(decision):
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(task_id, f"<p>{_escape(reason_prompt_text(decision.action))}</p>")
        return None
    state = tracker.load_state()
    if state.get("status") == "killed" and decision.action != "kill":
        logger.info("decision gate ignored: product already killed")
        return None
    if state.get("status") == "on_hold" and decision.action not in {"resume", "kill"}:
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(
                task_id,
                "<p>This product is on hold. Comment <code>/gate resume</code> or <code>/gate kill &lt;your reason&gt;</code>.</p>",
            )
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
    if decision.action == "reject-pivot":
        _do_reject_pivot(tracker, vikunja, task, decision, decided_by, stage)
        return None
    if decision.action == "proceed":
        return _do_proceed(tracker, vikunja, stage_worker, task, decision, decided_by, stage, title)
    if decision.action == "hold":
        _do_hold(tracker, vikunja, task, decision, decided_by, stage, gemini)
        return None
    if decision.action == "resume":
        _do_resume(tracker, vikunja, task, decision, decided_by, stage)
        return None
    if decision.action == "kill":
        _do_kill(tracker, gemini, vikunja, task, decision, decided_by, stage)
        return None
    if decision.action == "adopt":
        _do_adopt(tracker, vikunja, task, decision, decided_by, stage)
        return None
    if decision.action == "spawn-mvp":
        _do_spawn_mvp(tracker, settings, vikunja, task, decision, decided_by, stage)
        return None
    return None


def product_is_terminated(settings: Any, task_id: int, identifier: str, title: str) -> bool:
    """True when the product is killed or on hold, so later stages must not start."""
    if not decision_gate_enabled(settings):
        return False
    tracker = _tracker_for_task(settings, task_id, identifier, title)
    if tracker is None:
        return False
    try:
        return tracker.load_state().get("status") in {"killed", "on_hold"}
    except Exception:
        return False


def _reason_object(
    gemini: GeminiClient | None,
    decision: GateDecision,
) -> dict[str, Any]:
    text = decision.notes.strip()
    category = None
    if decision.action in REASON_REQUIRED and text:
        category = classify_reason(gemini, decision.action, text)
    pattern_ids = re.findall(r"\bpat-\d+\b", text)
    return {
        "reason_category": category,
        "reason_text": text or f"David chose {decision.action}.",
        "evidence_refs": [],
        "pattern_ids": pattern_ids,
    }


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
    reason = _reason_object(gemini, decision)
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
        reason=reason,
        deeper_focus=reason.get("pattern_ids") or [decision.notes],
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
    reason = _reason_object(gemini, decision)
    prompt = build_pivot_prompt(stage=stage, title=title, memo=memo, notes=decision.notes, prd=prd)
    result = gemini.generate(prompt, web_search=False)
    proposal = result.text if result.ok else "The model did not return a pivot proposal.\n"
    path = tracker.repo / "docs" / "discovery" / f"{gate_memo_filename(stage).replace('-gate-memo.md', '')}-pivot-proposal.md"
    path.write_text(proposal, encoding="utf-8")
    dimensions = _dimensions_from_proposal(proposal, reason.get("reason_category"))
    state = tracker.load_state()
    pivots = state.setdefault("pivots", [])
    pivot_id = f"piv-{len(pivots) + 1:04d}"
    pivots.append(
        {
            "pivot_id": pivot_id,
            "gate_id": _open_gate_id(state),
            "proposal_path": f"docs/discovery/{path.name}",
            "dimensions": dimensions,
            "proposed_files": ["docs/PRD.md"],
            "applied_files": [],
            "status": "proposed",
            "approved_by": None,
            "approved_at": None,
            "applied_commit_sha": None,
            "prd_version_before": state.get("prd_version"),
            "prd_version_after": None,
            "authored_by": "factory_model",
        }
    )
    tracker.save_state(state)
    _record_gate(
        tracker,
        stage=stage,
        action="pivot",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on="pivot proposal waiting for /gate approve-pivot",
        pivot_dimensions=dimensions,
        pivot_id=pivot_id,
        reason=reason,
        stage_status="awaiting_review",
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Pivot proposal saved. Nothing was applied. "
            "Comment <code>/gate approve-pivot</code> to apply it, or <code>/gate reject-pivot</code> to decline it.</p>"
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
    state = tracker.load_state()
    pivot_id = None
    for item in state.get("pivots") or []:
        if isinstance(item, dict) and item.get("status") == "proposed":
            item["status"] = "applied"
            item["applied_files"] = applied
            item["approved_by"] = decided_by
            item["approved_at"] = utc_now()
            item["prd_version_after"] = state.get("prd_version")
            pivot_id = item.get("pivot_id")
    if "docs/PRD.md" in applied:
        state["prd_updated_at"] = utc_now()
    tracker.save_state(state)
    _record_gate(
        tracker,
        stage=stage,
        action="approve-pivot",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        pivot_dimensions=_dimensions_from_proposal(proposal, None),
        pivot_id=pivot_id,
        reason=_reason_object(None, decision),
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            "<p>Pivot approved and applied: " + _escape(", ".join(applied) or "proposal recorded") + ".</p>",
        )


def _do_reject_pivot(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    state = tracker.load_state()
    found = False
    for item in state.get("pivots") or []:
        if isinstance(item, dict) and item.get("status") == "proposed":
            item["status"] = "rejected"
            found = True
    if not found:
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(int(task["id"]), "<p>No pivot proposal is waiting.</p>")
        return
    tracker.save_state(state)
    _record_gate(
        tracker,
        stage=stage,
        action="reject-pivot",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        reason=_reason_object(None, decision),
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(int(task["id"]), "<p>Pivot proposal declined. The product stays as it was.</p>")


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
    moved, error = _move_card(vikunja, task, upcoming)
    _record_gate(
        tracker,
        stage=stage,
        action="proceed",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        next_stage_title=upcoming,
        reason=_reason_object(None, decision),
        vikunja_card_moved=moved,
        vikunja_target_column=upcoming,
        vikunja_comment_posted=vikunja is not None and vikunja.enabled,
    )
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


def _do_hold(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
    gemini: GeminiClient,
) -> None:
    _record_gate(
        tracker,
        stage=stage,
        action="hold",
        decision=decision,
        decided_by=decided_by,
        status="on_hold",
        blocked_on="on hold",
        reason=_reason_object(gemini, decision),
        gate_status="on_hold",
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(int(task["id"]), "<p>Product is on hold. Comment <code>/gate resume</code> to continue.</p>")


def _do_resume(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    state = tracker.load_state()
    if state.get("status") != "on_hold":
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(int(task["id"]), "<p>This product is not on hold.</p>")
        return
    _record_gate(
        tracker,
        stage=stage,
        action="resume",
        decision=decision,
        decided_by=decided_by,
        status="in_play",
        blocked_on=None,
        reason=_reason_object(None, decision),
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(int(task["id"]), "<p>Product is back in play.</p>")


def _do_kill(
    tracker: ProductTracker,
    gemini: GeminiClient,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    moved, error = _move_to_killed(vikunja, task)
    _record_gate(
        tracker,
        stage=stage,
        action="kill",
        decision=decision,
        decided_by=decided_by,
        status="killed",
        blocked_on=None,
        reason=_reason_object(gemini, decision),
        vikunja_card_moved=moved,
        vikunja_target_column=KILLED_COLUMN,
        vikunja_comment_posted=vikunja is not None and vikunja.enabled,
    )
    if vikunja is not None and vikunja.enabled:
        if moved:
            vikunja.add_comment(int(task["id"]), "<p>Product killed. No further stages will run.</p>")
        else:
            vikunja.add_comment(
                int(task["id"]),
                "<p>Product killed. No further stages will run. "
                f"The card was not moved to Killed: {_escape(error)} "
                f"Grant <code>{MOVE_PERMISSION}</code> and <code>{CREATE_BUCKET_PERMISSION}</code>, "
                "or move the card to the Killed column yourself.</p>",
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
    reason: dict[str, Any],
    pivot_dimensions: list[str] | None = None,
    pivot_id: str | None = None,
    next_stage_title: str | None = None,
    deeper_focus: list[str] | None = None,
    stage_status: str | None = None,
    gate_status: str = "decided",
    vikunja_comment_posted: bool | None = None,
    vikunja_card_moved: bool | None = None,
    vikunja_target_column: str | None = None,
) -> None:
    state = tracker.load_state()
    decisions = state.setdefault("decisions", [])
    decision_id = next_decision_id(decisions)
    gate_id = _open_gate_id(state)
    recommended = None
    for item in state.get("gate_reviews") or []:
        if isinstance(item, dict) and item.get("gate_id") == gate_id:
            recommended = item.get("recommended_decision")
            item["status"] = gate_status
    agreed = None
    if recommended:
        agreed = canonical_action(str(recommended)) == action
    previous = state.get("status")
    decisions.append(
        {
            "decision_id": decision_id,
            "date": utc_now(),
            "stage": stage,
            "is_gate": True,
            "topic": f"Decision gate: {action}",
            "choice": action,
            "reason": reason,
            "decided_by": decided_by or "David Austin",
            "authored_by": "owner",
            "quantifiable_impact": "",
            "gate_id": gate_id,
            "pivot_id": pivot_id,
            "pivot_dimensions": pivot_dimensions or [],
            "decision_source": decision.source if decision.source in {"comment", "label", "manual"} else "comment",
            "agreed_with_recommendation": agreed,
            "vikunja_comment_posted": vikunja_comment_posted,
            "vikunja_card_moved": vikunja_card_moved,
            "vikunja_target_column": vikunja_target_column,
        }
    )
    if previous != status:
        history = state.setdefault("status_history", [])
        history.append(
            {
                "from": previous,
                "to": status,
                "changed_at": utc_now(),
                "decision_id": decision_id,
            }
        )
    state["status"] = status
    state["blocked_on"] = blocked_on
    if next_stage_title:
        state["current_stage"] = next_stage_title
        state["next_gate"] = next_stage_title if next_stage_title in HUMAN_GATES else state.get("next_gate")
    if deeper_focus:
        entry = (state.get("stages") or {}).get(stage)
        if isinstance(entry, dict):
            entry["deeper_focus"] = list(deeper_focus)
    if stage_status:
        entry = (state.get("stages") or {}).get(stage)
        if isinstance(entry, dict):
            entry["status"] = stage_status
    tracker.append_activity(
        "gate",
        f"{decision_id} {action} | {reason.get('reason_text') or ''}",
        event_key=decision_id,
    )
    tracker.commit_and_sync(f"product: gate {action}", state)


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


def _fenced_json(text: str, label: str) -> dict[str, Any] | None:
    pattern = re.compile(rf"```(?:json\s+)?{label}\n(.*?)```", re.S | re.I)
    match = pattern.search(text or "")
    if not match:
        return None
    try:
        loaded = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _dimensions_from_proposal(text: str, category: str | None) -> list[str]:
    parsed = _fenced_json(text, "pivot_proposal") or {}
    raw = parsed.get("dimensions")
    found: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            name = str(item).strip().casefold().replace(" ", "_")
            if name in PIVOT_DIMENSIONS and name not in found:
                found.append(name)
    if not found and category in PIVOT_DIMENSIONS:
        found.append(category)
    return found


def _read_memo(tracker: ProductTracker, stage: str) -> str:
    path = tracker.repo / "docs" / "discovery" / gate_memo_filename(stage)
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return ""


def _stage_writeup_path(tracker: ProductTracker, stage: str) -> Path:
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", stage).strip("-").lower() + ".md"
    return tracker.repo / "docs" / "discovery" / filename


def _move_to_killed(vikunja: VikunjaClient | None, task: dict[str, Any]) -> tuple[bool, str]:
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
    bucket_id = vikunja.find_bucket_id(project_id, view_id, KILLED_COLUMN)
    if bucket_id is None:
        bucket_id, error = vikunja.ensure_bucket(project_id, view_id, KILLED_COLUMN)
        if bucket_id is None:
            return False, error or "Could not create the Killed column."
    return vikunja.move_task_to_bucket(project_id, view_id, bucket_id, int(task["id"]))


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


def _open_gate_id(state: dict[str, Any]) -> str | None:
    for item in reversed(state.get("gate_reviews") or []):
        if isinstance(item, dict) and item.get("status") in {"awaiting_decision", "on_hold"}:
            return str(item.get("gate_id"))
    reviews = state.get("gate_reviews") or []
    if reviews and isinstance(reviews[-1], dict):
        return str(reviews[-1].get("gate_id"))
    return None


def _next_model_run_id(tracker: ProductTracker) -> str:
    state = tracker.load_state()
    runs = state.get("model_runs") or []
    return f"run-{len(runs) + 1:04d}"


def _recommended(value: Any) -> str | None:
    action = canonical_action(str(value or ""))
    return action if action in GATE_ACTIONS else None


def _patterns(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "interesting")
        if kind not in {"interesting", "concerning", "opportunity"}:
            kind = "interesting"
        rows.append(
            {
                "pattern_id": str(item.get("pattern_id") or f"pat-{index:04d}"),
                "description": str(item.get("description") or ""),
                "kind": kind,
                "evidence_refs": list(item.get("evidence_refs") or []),
                "selected_for_drilldown": bool(item.get("selected_for_drilldown")),
            }
        )
    return rows


def _pivot_options(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows = []
    for index, item in enumerate(value, start=1):
        if not isinstance(item, dict):
            continue
        rows.append(
            {
                "option_id": str(item.get("option_id") or f"opt-{index:04d}"),
                "dimension": str(item.get("dimension") or ""),
                "proposal": str(item.get("proposal") or ""),
                "expected_impact": str(item.get("expected_impact") or ""),
                "risks": str(item.get("risks") or ""),
            }
        )
    return rows


def _do_adopt(
    tracker: ProductTracker,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    parts = decision.notes.split()
    ids = [part for part in parts if part.startswith("diff-")]
    reason = decision.notes
    for item in ids:
        reason = reason.replace(item, "")
    reason = " ".join(reason.split())
    if not ids or not reason:
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(int(task["id"]), "<p>Comment <code>/gate adopt diff-001 &lt;your reason&gt;</code>.</p>")
        return
    state = tracker.load_state()
    state["key_differentiators"] = ids
    tracker.record_decision(
        topic="key differentiators",
        choice="adopt " + ", ".join(ids),
        rationale=reason,
        decided_by=decided_by,
        stage=stage,
        is_gate=True,
    )
    state = tracker.load_state()
    state["key_differentiators"] = ids
    tracker.commit_and_sync("product: adopt differentiators", state)
    prd = tracker.repo / "docs" / "PRD.md"
    existing = prd.read_text(encoding="utf-8") if prd.is_file() else "# PRD\n"
    note = "\n\n## Adopted key differentiators\n\n" + "\n".join(f"- {item}" for item in ids) + f"\n\nReason: {reason}\n"
    if "## Adopted key differentiators" not in existing:
        prd.write_text(existing.rstrip() + note, encoding="utf-8")
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(int(task["id"]), "<p>Adopted key differentiators: " + ", ".join(ids) + ".</p>")


def _do_spawn_mvp(
    tracker: ProductTracker,
    settings: Any,
    vikunja: VikunjaClient | None,
    task: dict[str, Any],
    decision: GateDecision,
    decided_by: str,
    stage: str,
) -> None:
    parts = decision.notes.split()
    mvp_id = next((part for part in parts if part.startswith("mvp-")), "")
    reason = " ".join(part for part in parts if part != mvp_id)
    if not mvp_id or not reason:
        if vikunja is not None and vikunja.enabled:
            vikunja.add_comment(int(task["id"]), "<p>Comment <code>/gate spawn-mvp mvp-001 &lt;your reason&gt;</code>.</p>")
        return
    parent = tracker.load_state()
    slug = f"{parent.get('slug') or 'product'}-{mvp_id}"
    title = f"MVP {mvp_id} from {parent.get('name') or parent.get('slug')}"
    description = (
        f"Spawned from {parent.get('slug')} after `/gate spawn-mvp {mvp_id}`.\n"
        f"Reason: {reason}\n"
        "A GitHub repo is needed. Repo creation stays manual for now."
    )
    child_task_id = None
    if vikunja is not None and vikunja.enabled:
        child_task_id = vikunja.create_task(3, title, description)
        bucket_id = vikunja.find_bucket_id(3, 20, "01. Raw Concept & Thesis")
        if child_task_id and bucket_id:
            vikunja.move_task_to_bucket(3, 20, bucket_id, child_task_id)
    from product_tracker import init_product

    child = init_product(
        slug=slug,
        name=title,
        repos_dir=str(getattr(settings, "product_repos_dir", "") or tracker.repo.parent),
        vikunja_project_id=3,
        vikunja_task_id=child_task_id,
        git_sync=False,
    )
    child_tracker = ProductTracker(child, git_sync=False)
    child_state = child_tracker.load_state()
    child_state["parent_product_slug"] = str(parent.get("slug") or "")
    child_state["parent_task_id"] = parent.get("vikunja_task_id")
    child_state["repo_needed"] = True
    child_state["github_repo"] = ""
    child_tracker.commit_and_sync("product: spawned MVP needs a repo", child_state)
    tracker.record_decision(
        topic=f"spawn {mvp_id}",
        choice=mvp_id,
        rationale=reason,
        decided_by=decided_by,
        stage=stage,
        is_gate=True,
    )
    if vikunja is not None and vikunja.enabled:
        vikunja.add_comment(
            int(task["id"]),
            f"<p>Spawned MVP {mvp_id} as a new Stage 01 card. A GitHub repo is still needed.</p>",
        )


def _pricing_card_summary(tracker: ProductTracker, stage: str) -> str:
    from gatekeeper import stage_key

    if stage_key(stage) == "market_landscape":
        from landscape_stage import landscape_card_summary

        return landscape_card_summary(tracker)
    if stage_key(stage) == "differentiator":
        from differentiator_stage import differentiator_card_summary

        return differentiator_card_summary(tracker)
    if stage_key(stage) != "competitor_scan":
        return ""
    from competitor_db import PricingDatabase

    db = PricingDatabase(tracker.pricing_path)
    try:
        db.init()
        lines = db.card_summary_lines()
    finally:
        db.close()
    if not lines:
        return ""
    items = "".join(f"<li>{_escape(line)}</li>" for line in lines)
    return f"<h3>Competitor scan summary</h3><ul>{items}</ul>"


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


_ = (identify_stage, maybe_track_stage_event, TRACKS)
