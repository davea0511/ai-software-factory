"""Market landscape stage: parse, store, report, and card summary."""

from __future__ import annotations

import json
import re
from typing import Any

from competitor_db import PricingDatabase

TRENDS = {"Growing", "Stable", "Shrinking", "Unknown"}
CONFIDENCE = {"high", "medium", "low", "unknown"}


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
    return loaded if isinstance(loaded, dict) else None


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
    path = tracker.repo / "docs" / "discovery" / "02-market-landscape-trends.md"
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
