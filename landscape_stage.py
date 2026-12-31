"""Market landscape stage: parse, store, report, and card summary."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from competitor_db import PricingDatabase

logger = logging.getLogger("landscape_stage")

TRENDS = {"Growing", "Stable", "Shrinking", "Unknown"}
CONFIDENCE = {"high", "medium", "low", "unknown"}
CANONICAL_REPORT = "docs/discovery/02-market-landscape-trends.md"
STRAY_REPORT = "docs/discovery/02.-market-landscape-trends.md"

PLAYER_FIELDS = {
    "name": ("name", "title", "label", "player", "company"),
    "role": ("role", "category", "role_in_chain", "type"),
    "classification": ("classification",),
    "trend": ("trend",),
    "evidence": ("evidence", "offering_and_pricing"),
    "source_url": ("source_url", "source", "url"),
    "confidence": ("confidence",),
    "player_id": ("player_id",),
    "partner_type": ("partner_type",),
}
FACTOR_FIELDS = {
    "name": ("name", "factor", "title", "label"),
    "kind": ("kind", "type", "category"),
    "trend": ("trend",),
    "evidence": ("evidence",),
    "source_url": ("source_url", "source", "url"),
    "confidence": ("confidence",),
    "effect": ("effect", "impact_type"),
    "impact": ("impact", "impact_if_shifts"),
    "mitigation": ("mitigation",),
    "detail": ("detail",),
}
SIZE_FIELDS = {
    "value": ("value", "value_usd", "value_text", "amount", "value_usd_range"),
    "method": ("method",),
    "sources": ("sources", "source", "source_url", "label"),
    "guess": ("guess",),
    "trend": ("trend",),
    "confidence": ("confidence",),
    "source_url": ("source_url",),
    "is_guess": ("is_guess",),
    "label": ("label",),
    "evidence": ("evidence",),
    "sourced_anchor_usd": ("sourced_anchor_usd",),
}


def parse_landscape_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    match = re.search(r"```(?:json\s+)?landscape_data\n(.*?)```", text, re.S)
    if not match:
        return None
    try:
        loaded = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None
    normalized, unmapped = normalize_landscape_payload(loaded)
    for key in unmapped:
        logger.warning("landscape JSON key was not mapped: %s", key)
    return normalized


def normalize_landscape_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Map common Gemini key synonyms onto the landscape contract."""
    unmapped: list[str] = []
    players = []
    for item in payload.get("players") or []:
        if isinstance(item, dict):
            players.append(_normalize_row(item, PLAYER_FIELDS, "players", unmapped))
    size_in = payload.get("market_size") if isinstance(payload.get("market_size"), dict) else {}
    size: dict[str, Any] = {}
    for key in ("tam", "sam", "som"):
        item = size_in.get(key)
        if isinstance(item, dict):
            size[key] = _normalize_size(item, f"market_size.{key}", unmapped)
        elif item not in (None, ""):
            size[key] = {"value": _display_value("value", item)}
    for key in size_in:
        if key not in {"tam", "sam", "som"}:
            unmapped.append(f"market_size.{key}")
    demand = _normalize_list(payload.get("demand"), FACTOR_FIELDS, "demand", unmapped)
    technologies = _normalize_list(payload.get("technologies"), FACTOR_FIELDS, "technologies", unmapped)
    dependencies = _normalize_list(payload.get("dependencies"), FACTOR_FIELDS, "dependencies", unmapped)
    for key in payload:
        if key not in {"players", "market_size", "demand", "technologies", "dependencies"}:
            unmapped.append(key)
    return (
        {
            "players": players,
            "market_size": size,
            "demand": demand,
            "technologies": technologies,
            "dependencies": dependencies,
        },
        unmapped,
    )


def ingest_landscape_writeup(tracker: Any, artifact_text: str) -> None:
    payload = parse_landscape_block(artifact_text) or {}
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        db.store_landscape(payload)
        _maybe_note_wayback(db)
        report = render_landscape_report(payload, artifact_text)
    finally:
        db.close()
    path = tracker.repo / CANONICAL_REPORT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8")


def render_landscape_report(payload: dict[str, Any], writeup: str = "") -> str:
    lines = ["# Market landscape and trends", ""]
    lines.extend(_table("Value chain players", payload.get("players"), ("name", "role", "classification", "trend", "confidence", "source_url")))
    size = payload.get("market_size") if isinstance(payload.get("market_size"), dict) else {}
    lines.extend(["## Market size", "", "| Measure | Value | Method | Sources | Guess |", "| :--- | :--- | :--- | :--- | :--- |"])
    for key in ("tam", "sam", "som"):
        item = size.get(key) if isinstance(size.get(key), dict) else {}
        lines.append(
            f"| {key.upper()} | {item.get('value') or 'Unknown'} | {item.get('method') or ''} | {item.get('sources') or ''} | {item.get('guess') or ''} |"
        )
    lines.append("")
    lines.extend(_table("Demand signals and drivers", payload.get("demand"), ("name", "kind", "trend", "evidence", "confidence", "source_url")))
    lines.extend(_table("Technologies", payload.get("technologies"), ("name", "kind", "effect", "trend", "evidence", "confidence", "source_url")))
    lines.extend(_table("Dependencies and contingencies", payload.get("dependencies"), ("name", "kind", "trend", "impact", "mitigation", "confidence", "source_url")))
    if writeup.strip():
        lines.extend(["## Stage write-up", "", writeup.strip(), ""])
    return "\n".join(lines).rstrip() + "\n"


def landscape_card_summary(tracker: Any) -> str:
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        lines = db.landscape_card_lines()
    finally:
        db.close()
    if not lines:
        return ""
    items = "".join(f"<li>{_escape(line)}</li>" for line in lines)
    return f"<h3>Market landscape summary</h3><ul>{items}</ul>"


def landscape_prompt_notes(tracker: Any) -> str:
    db = PricingDatabase(tracker.competitor_path)
    try:
        db.init()
        return "\n".join(db.landscape_card_lines())
    finally:
        db.close()


def landscape_business_context(tracker: Any) -> str:
    """Business context for the landscape prompt. The website alone is not the product."""
    state = tracker.load_state()
    lines: list[str] = []
    focus = str(state.get("analysis_focus") or "").strip()
    if focus:
        lines.extend(["Analysis focus:", focus, ""])
    lines.append("Analyze the business, offer, and customer. Do not treat the public website as the product unless the context says the website is the offer.")
    name = str(state.get("name") or "").strip()
    if name:
        lines.append(f"Product name: {name}")
    description = str(state.get("description") or "").strip()
    if description:
        lines.append(f"Product description: {description}")
    stage = (state.get("stages") or {}).get("01. Raw Concept & Thesis") or {}
    summary = str(stage.get("summary") or "").strip() if isinstance(stage, dict) else ""
    if summary:
        lines.extend(["", "Stage 01 thesis summary:", summary])
    artifact = str(stage.get("artifact_path") or "") if isinstance(stage, dict) else ""
    thesis_path = tracker.repo / artifact if artifact else None
    if thesis_path is not None and thesis_path.is_file():
        thesis = thesis_path.read_text(encoding="utf-8").strip()
        if thesis:
            lines.extend(["", "Stage 01 thesis:", thesis[:4000]])
    prd_rel = str(state.get("prd_path") or "docs/PRD.md")
    prd_path = tracker.repo / prd_rel
    if prd_path.is_file():
        prd = prd_path.read_text(encoding="utf-8").strip()
        if prd:
            lines.extend(["", "PRD summary:", prd[:3500]])
    return "\n".join(lines).strip()


def find_saved_landscape_output(tracker: Any) -> str:
    """Return saved raw landscape output, or an empty string if none was saved."""
    state = tracker.load_state()
    stage = (state.get("stages") or {}).get("02. Market Landscape & Trends") or {}
    candidates = [
        tracker.repo / CANONICAL_REPORT,
        tracker.repo / STRAY_REPORT,
    ]
    artifact = str(stage.get("artifact_path") or "") if isinstance(stage, dict) else ""
    if artifact:
        candidates.append(tracker.repo / artifact)
    seen: set[str] = set()
    for path in candidates:
        key = str(path)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        text = path.read_text(encoding="utf-8")
        if "landscape_data" in text:
            return text
    return ""


def _normalize_list(rows: Any, fields: dict[str, tuple[str, ...]], section: str, unmapped: list[str]) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        return []
    return [_normalize_row(item, fields, section, unmapped) for item in rows if isinstance(item, dict)]


def _normalize_row(item: dict[str, Any], fields: dict[str, tuple[str, ...]], section: str, unmapped: list[str]) -> dict[str, Any]:
    known = {alias for aliases in fields.values() for alias in aliases}
    row: dict[str, Any] = {}
    for canonical, aliases in fields.items():
        for alias in aliases:
            if alias in item and item.get(alias) not in (None, ""):
                row[canonical] = item.get(alias)
                break
    for key in item:
        if key not in known:
            unmapped.append(f"{section}.{key}")
    return row


def _normalize_size(item: dict[str, Any], section: str, unmapped: list[str]) -> dict[str, Any]:
    row = _normalize_row(item, SIZE_FIELDS, section, unmapped)
    raw_key = ""
    for alias in SIZE_FIELDS["value"]:
        if alias in item and item.get(alias) not in (None, ""):
            raw_key = alias
            break
    if "value" in row:
        row["value"] = _display_value(raw_key, row["value"])
    if row.get("is_guess") in (True, "true", "True", 1, "1") and not row.get("guess"):
        row["guess"] = str(row.get("label") or "guess")
    if row.get("evidence") and not row.get("sources"):
        row["sources"] = str(row.get("evidence"))
    elif row.get("evidence") and row.get("sources") and str(row["evidence"]) not in str(row["sources"]):
        row["sources"] = f"{row['sources']}; {row['evidence']}"
    if row.get("sourced_anchor_usd") not in (None, ""):
        anchor = _display_value("sourced_anchor_usd", row["sourced_anchor_usd"])
        row["sources"] = f"{row.get('sources') or ''} Sourced anchor: {anchor}.".strip()
    row.pop("is_guess", None)
    row.pop("label", None)
    row.pop("evidence", None)
    row.pop("sourced_anchor_usd", None)
    return row


def _display_value(source_key: str, value: Any) -> str:
    if isinstance(value, list) and len(value) == 2:
        return f"{_display_value(source_key or 'value_usd', value[0])} to {_display_value(source_key or 'value_usd', value[1])}"
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if "usd" in source_key or source_key in {"amount", "value_usd"}:
            if float(value).is_integer():
                return f"${value:,.0f}"
            return f"${value:,.2f}"
        return str(value)
    return str(value)


def _maybe_note_wayback(db: Any) -> None:
    """Best-effort Wayback note. The stage still succeeds if the lookup is off or fails."""
    try:
        from feature_trends import trend_lookup_enabled
    except Exception:
        return
    if not trend_lookup_enabled():
        return
    try:
        import time

        from feature_trends import _snapshot_near, fetch_url
    except Exception:
        return
    deadline = time.monotonic() + 20.0
    rows = list(db.connect().execute(
        "SELECT id, name, source_url, trend, evidence FROM market_factors WHERE trend = 'Unknown' AND source_url != '' LIMIT 4"
    ))
    for row in rows:
        if time.monotonic() >= deadline:
            break
        try:
            older = _snapshot_near(str(row["source_url"]), years_ago=2, fetch=fetch_url, timeout=6.0)
            newer = _snapshot_near(str(row["source_url"]), years_ago=0, fetch=fetch_url, timeout=6.0)
        except Exception:
            continue
        if not older or not newer:
            continue
        name = str(row["name"] or "").casefold()
        note = "Wayback snapshots were checked."
        trend = row["trend"]
        if name and name in newer.casefold() and name not in older.casefold():
            trend = "Growing"
            note = "The factor name appears in a recent Wayback snapshot and not in one from about two years ago."
        elif name and name in older.casefold() and name not in newer.casefold():
            trend = "Shrinking"
            note = "The factor name appears in an older Wayback snapshot and not in the recent one."
        db.connect().execute(
            "UPDATE market_factors SET trend = ?, evidence = ? WHERE id = ?",
            (trend, (str(row["evidence"] or "") + " " + note).strip(), int(row["id"])),
        )
    db.connect().commit()


def _table(title: str, rows: Any, columns: tuple[str, ...]) -> list[str]:
    lines = [f"## {title}", ""]
    if not isinstance(rows, list) or not rows:
        lines.extend(["No rows were stored.", ""])
        return lines
    lines.append("| " + " | ".join(columns) + " |")
    lines.append("| " + " | ".join(":---" for _ in columns) + " |")
    for row in rows:
        if not isinstance(row, dict):
            continue
        lines.append("| " + " | ".join(str(row.get(col) or "") for col in columns) + " |")
    lines.append("")
    return lines


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
