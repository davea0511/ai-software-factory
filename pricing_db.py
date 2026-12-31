"""Per-product competitor pricing database.

Each product repo stores scraped competitor prices in ``data/pricing.db``.
This module creates the SQLite tables, ingests structured scan data, computes
price stats, and renders the competitive pricing section of a Stage 02 report.

The analytics helpers are plain Python. They do not call Gemini or the network.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCENARIO_TYPES = (
    "one_time",
    "recurring",
    "tiered",
    "usage_based",
    "hybrid",
    "freemium_or_trial",
    "custom_quote",
)

# Each basis is its own distribution. Never mix these in one low/high/mean/median.
PRICING_BASES = (
    "one_time",
    "recurring_monthly",
    "usage_based",
    "hybrid",
    "custom_quote",
)
BASIS_LABELS = {
    "one_time": "One-time prices",
    "recurring_monthly": "Recurring monthly prices",
    "usage_based": "Usage-based prices",
    "hybrid": "Hybrid prices",
    "custom_quote": "Custom quote starting prices",
}

# Split the report by segment when within-group spread is at least this much
# tighter than the combined pool. 0.80 means "20 percent tighter".
TIGHTNESS_RATIO = 0.80
MIN_GROUPS_FOR_SPLIT = 2
MIN_PRICED_PER_GROUP = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS competitors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    website_url TEXT NOT NULL DEFAULT '',
    segment_group TEXT NOT NULL DEFAULT '',
    executive_summary TEXT NOT NULL DEFAULT '',
    product_summary TEXT NOT NULL DEFAULT '',
    value_proposition TEXT NOT NULL DEFAULT '',
    estimated_market_cap TEXT NOT NULL DEFAULT '',
    estimated_revenue TEXT NOT NULL DEFAULT '',
    employee_count INTEGER,
    funding TEXT NOT NULL DEFAULT '',
    target_customer TEXT NOT NULL DEFAULT '',
    is_top_3_largest INTEGER NOT NULL DEFAULT 0,
    size_rank INTEGER,
    source_url TEXT NOT NULL DEFAULT '',
    scraped_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pricing_scenarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competitor_id INTEGER NOT NULL,
    scenario_type TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    normalized_amount_usd REAL,
    billing_interval TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    scenario_json TEXT NOT NULL DEFAULT '{}',
    source_url TEXT NOT NULL DEFAULT '',
    scraped_at TEXT NOT NULL,
    FOREIGN KEY (competitor_id) REFERENCES competitors(id)
);

CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    total_competitors INTEGER NOT NULL,
    segmented INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_pricing_scenarios_competitor
    ON pricing_scenarios(competitor_id);
CREATE INDEX IF NOT EXISTS idx_competitors_segment
    ON competitors(segment_group);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class PriceStats:
    """Comparable price distribution for one pool of competitors."""

    count: int
    priced_count: int
    low: float | None
    high: float | None
    mean: float | None
    median: float | None
    stdev: float | None = None
    iqr: float | None = None
    cv: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "priced_count": self.priced_count,
            "low": self.low,
            "high": self.high,
            "mean": self.mean,
            "median": self.median,
            "stdev": self.stdev,
            "iqr": self.iqr,
            "cv": self.cv,
        }


@dataclass
class FeaturedCompetitor:
    """One of the up-to-five companies shown with full write-up fields."""

    competitor_id: int
    name: str
    reasons: list[str]
    price_usd: float | None
    executive_summary: str
    product_summary: str
    value_proposition: str
    estimated_market_cap: str
    target_customer: str
    website_url: str = ""
    segment_group: str = ""
    size_rank: int | None = None
    price_basis: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "competitor_id": self.competitor_id,
            "name": self.name,
            "reasons": list(self.reasons),
            "price_usd": self.price_usd,
            "price_basis": self.price_basis,
            "executive_summary": self.executive_summary,
            "product_summary": self.product_summary,
            "value_proposition": self.value_proposition,
            "estimated_market_cap": self.estimated_market_cap,
            "target_customer": self.target_customer,
            "website_url": self.website_url,
            "segment_group": self.segment_group,
            "size_rank": self.size_rank,
        }


@dataclass
class SegmentAnalysis:
    name: str
    stats: PriceStats
    featured: list[FeaturedCompetitor] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "stats": self.stats.as_dict(),
            "featured": [item.as_dict() for item in self.featured],
        }


@dataclass
class CompetitiveAnalysis:
    """Full competitive pricing snapshot used by the Markdown report."""

    stats: PriceStats
    featured: list[FeaturedCompetitor]
    segmented: bool
    segments: list[SegmentAnalysis]
    tightness: dict[str, Any]
    stats_by_basis: dict[str, PriceStats] = field(default_factory=dict)
    size_unknown: bool = False
    primary_basis: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "stats": self.stats.as_dict(),
            "stats_by_basis": {key: value.as_dict() for key, value in self.stats_by_basis.items()},
            "featured": [item.as_dict() for item in self.featured],
            "segmented": self.segmented,
            "segments": [item.as_dict() for item in self.segments],
            "tightness": self.tightness,
            "size_unknown": self.size_unknown,
            "primary_basis": self.primary_basis,
        }


class PricingDatabase:
    """SQLite helper for one product ``data/pricing.db`` file."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        return self._conn

    def init(self) -> None:
        conn = self.connect()
        conn.executescript(SCHEMA)
        self._ensure_competitor_columns()
        conn.commit()

    def _ensure_competitor_columns(self) -> None:
        """Add size-signal columns to databases created by the first tracker release."""
        existing = {
            str(row[1])
            for row in self.connect().execute("PRAGMA table_info(competitors)")
        }
        extras = {
            "estimated_revenue": "TEXT NOT NULL DEFAULT ''",
            "employee_count": "INTEGER",
            "funding": "TEXT NOT NULL DEFAULT ''",
        }
        for name, decl in extras.items():
            if name not in existing:
                self.connect().execute(f"ALTER TABLE competitors ADD COLUMN {name} {decl}")

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> PricingDatabase:
        self.init()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def clear_scan_data(self) -> None:
        """Replace competitor rows on a fresh Stage 02 ingest."""
        conn = self.connect()
        conn.execute("DELETE FROM pricing_scenarios")
        conn.execute("DELETE FROM competitors")
        conn.commit()

    def upsert_competitor(self, payload: dict[str, Any], *, scraped_at: str | None = None) -> int:
        name = _text(payload.get("name"))
        if not name:
            raise ValueError("competitor name is required")
        when = scraped_at or _text(payload.get("scraped_at")) or utc_now()
        conn = self.connect()
        existing = conn.execute(
            "SELECT id FROM competitors WHERE name = ? COLLATE NOCASE",
            (name,),
        ).fetchone()
        values = (
            name,
            _text(payload.get("website_url")),
            _text(payload.get("segment_group")),
            _text(payload.get("executive_summary")),
            _text(payload.get("product_summary")),
            _text(payload.get("value_proposition")),
            _text(payload.get("estimated_market_cap")),
            _text(payload.get("estimated_revenue")),
            _optional_int(payload.get("employee_count")),
            _text(payload.get("funding")),
            _text(payload.get("target_customer")),
            1 if _truthy(payload.get("is_top_3_largest")) else 0,
            _optional_int(payload.get("size_rank")),
            _text(payload.get("source_url")),
            when,
        )
        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO competitors (
                    name, website_url, segment_group, executive_summary, product_summary,
                    value_proposition, estimated_market_cap, estimated_revenue, employee_count,
                    funding, target_customer, is_top_3_largest, size_rank, source_url, scraped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values,
            )
            conn.commit()
            return int(cur.lastrowid)
        competitor_id = int(existing["id"])
        conn.execute(
            """
            UPDATE competitors SET
                name = ?, website_url = ?, segment_group = ?, executive_summary = ?,
                product_summary = ?, value_proposition = ?, estimated_market_cap = ?,
                estimated_revenue = ?, employee_count = ?, funding = ?,
                target_customer = ?, is_top_3_largest = ?, size_rank = ?,
                source_url = ?, scraped_at = ?
            WHERE id = ?
            """,
            values + (competitor_id,),
        )
        conn.execute("DELETE FROM pricing_scenarios WHERE competitor_id = ?", (competitor_id,))
        conn.commit()
        return competitor_id

    def add_scenario(
        self,
        competitor_id: int,
        payload: dict[str, Any],
        *,
        scraped_at: str | None = None,
    ) -> int:
        scenario_type = _text(payload.get("scenario_type") or payload.get("type"))
        if scenario_type not in SCENARIO_TYPES:
            raise ValueError(f"unknown scenario_type: {scenario_type!r}")
        scenario_obj = payload.get("scenario")
        if not isinstance(scenario_obj, dict):
            scenario_obj = payload.get("scenario_json")
        if isinstance(scenario_obj, str):
            try:
                loaded = json.loads(scenario_obj)
            except json.JSONDecodeError:
                loaded = {}
            scenario_obj = loaded if isinstance(loaded, dict) else {}
        if not isinstance(scenario_obj, dict):
            scenario_obj = {
                key: payload[key]
                for key in payload
                if key
                not in {
                    "scenario_type",
                    "type",
                    "normalized_amount_usd",
                    "source_url",
                    "scraped_at",
                    "competitor_id",
                    "id",
                }
            }
        amount = payload.get("normalized_amount_usd")
        if amount is None:
            amount = comparable_amount_usd(scenario_type, scenario_obj, payload.get("currency"))
        when = scraped_at or _text(payload.get("scraped_at")) or utc_now()
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT INTO pricing_scenarios (
                competitor_id, scenario_type, label, normalized_amount_usd,
                billing_interval, currency, scenario_json, source_url, scraped_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                competitor_id,
                scenario_type,
                _text(payload.get("label") or scenario_obj.get("label")),
                _optional_float(amount),
                _optional_text(payload.get("billing_interval") or scenario_obj.get("billing_interval")),
                _text(payload.get("currency") or scenario_obj.get("currency") or "USD") or "USD",
                json.dumps(scenario_obj, ensure_ascii=True, sort_keys=True),
                _text(payload.get("source_url")),
                when,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)

    def ingest_pricing_data(self, payload: dict[str, Any], *, replace: bool = True) -> dict[str, int]:
        """Load a Stage 02 ``pricing_data`` object into the database."""
        if not isinstance(payload, dict):
            raise ValueError("pricing_data must be an object")
        competitors = payload.get("competitors")
        if not isinstance(competitors, list):
            raise ValueError("pricing_data.competitors must be a list")
        if replace:
            self.clear_scan_data()
        scraped_at = _text(payload.get("scraped_at")) or utc_now()
        competitor_count = 0
        scenario_count = 0
        for item in competitors:
            if not isinstance(item, dict):
                continue
            competitor_id = self.upsert_competitor(item, scraped_at=scraped_at)
            competitor_count += 1
            scenarios = item.get("pricing_scenarios") or item.get("scenarios") or []
            if isinstance(scenarios, dict):
                scenarios = _flatten_scenario_arrays(scenarios)
            if not isinstance(scenarios, list):
                continue
            for scenario in scenarios:
                if not isinstance(scenario, dict):
                    continue
                self.add_scenario(competitor_id, scenario, scraped_at=scraped_at)
                scenario_count += 1
        self.mark_top_three()
        return {"competitors": competitor_count, "scenarios": scenario_count}

    def mark_top_three(self) -> None:
        """Fill ``is_top_3_largest`` only when a real size signal is present."""
        conn = self.connect()
        scored = []
        for row in self.list_competitors():
            score = competitor_size_score(row)
            if score is None:
                continue
            scored.append((score, int(row["id"])))
        scored.sort(key=lambda item: (-item[0], item[1]))
        top_ids = {competitor_id for _score, competitor_id in scored[:3]}
        for row in conn.execute("SELECT id FROM competitors"):
            flag = 1 if int(row["id"]) in top_ids else 0
            conn.execute(
                "UPDATE competitors SET is_top_3_largest = ? WHERE id = ?",
                (flag, int(row["id"])),
            )
        conn.commit()

    def list_competitors(self) -> list[sqlite3.Row]:
        return list(self.connect().execute("SELECT * FROM competitors ORDER BY id ASC"))

    def list_scenarios(self, competitor_id: int | None = None) -> list[sqlite3.Row]:
        if competitor_id is None:
            return list(self.connect().execute("SELECT * FROM pricing_scenarios ORDER BY id ASC"))
        return list(
            self.connect().execute(
                "SELECT * FROM pricing_scenarios WHERE competitor_id = ? ORDER BY id ASC",
                (competitor_id,),
            )
        )

    def competitor_price_map(self, basis: str | None = None) -> dict[int, float]:
        """One comparable USD price per competitor for a single pricing basis."""
        prices: dict[int, float] = {}
        wanted_basis = basis or self.primary_basis()
        for row in self.list_scenarios():
            amount = row["normalized_amount_usd"]
            if amount is None:
                continue
            row_basis = scenario_basis(row["scenario_type"], row["billing_interval"])
            if wanted_basis and row_basis != wanted_basis:
                continue
            competitor_id = int(row["competitor_id"])
            value = float(amount)
            current = prices.get(competitor_id)
            if current is None or value < current:
                prices[competitor_id] = value
        return prices

    def primary_basis(self) -> str:
        counts = {basis: 0 for basis in PRICING_BASES}
        for row in self.list_scenarios():
            basis = scenario_basis(row["scenario_type"], row["billing_interval"])
            if basis in counts and row["normalized_amount_usd"] is not None:
                counts[basis] += 1
        ranked = sorted(PRICING_BASES, key=lambda basis: (-counts[basis], PRICING_BASES.index(basis)))
        return ranked[0] if counts[ranked[0]] else ""

    def compute_stats(
        self,
        competitor_ids: Iterable[int] | None = None,
        *,
        basis: str | None = None,
    ) -> PriceStats:
        competitors = self.list_competitors()
        if competitor_ids is not None:
            wanted = {int(item) for item in competitor_ids}
            competitors = [row for row in competitors if int(row["id"]) in wanted]
        prices = self.competitor_price_map(basis)
        values = [prices[int(row["id"])] for row in competitors if int(row["id"]) in prices]
        return stats_from_values(len(competitors), values)

    def stats_by_basis(self, competitor_ids: Iterable[int] | None = None) -> dict[str, PriceStats]:
        found: dict[str, PriceStats] = {}
        for basis in PRICING_BASES:
            stats = self.compute_stats(competitor_ids, basis=basis)
            if stats.priced_count:
                found[basis] = stats
        return found

    def stats_by_segment(self, basis: str | None = None) -> dict[str, PriceStats]:
        grouped: dict[str, list[int]] = {}
        for row in self.list_competitors():
            name = _text(row["segment_group"]) or "ungrouped"
            grouped.setdefault(name, []).append(int(row["id"]))
        return {name: self.compute_stats(ids, basis=basis) for name, ids in grouped.items()}

    def should_split_by_segment(self, basis: str | None = None) -> tuple[bool, dict[str, Any]]:
        """Return whether segment groups have a meaningfully tighter price spread."""
        wanted_basis = basis or self.primary_basis()
        overall = self.compute_stats(basis=wanted_basis)
        by_segment = self.stats_by_segment(wanted_basis)
        usable = {
            name: stats
            for name, stats in by_segment.items()
            if name != "ungrouped" and stats.priced_count >= MIN_PRICED_PER_GROUP
        }
        detail: dict[str, Any] = {
            "overall_cv": overall.cv,
            "overall_iqr": overall.iqr,
            "usable_groups": sorted(usable),
            "reason": "",
        }
        if len(usable) < MIN_GROUPS_FOR_SPLIT:
            detail["reason"] = "need at least two segment groups with two priced competitors each"
            return False, detail
        weighted_cv = _weighted_metric(usable, "cv")
        weighted_iqr = _weighted_metric(usable, "iqr")
        detail["within_group_cv"] = weighted_cv
        detail["within_group_iqr"] = weighted_iqr
        cv_tighter = (
            overall.cv is not None
            and weighted_cv is not None
            and overall.cv > 0
            and weighted_cv <= overall.cv * TIGHTNESS_RATIO
        )
        iqr_tighter = (
            overall.iqr is not None
            and weighted_iqr is not None
            and overall.iqr > 0
            and weighted_iqr <= overall.iqr * TIGHTNESS_RATIO
        )
        # Prefer coefficient of variation. Use IQR only when CV cannot be compared.
        if overall.cv is not None and overall.cv > 0 and weighted_cv is not None:
            if cv_tighter:
                detail["reason"] = "within-group price spread is tighter than the combined pool"
                return True, detail
            detail["reason"] = "segment groups are not tighter than the combined pool"
            return False, detail
        if iqr_tighter:
            detail["reason"] = "within-group price spread is tighter than the combined pool"
            return True, detail
        detail["reason"] = "segment groups are not tighter than the combined pool"
        return False, detail

    def select_featured_competitors(
        self,
        competitor_ids: Iterable[int] | None = None,
        *,
        limit: int = 5,
    ) -> list[FeaturedCompetitor]:
        """Pick the 3 largest companies plus the high-price and low-price names."""
        competitors = self.list_competitors()
        if competitor_ids is not None:
            wanted = {int(item) for item in competitor_ids}
            competitors = [row for row in competitors if int(row["id"]) in wanted]
        prices = self.competitor_price_map()
        by_id = {int(row["id"]): row for row in competitors}

        scored = []
        for row in competitors:
            score = competitor_size_score(row)
            if score is None:
                continue
            scored.append((score, int(row["id"])))
        scored.sort(key=lambda item: (-item[0], item[1]))
        largest_ids = [competitor_id for _score, competitor_id in scored[:3]]

        priced = [(cid, prices[cid]) for cid in by_id if cid in prices]
        priced_sorted = sorted(priced, key=lambda item: (item[1], item[0]))
        high_id = priced_sorted[-1][0] if priced_sorted else None
        low_id = priced_sorted[0][0] if priced_sorted else None

        ordered: list[tuple[int, str]] = []
        seen: set[int] = set()

        def add(competitor_id: int | None, reason: str) -> None:
            if competitor_id is None or competitor_id not in by_id:
                return
            if competitor_id in seen:
                for index, (existing_id, existing_reason) in enumerate(ordered):
                    if existing_id == competitor_id and reason not in existing_reason:
                        ordered[index] = (existing_id, f"{existing_reason}, {reason}")
                return
            seen.add(competitor_id)
            ordered.append((competitor_id, reason))

        for competitor_id in largest_ids:
            add(competitor_id, "largest company")
        add(high_id, "highest price")
        add(low_id, "lowest price")
        if not largest_ids:
            for competitor_id, _price in reversed(priced_sorted):
                add(competitor_id, "highest price")
                if len(ordered) >= limit:
                    break
            for competitor_id, _price in priced_sorted:
                add(competitor_id, "lowest price")
                if len(ordered) >= limit:
                    break

        featured: list[FeaturedCompetitor] = []
        for competitor_id, reason in ordered[:limit]:
            row = by_id[competitor_id]
            featured.append(
                FeaturedCompetitor(
                    competitor_id=competitor_id,
                    name=_text(row["name"]),
                    reasons=[part.strip() for part in reason.split(",") if part.strip()],
                    price_usd=prices.get(competitor_id),
                    price_basis=self.primary_basis(),
                    executive_summary=_text(row["executive_summary"]),
                    product_summary=_text(row["product_summary"]),
                    value_proposition=_text(row["value_proposition"]),
                    estimated_market_cap=_text(row["estimated_market_cap"]),
                    target_customer=_text(row["target_customer"]),
                    website_url=_text(row["website_url"]),
                    segment_group=_text(row["segment_group"]),
                    size_rank=_optional_int(row["size_rank"]),
                )
            )
        return featured

    def analyze(self) -> CompetitiveAnalysis:
        primary = self.primary_basis()
        stats_by_basis = self.stats_by_basis()
        stats = stats_by_basis.get(primary) or self.compute_stats(basis=primary)
        featured = self.select_featured_competitors()
        segmented, tightness = self.should_split_by_segment(primary)
        size_unknown = not any(competitor_size_score(row) is not None for row in self.list_competitors())
        segments: list[SegmentAnalysis] = []
        if segmented:
            grouped: dict[str, list[int]] = {}
            for row in self.list_competitors():
                name = _text(row["segment_group"]) or "ungrouped"
                grouped.setdefault(name, []).append(int(row["id"]))
            for name in sorted(grouped):
                ids = grouped[name]
                segments.append(
                    SegmentAnalysis(
                        name=name,
                        stats=self.compute_stats(ids, basis=primary),
                        featured=self.select_featured_competitors(ids),
                    )
                )
        return CompetitiveAnalysis(
            stats=stats,
            featured=featured,
            segmented=segmented,
            segments=segments,
            tightness=tightness,
            stats_by_basis=stats_by_basis,
            size_unknown=size_unknown,
            primary_basis=primary,
        )

    def record_analysis_run(self, analysis: CompetitiveAnalysis | None = None) -> int:
        snapshot = analysis or self.analyze()
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT INTO analysis_runs (run_at, total_competitors, segmented, summary_json)
            VALUES (?, ?, ?, ?)
            """,
            (
                utc_now(),
                snapshot.stats.count,
                1 if snapshot.segmented else 0,
                json.dumps(snapshot.as_dict(), ensure_ascii=True, sort_keys=True),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)

    def render_markdown_report(self, analysis: CompetitiveAnalysis | None = None) -> str:
        snapshot = analysis or self.analyze()
        lines = [
            "## Competitive pricing analysis",
            "",
            f"Competitors analyzed (N): {snapshot.stats.count}",
            "",
            "Price distributions are split by pricing basis. One-time project prices "
            "are never mixed with recurring monthly prices.",
            "",
        ]
        if snapshot.stats_by_basis:
            for basis, stats in snapshot.stats_by_basis.items():
                lines.extend(
                    [
                        f"### {BASIS_LABELS.get(basis, basis)}",
                        "",
                        f"Competitors with a comparable {BASIS_LABELS.get(basis, basis).lower()} (N): {stats.priced_count}",
                        "",
                        _stats_table(stats),
                        "",
                    ]
                )
        else:
            lines.extend(["No comparable prices were available.", ""])
        if snapshot.size_unknown:
            lines.extend(
                [
                    "Company size is unknown for this scan. No competitor is labeled largest.",
                    "Featured slots are filled with high-price and low-price competitors.",
                    "",
                ]
            )
        if snapshot.segmented:
            lines.extend(
                [
                    "Segment groups have a tighter price spread than the combined pool, "
                    "so the report splits them.",
                    "",
                ]
            )
            for segment in snapshot.segments:
                lines.extend(
                    [
                        f"### Segment: {segment.name}",
                        "",
                        f"Competitors in this segment (N): {segment.stats.count}",
                        "",
                        _stats_table(segment.stats),
                        "",
                        "Featured competitors in this segment:",
                        "",
                    ]
                )
                lines.extend(_featured_blocks(segment.featured))
        else:
            lines.extend(["Featured competitors:", ""])
            lines.extend(_featured_blocks(snapshot.featured))
        return "\n".join(lines).rstrip() + "\n"


def scenario_basis(scenario_type: Any, billing_interval: Any = None) -> str:
    kind = _text(scenario_type)
    interval = _text(billing_interval)
    if kind == "one_time":
        return "one_time"
    if kind in {"recurring", "freemium_or_trial"}:
        return "recurring_monthly"
    if kind == "tiered":
        return "recurring_monthly" if interval else "one_time"
    if kind in {"usage_based", "hybrid", "custom_quote"}:
        return kind
    return ""


def competitor_size_score(row: Any) -> float | None:
    """Return a larger-is-bigger score, or None when size is unknown."""
    rank = _optional_int(_row_get(row, "size_rank"))
    if rank is not None and rank > 0:
        return 1_000_000.0 - float(rank)
    for key in ("estimated_market_cap", "estimated_revenue", "funding"):
        parsed = parse_size_number(_row_get(row, key))
        if parsed is not None:
            return parsed
    employees = _optional_int(_row_get(row, "employee_count"))
    if employees is not None and employees > 0:
        return float(employees)
    return None


def parse_size_number(value: Any) -> float | None:
    text = _text(value)
    if not text:
        return None
    lowered = text.casefold()
    if lowered in {"unknown", "n/a", "na", "none", "not recorded", "private"}:
        return None
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(trillion|billion|million|thousand|tn|bn|mn|m|b|k)?", lowered)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or ""
    multipliers = {
        "trillion": 1_000_000_000_000,
        "tn": 1_000_000_000_000,
        "billion": 1_000_000_000,
        "bn": 1_000_000_000,
        "b": 1_000_000_000,
        "million": 1_000_000,
        "mn": 1_000_000,
        "m": 1_000_000,
        "thousand": 1_000,
        "k": 1_000,
    }
    return number * multipliers.get(unit, 1.0)


def stats_from_values(count: int, values: list[float]) -> PriceStats:
    if not values:
        return PriceStats(count=count, priced_count=0, low=None, high=None, mean=None, median=None)
    ordered = sorted(values)
    mean = statistics.fmean(ordered)
    median = statistics.median(ordered)
    stdev = statistics.stdev(ordered) if len(ordered) >= 2 else 0.0
    iqr = _iqr(ordered)
    cv = (stdev / mean) if mean else None
    return PriceStats(
        count=count,
        priced_count=len(ordered),
        low=ordered[0],
        high=ordered[-1],
        mean=mean,
        median=median,
        stdev=stdev,
        iqr=iqr,
        cv=cv,
    )


def comparable_amount_usd(scenario_type: str, scenario: dict[str, Any], currency: Any = None) -> float | None:
    """Pick one comparable USD number from a structured scenario.

    Non-USD currencies are left as-is only when the caller already stored
    ``normalized_amount_usd``. This helper does not convert live FX rates.
    """
    code = _text(currency or scenario.get("currency") or "USD").upper() or "USD"
    raw: float | None
    if scenario_type == "one_time":
        raw = _optional_float(scenario.get("amount"))
    elif scenario_type == "recurring":
        raw = _monthly_amount(scenario.get("amount"), scenario.get("billing_interval"))
    elif scenario_type == "tiered":
        raw = _tiered_entry_price(scenario)
    elif scenario_type == "usage_based":
        base = _optional_float(scenario.get("base_fee")) or 0.0
        rate = _optional_float(scenario.get("rate_per_unit")) or 0.0
        included = _optional_float(scenario.get("included_units")) or 0.0
        raw = base + (rate * included if included else rate)
    elif scenario_type == "hybrid":
        monthly = _monthly_amount(scenario.get("recurring_amount"), scenario.get("billing_interval")) or 0.0
        upfront = _optional_float(scenario.get("upfront_amount")) or 0.0
        raw = monthly + (upfront / 12.0)
    elif scenario_type == "freemium_or_trial":
        raw = _monthly_amount(scenario.get("converts_to_amount"), scenario.get("billing_interval"))
    elif scenario_type == "custom_quote":
        raw = _optional_float(scenario.get("starting_at"))
    else:
        raw = _optional_float(scenario.get("amount") or scenario.get("normalized_amount_usd"))
    if raw is None:
        return None
    if code != "USD":
        return None
    return raw


def parse_pricing_data_block(text: str) -> dict[str, Any] | None:
    """Read an optional fenced ``pricing_data`` JSON block from a stage write-up.

    Missing or invalid blocks return None so Stage 02 can still succeed.
    """
    if not text:
        return None
    markers = ("```json pricing_data", "```pricing_data", "```json")
    lowered = text
    for marker in markers:
        start = lowered.find(marker)
        if start == -1:
            continue
        body_start = start + len(marker)
        end = lowered.find("```", body_start)
        if end == -1:
            continue
        blob = lowered[body_start:end].strip()
        if marker == "```json" and "pricing_data" not in blob[:80] and '"competitors"' not in blob:
            continue
        try:
            loaded = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(loaded, dict) and isinstance(loaded.get("competitors"), list):
            return loaded
        if isinstance(loaded, dict) and isinstance(loaded.get("pricing_data"), dict):
            nested = loaded["pricing_data"]
            if isinstance(nested.get("competitors"), list):
                return nested
    return None


def default_pricing_db_path(repo: str | Path) -> Path:
    return Path(repo) / "data" / "pricing.db"


def _flatten_scenario_arrays(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for scenario_type in SCENARIO_TYPES:
        items = payload.get(scenario_type)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict):
                row = dict(item)
                row["scenario_type"] = scenario_type
                row["scenario"] = item
                rows.append(row)
    return rows


def _stats_table(stats: PriceStats) -> str:
    return "\n".join(
        [
            "| Metric | Value |",
            "| :--- | :--- |",
            f"| N | {stats.count} |",
            f"| Low | {_money(stats.low)} |",
            f"| High | {_money(stats.high)} |",
            f"| Mean | {_money(stats.mean)} |",
            f"| Median | {_money(stats.median)} |",
        ]
    )


def _featured_blocks(featured: list[FeaturedCompetitor]) -> list[str]:
    if not featured:
        return ["No featured competitors were available.", ""]
    lines: list[str] = []
    for item in featured:
        reasons = ", ".join(item.reasons) if item.reasons else "featured"
        lines.extend(
            [
                f"#### {item.name}",
                "",
                f"- Why featured: {reasons}",
                f"- Comparable price: {_money(item.price_usd)}"
                + (f" ({BASIS_LABELS.get(item.price_basis, item.price_basis)})" if item.price_basis else ""),
                f"- Company: {item.executive_summary or 'Not recorded.'}",
                f"- Product: {item.product_summary or 'Not recorded.'}",
                f"- Value proposition: {item.value_proposition or 'Not recorded.'}",
                f"- Estimated market cap: {item.estimated_market_cap or 'Not recorded.'}",
                f"- Target customer: {item.target_customer or 'Not recorded.'}",
                "",
            ]
        )
    return lines


def _money(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"${value:,.2f}"


def _iqr(ordered: list[float]) -> float | None:
    if len(ordered) < 2:
        return 0.0 if ordered else None
    q1 = _percentile(ordered, 25)
    q3 = _percentile(ordered, 75)
    return q3 - q1


def _percentile(ordered: list[float], pct: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def _weighted_metric(groups: dict[str, PriceStats], field_name: str) -> float | None:
    total = 0.0
    weight = 0
    for stats in groups.values():
        value = getattr(stats, field_name)
        if value is None or stats.priced_count <= 0:
            continue
        total += float(value) * stats.priced_count
        weight += stats.priced_count
    if weight <= 0:
        return None
    return total / weight


def _monthly_amount(amount: Any, interval: Any) -> float | None:
    value = _optional_float(amount)
    if value is None:
        return None
    name = _text(interval).lower()
    if name in {"", "month", "monthly"}:
        return value
    if name in {"year", "yearly", "annual"}:
        return value / 12.0
    if name in {"week", "weekly"}:
        return value * 52.0 / 12.0
    if name in {"day", "daily"}:
        return value * 365.0 / 12.0
    return value


def _tiered_entry_price(scenario: dict[str, Any]) -> float | None:
    tiers = scenario.get("tiers")
    if not isinstance(tiers, list) or not tiers:
        return None
    first = tiers[0] if isinstance(tiers[0], dict) else None
    if first is None:
        return None
    flat = _optional_float(first.get("flat_amount")) or 0.0
    unit = _optional_float(first.get("unit_amount")) or 0.0
    qty = _optional_float(first.get("min_qty")) or 1.0
    amount = flat + (unit * qty)
    interval = scenario.get("billing_interval")
    if interval:
        return _monthly_amount(amount, interval)
    return amount


def _row_get(row: Any, key: str) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _optional_text(value: Any) -> str | None:
    text = _text(value)
    return text or None


def _optional_float(value: Any) -> float | None:
    if value is None or value is False:
        return None
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False
