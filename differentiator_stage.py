"""Key differentiator stress-test: parse, store, report, and card summary."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from competitor_db import PricingDatabase

logger = logging.getLogger("differentiator_stage")

CANONICAL_REPORT = "docs/discovery/04-key-differentiator-stress-test.md"
TYPES = {
    "proprietary_data",
    "proprietary_technology",
    "brand",
    "distribution_network",
    "supply_chain",
    "partner_or_customer_relationships",
    "novel_delivery_or_ux",
    "business_model",
    "cost_structure",
    "other",
}
VERDICTS = {"supported", "unsupported", "unknown"}
RECOMMENDATIONS = {"keep", "strengthen", "replace", "drop"}

DIFF_FIELDS = {
    "id": ("id", "differentiator_id"),
    "name": ("name", "title", "label", "differentiator"),
    "type": ("type", "kind", "category"),
    "source": ("source", "origin"),
    "impact_rating": ("impact_rating", "impact", "rating"),
    "recommendation": ("recommendation", "verdict"),
    "trend_check": ("trend_check", "trend"),
}
ASSUMPTION_FIELDS = {
    "id": ("id", "assumption_id"),
    "differentiator_id": ("differentiator_id", "differentiator"),
    "statement": ("statement", "assumption", "text", "name"),
    "verdict": ("verdict", "status"),
    "evidence": ("evidence",),
    "confidence": ("confidence",),
    "test_plan": ("test_plan", "test", "plan"),
}
ANALOG_FIELDS = {
    "id": ("id", "analog_id"),
    "differentiator_id": ("differentiator_id", "differentiator"),
    "case_name": ("case_name", "name", "case", "title"),
    "outcome": ("outcome", "result"),
    "lesson": ("lesson", "evidence"),
    "source_url": ("source_url", "source", "url"),
}
MVP_FIELDS = {
    "id": ("id", "mvp_id"),
    "differentiator_id": ("differentiator_id", "differentiator"),
    "assumption_id": ("assumption_id", "assumption"),
    "scope": ("scope", "description"),
    "success_metric": ("success_metric", "metric"),
    "time_estimate": ("time_estimate", "time"),
    "cost_estimate": ("cost_estimate", "cost"),
    "ecosystem": ("ecosystem", "market"),
}


def parse_differentiator_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    match = re.search(r"```(?:json\s+)?differentiator_data\n(.*?)```", text, re.S)
    if not match:
        return None
    try:
        loaded = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    normalized, unmapped = normalize_differentiator_payload(loaded)
    for key in unmapped:
        logger.warning("differentiator JSON key was not mapped: %s", key)
    return normalized


def normalize_differentiator_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    unmapped: list[str] = []
    result = {
        "differentiators": _rows(payload.get("differentiators") or payload.get("candidates"), DIFF_FIELDS, "differentiators", unmapped),
        "assumptions": _rows(payload.get("assumptions"), ASSUMPTION_FIELDS, "assumptions", unmapped),
        "analogs": _rows(payload.get("analogs") or payload.get("analogues"), ANALOG_FIELDS, "analogs", unmapped),
        "mvp_proposals": _rows(payload.get("mvp_proposals") or payload.get("mvps"), MVP_FIELDS, "mvp_proposals", unmapped),
        "alternatives": _rows(payload.get("alternatives") or payload.get("suggested_differentiators"), DIFF_FIELDS, "alternatives", unmapped),
    }
    for index, row in enumerate(result["differentiators"], start=1):
        row.setdefault("id", f"diff-{index:03d}")
        if row.get("type") not in TYPES:
            row["type"] = "other"
        if row.get("recommendation") not in RECOMMENDATIONS:
            row["recommendation"] = "strengthen"
    for index, row in enumerate(result["assumptions"], start=1):
        row.setdefault("id", f"asm-{index:03d}")
        if row.get("verdict") not in VERDICTS:
            row["verdict"] = "unknown"
    for index, row in enumerate(result["mvp_proposals"], start=1):
        row.setdefault("id", f"mvp-{index:03d}")
    known = {"differentiators", "candidates", "assumptions", "analogs", "analogues", "mvp_proposals", "mvps", "alternatives", "suggested_differentiators"}
    for key in payload:
        if key not in known:
            unmapped.append(key)
    return result, unmapped


def ingest_differentiator_writeup(tracker: Any, artifact_text: str) -> None:
    payload = parse_differentiator_block(artifact_text) or {
        "differentiators": [],
        "assumptions": [],
        "analogs": [],
        "mvp_proposals": [],
        "alternatives": [],
    }
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        db.store_differentiators(payload)
        report = render_differentiator_report(payload, artifact_text)
    finally:
        db.close()
    path = tracker.repo / CANONICAL_REPORT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")


def render_differentiator_report(payload: dict[str, Any], writeup: str = "") -> str:
    lines = ["# Key differentiator stress-test", ""]
    lines.extend(_table("Differentiators", payload.get("differentiators"), ("id", "name", "type", "impact_rating", "recommendation", "trend_check")))
    lines.extend(_table("Assumptions", payload.get("assumptions"), ("id", "differentiator_id", "statement", "verdict", "evidence", "confidence", "test_plan")))
    lines.extend(_table("Analogs", payload.get("analogs"), ("case_name", "differentiator_id", "outcome", "lesson", "source_url")))
    lines.extend(_table("MVP proposals", payload.get("mvp_proposals"), ("id", "differentiator_id", "scope", "success_metric", "time_estimate", "cost_estimate")))
    lines.extend(_table("Additional differentiators worth testing", payload.get("alternatives"), ("id", "name", "type", "source")))
    if writeup.strip():
        lines.extend(["## Stage write-up", "", writeup.strip(), ""])
    return "\n".join(lines).rstrip() + "\n"


def differentiator_card_summary(tracker: Any) -> str:
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        lines = db.differentiator_card_lines()
    finally:
        db.close()
    if not lines:
        return ""
    items = "".join(f"<li>{_escape(line)}</li>" for line in lines)
    return f"<h3>Key differentiator summary</h3><ul>{items}</ul>"


def differentiator_prompt_notes(tracker: Any) -> str:
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        return "\n".join(db.differentiator_card_lines())
    finally:
        db.close()


def differentiator_business_context(tracker: Any) -> str:
    from landscape_stage import landscape_business_context

    lines = [landscape_business_context(tracker), "", "Take a challenger role. Test whether each expected advantage would actually change the outcome."]
    state = tracker.load_state()
    for title in ("02. Market Landscape & Trends", "03. Market & Competitor Wide Scan"):
        entry = (state.get("stages") or {}).get(title) or {}
        summary = str(entry.get("summary") or "").strip() if isinstance(entry, dict) else ""
        if summary:
            lines.append(f"{title} summary: {summary}")
        artifact = str(entry.get("artifact_path") or "") if isinstance(entry, dict) else ""
        path = tracker.repo / artifact if artifact else None
        if path is not None and path.is_file():
            lines.append(path.read_text(encoding="utf-8")[:2500])
    return "\n".join(line for line in lines if line is not None).strip()


def find_saved_differentiator_output(tracker: Any) -> str:
    path = tracker.repo / CANONICAL_REPORT
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        if "differentiator_data" in text:
            return text
    state = tracker.load_state()
    entry = (state.get("stages") or {}).get("04. Key Differentiator Stress-Test") or {}
    artifact = str(entry.get("artifact_path") or "") if isinstance(entry, dict) else ""
    if artifact:
        saved = tracker.repo / artifact
        if saved.is_file() and "differentiator_data" in saved.read_text(encoding="utf-8"):
            return saved.read_text(encoding="utf-8")
    return ""


def _rows(rows: Any, fields: dict[str, tuple[str, ...]], section: str, unmapped: list[str]) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    known = {alias for aliases in fields.values() for alias in aliases}
    out = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        row: dict[str, Any] = {}
        for canonical, aliases in fields.items():
            for alias in aliases:
                if alias in item and item.get(alias) not in (None, ""):
                    value = item.get(alias)
                    row[canonical] = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True) if isinstance(value, (dict, list)) else str(value)
                    break
        for key in item:
            if key not in known:
                unmapped.append(f"{section}.{key}")
        out.append(row)
    return out


def _table(title: str, rows: Any, columns: tuple[str, ...]) -> list[str]:
    lines = [f"## {title}", ""]
    if not isinstance(rows, list) or not rows:
        lines.extend(["No rows were stored.", ""])
        return lines
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("| " + " | ".join(":---" for _ in columns) + " |")
    for row in rows:
        if isinstance(row, dict):
            lines.append("| " + " | ".join(str(row.get(col) or "") for col in columns) + " |")
    lines.append("")
    return lines


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
