"""Best-effort feature trend lookup for Stage 02.

Wayback Machine snapshots are the network signal. Google Trends is used only
when pytrends imports and returns data. The selected Gemini model reads the
evidence. Every network call has a timeout, and the whole pass has a cap and
a time budget. Failures fall back to Unknown. Tests replace the fetchers.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

TRENDS = ("Growing", "Stable", "Phasing out", "Unknown")
DEFAULT_MAX_LOOKUPS = 12
DEFAULT_TIMEOUT_SEC = 8.0
DEFAULT_BUDGET_SEC = 45.0
CACHE_DAYS = 30

Fetch = Callable[[str, float], str]


def trend_lookup_enabled() -> bool:
    raw = os.environ.get("FEATURE_TREND_LOOKUP", "true").strip().casefold()
    return raw not in {"0", "false", "no", "off"}


def analyze_feature_trends(
    db: Any,
    *,
    gemini: Any = None,
    fetch: Fetch | None = None,
    trends_fetch: Callable[[str], str] | None = None,
) -> dict[str, int]:
    """Fill trend columns for noteworthy and widespread features on the latest scan."""
    if not trend_lookup_enabled():
        return {"checked": 0, "cached": 0, "skipped": 0}
    getter = fetch or fetch_url
    budget = _env_float("FEATURE_TREND_BUDGET_SEC", DEFAULT_BUDGET_SEC)
    timeout = _env_float("FEATURE_TREND_TIMEOUT_SEC", DEFAULT_TIMEOUT_SEC)
    cap = _env_int("FEATURE_TREND_MAX_LOOKUPS", DEFAULT_MAX_LOOKUPS)
    deadline = time.monotonic() + max(1.0, budget)
    checked = 0
    cached = 0
    skipped = 0
    lookups = 0
    features = [
        row
        for row in db.list_features()
        if _text(row["commonality_class"]) in {"noteworthy", "widespread"}
        or int(row["noteworthy"] or 0) == 1
    ]
    for row in features:
        if _text(row["trend"]) in TRENDS and _text(row["trend_checked_at"]):
            cached += 1
            continue
        reused = db.cached_feature_trend(_text(row["feature_key"]))
        if reused:
            db.save_feature_trend(
                int(row["id"]),
                trend=reused["trend"],
                evidence=reused["trend_evidence"],
                source=reused["trend_source"],
                checked_at=reused["trend_checked_at"],
            )
            cached += 1
            continue
        if lookups >= cap or time.monotonic() >= deadline:
            db.save_feature_trend(
                int(row["id"]),
                trend="Unknown",
                evidence="Trend lookup stopped at the call cap or time budget.",
                source="budget",
                checked_at=_utc_now(),
            )
            skipped += 1
            continue
        name = _text(row["name"]) or _text(row["feature_key"])
        evidence_bits: list[str] = []
        sources: list[str] = []
        wayback = _wayback_signal(db, row, getter, timeout, deadline)
        lookups += wayback["lookups"]
        if wayback["note"]:
            evidence_bits.append(wayback["note"])
            sources.append("wayback")
        trends_note = _google_trends_signal(name, trends_fetch)
        if trends_note:
            evidence_bits.append(trends_note)
            sources.append("google_trends")
        model_trend, model_note = _model_signal(gemini, name, evidence_bits)
        if model_note:
            evidence_bits.append(model_note)
            sources.append("gemini")
        trend = model_trend or wayback["trend"] or "Unknown"
        if trend not in TRENDS:
            trend = "Unknown"
        db.save_feature_trend(
            int(row["id"]),
            trend=trend,
            evidence="; ".join(evidence_bits)[:500] or "No trend evidence was available.",
            source=",".join(sources) or "none",
            checked_at=_utc_now(),
        )
        checked += 1
    return {"checked": checked, "cached": cached, "skipped": skipped}


def fetch_url(url: str, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "leanative-factory/1.4"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(200_000).decode("utf-8", "replace")


def _wayback_signal(
    db: Any,
    feature: Any,
    fetch: Fetch,
    timeout: float,
    deadline: float,
) -> dict[str, Any]:
    urls = db.feature_source_urls(int(feature["id"]))[:2]
    if not urls:
        return {"trend": "", "note": "", "lookups": 0}
    name = (_text(feature["name"]) or _text(feature["feature_key"])).casefold()
    lookups = 0
    older_hits = 0
    newer_hits = 0
    compared = 0
    sample_url = ""
    for page in urls:
        if time.monotonic() >= deadline:
            break
        try:
            older = _snapshot_near(page, years_ago=2, fetch=fetch, timeout=timeout)
            lookups += 1
            newer = _snapshot_near(page, years_ago=0, fetch=fetch, timeout=timeout)
            lookups += 1
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            continue
        if not older or not newer:
            continue
        compared += 1
        sample_url = page
        if name and name in older.casefold():
            older_hits += 1
        if name and name in newer.casefold():
            newer_hits += 1
    if compared == 0:
        return {"trend": "", "note": "Wayback had no usable snapshots.", "lookups": lookups}
    if newer_hits > older_hits:
        trend = "Growing"
        note = f"Wayback: feature text is more common on recent snapshots of {sample_url}."
    elif older_hits > newer_hits:
        trend = "Phasing out"
        note = f"Wayback: feature text appears on older snapshots of {sample_url} and less often now."
    elif newer_hits:
        trend = "Stable"
        note = f"Wayback: feature text appears on both older and recent snapshots of {sample_url}."
    else:
        trend = ""
        note = f"Wayback snapshots of {sample_url} did not mention the feature name."
    return {"trend": trend, "note": note, "lookups": lookups}


def _snapshot_near(page: str, *, years_ago: int, fetch: Fetch, timeout: float) -> str:
    target = datetime.now(timezone.utc) - timedelta(days=365 * years_ago)
    stamp = target.strftime("%Y%m%d")
    query = urllib.parse.urlencode(
        {
            "url": page,
            "output": "json",
            "fl": "timestamp,original,statuscode",
            "filter": "statuscode:200",
            "limit": "1",
            "from": stamp if years_ago else (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y%m%d"),
        }
    )
    raw = fetch("https://web.archive.org/cdx/search/cdx?" + query, timeout)
    rows = json.loads(raw) if raw.strip().startswith("[") else []
    if not isinstance(rows, list) or len(rows) < 2:
        return ""
    timestamp = str(rows[1][0])
    original = str(rows[1][1])
    snapshot = f"https://web.archive.org/web/{timestamp}id_/{original}"
    return fetch(snapshot, timeout)


def _google_trends_signal(name: str, trends_fetch: Callable[[str], str] | None) -> str:
    if trends_fetch is not None:
        try:
            return trends_fetch(name)
        except Exception:
            return "Google Trends lookup failed."
    try:
        from pytrends.request import TrendReq
    except Exception:
        return "Google Trends skipped: pytrends is not installed or did not import."
    try:
        client = TrendReq(hl="en-US", tz=0, timeout=(4, 8))
        client.build_payload([name], timeframe="today 12-m")
        frame = client.interest_over_time()
        if frame is None or frame.empty or name not in frame.columns:
            return "Google Trends returned no series."
        series = [int(value) for value in frame[name].tolist() if value is not None]
        if len(series) < 4:
            return "Google Trends series was too short."
        start = sum(series[: max(1, len(series) // 4)]) / max(1, len(series) // 4)
        end = sum(series[-max(1, len(series) // 4) :]) / max(1, len(series) // 4)
        if end > start * 1.15:
            direction = "rising"
        elif end < start * 0.85:
            direction = "falling"
        else:
            direction = "flat"
        return f"Google Trends interest over 12 months looks {direction}."
    except Exception as exc:
        return f"Google Trends skipped: {type(exc).__name__}."


def _model_signal(gemini: Any, name: str, evidence: list[str]) -> tuple[str, str]:
    if gemini is None or not getattr(gemini, "configured", True):
        return "", ""
    prompt = "\n".join(
        [
            "Classify one competitor feature trend.",
            "Return JSON only: {\"trend\": \"Growing|Stable|Phasing out|Unknown\", \"evidence\": \"short note\"}.",
            "Use Unknown when the evidence is thin. Do not invent sources.",
            f"Feature: {name}",
            "Evidence:",
            "\n".join(evidence) or "(none)",
        ]
    )
    try:
        result = gemini.generate(prompt, web_search=False)
    except Exception:
        return "", ""
    if not getattr(result, "ok", False):
        return "", ""
    text = getattr(result, "text", "") or ""
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return "", ""
    try:
        loaded = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return "", ""
    trend = str(loaded.get("trend") or "").strip()
    note = str(loaded.get("evidence") or "").strip()
    if trend not in TRENDS:
        trend = "Unknown"
    return trend, note


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default
