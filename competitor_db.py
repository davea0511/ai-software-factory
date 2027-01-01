"""Per-product competitor database.

Each product repo stores competitors, prices, features, and value-chain players
in ``data/competitor.db``. This module creates the SQLite tables, ingests
structured scan data, computes price stats, and renders the Stage 02 report.

The analytics helpers are plain Python. They do not call Gemini or the network.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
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

COMPETITOR_TIERS = ("large_well_known", "smaller", "unclassified")
FEATURE_COVERAGE = ("full", "partial", "none", "unknown")
DEFAULT_LARGE_CAP = 20
DEFAULT_SMALL_CAP = 20
DEFAULT_NOTEWORTHY_PCT = 30.0
DEFAULT_WIDESPREAD_PCT = 80.0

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
    scraped_at TEXT NOT NULL,
    scan_id INTEGER,
    region TEXT NOT NULL DEFAULT '',
    size_basis TEXT NOT NULL DEFAULT '',
    competitor_type TEXT NOT NULL DEFAULT 'unknown',
    competitor_tier TEXT NOT NULL DEFAULT 'unclassified',
    tier_basis TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown'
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
    scan_id INTEGER,
    scenario_id TEXT NOT NULL DEFAULT '',
    price_basis TEXT NOT NULL DEFAULT '',
    fx_rate_to_usd REAL,
    fx_rate_date TEXT,
    is_estimated INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (competitor_id) REFERENCES competitors(id)
);

CREATE TABLE IF NOT EXISTS analysis_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    total_competitors INTEGER NOT NULL,
    segmented INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}',
    scan_id INTEGER
);

CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_at TEXT NOT NULL,
    stage_run_number INTEGER,
    model_run_id TEXT,
    competitor_count INTEGER NOT NULL DEFAULT 0,
    scenario_count INTEGER NOT NULL DEFAULT 0,
    large_competitor_count INTEGER NOT NULL DEFAULT 0,
    smaller_competitor_count INTEGER NOT NULL DEFAULT 0,
    unclassified_competitor_count INTEGER NOT NULL DEFAULT 0,
    large_cap_reached INTEGER NOT NULL DEFAULT 0,
    smaller_cap_reached INTEGER NOT NULL DEFAULT 0,
    dropped_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS features (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER,
    feature_key TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    weight REAL,
    competitors_with_feature INTEGER NOT NULL DEFAULT 0,
    competitors_assessed INTEGER NOT NULL DEFAULT 0,
    prevalence_pct REAL,
    prevalence_large_pct REAL,
    prevalence_smaller_pct REAL,
    noteworthy INTEGER NOT NULL DEFAULT 0,
    commonality_class TEXT NOT NULL DEFAULT 'white_space',
    trend_note TEXT NOT NULL DEFAULT '',
    trend TEXT NOT NULL DEFAULT '',
    trend_evidence TEXT NOT NULL DEFAULT '',
    trend_source TEXT NOT NULL DEFAULT '',
    trend_checked_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS plan_features (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER,
    scenario_id TEXT NOT NULL DEFAULT '',
    feature_id INTEGER NOT NULL,
    coverage TEXT NOT NULL DEFAULT 'unknown',
    note TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT 'competitor',
    competitor_id INTEGER
);

CREATE TABLE IF NOT EXISTS value_chain_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id INTEGER,
    step_id TEXT NOT NULL,
    step_order INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    players_json TEXT NOT NULL DEFAULT '[]',
    mapped_at TEXT,
    run_number INTEGER
);

CREATE TABLE IF NOT EXISTS ecosystem_players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    role_in_chain TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT 'other',
    partner_type TEXT,
    controls_budget INTEGER NOT NULL DEFAULT 0,
    controls_customer_relationship INTEGER NOT NULL DEFAULT 0,
    switching_power TEXT NOT NULL DEFAULT 'unknown',
    is_control_point INTEGER NOT NULL DEFAULT 0,
    relationship_intent TEXT NOT NULL DEFAULT 'neutral',
    rationale TEXT NOT NULL DEFAULT '',
    competitor_id INTEGER,
    source_url TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown'
);

CREATE TABLE IF NOT EXISTS value_chain_players (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    player_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    classification TEXT NOT NULL DEFAULT 'other',
    trend TEXT NOT NULL DEFAULT 'Unknown',
    evidence TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown',
    recorded_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS market_factors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    factor_id TEXT NOT NULL DEFAULT '',
    section TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    trend TEXT NOT NULL DEFAULT 'Unknown',
    evidence TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown',
    impact TEXT NOT NULL DEFAULT '',
    mitigation TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS differentiators (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    differentiator_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT 'other',
    source TEXT NOT NULL DEFAULT '',
    impact_rating TEXT NOT NULL DEFAULT '',
    recommendation TEXT NOT NULL DEFAULT '',
    trend_check TEXT NOT NULL DEFAULT '',
    recorded_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS differentiator_assumptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assumption_id TEXT NOT NULL DEFAULT '',
    differentiator_id TEXT NOT NULL DEFAULT '',
    statement TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT 'unknown',
    evidence TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'unknown',
    test_plan TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS differentiator_analogs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    analog_id TEXT NOT NULL DEFAULT '',
    differentiator_id TEXT NOT NULL DEFAULT '',
    case_name TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT '',
    lesson TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mvp_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mvp_id TEXT NOT NULL DEFAULT '',
    differentiator_id TEXT NOT NULL DEFAULT '',
    assumption_id TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT '',
    success_metric TEXT NOT NULL DEFAULT '',
    time_estimate TEXT NOT NULL DEFAULT '',
    cost_estimate TEXT NOT NULL DEFAULT '',
    ecosystem TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'proposed'
);

CREATE TABLE IF NOT EXISTS exclusion_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exclusion_id TEXT NOT NULL,
    what_we_will_not_provide TEXT NOT NULL DEFAULT '',
    because TEXT NOT NULL DEFAULT '',
    protects_player_id TEXT,
    stage TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    decided_at TEXT,
    decision_id TEXT,
    status TEXT NOT NULL DEFAULT 'proposed'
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
    """SQLite helper for one product ``data/competitor.db`` file."""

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
        self._ensure_columns()
        self._backfill_legacy_scan()
        conn.commit()

    def _table_columns(self, table: str) -> set[str]:
        return {str(row[1]) for row in self.connect().execute(f"PRAGMA table_info({table})")}

    def _ensure_columns(self) -> None:
        """Add columns introduced after the first competitor database release. Never drops data."""
        additions = {
            "competitors": {
                "estimated_revenue": "TEXT NOT NULL DEFAULT ''",
                "employee_count": "INTEGER",
                "funding": "TEXT NOT NULL DEFAULT ''",
                "scan_id": "INTEGER",
                "region": "TEXT NOT NULL DEFAULT ''",
                "size_basis": "TEXT NOT NULL DEFAULT ''",
                "competitor_type": "TEXT NOT NULL DEFAULT 'unknown'",
                "competitor_tier": "TEXT NOT NULL DEFAULT 'unclassified'",
                "tier_basis": "TEXT NOT NULL DEFAULT ''",
                "confidence": "TEXT NOT NULL DEFAULT 'unknown'",
            },
            "pricing_scenarios": {
                "scan_id": "INTEGER",
                "scenario_id": "TEXT NOT NULL DEFAULT ''",
                "price_basis": "TEXT NOT NULL DEFAULT ''",
                "fx_rate_to_usd": "REAL",
                "fx_rate_date": "TEXT",
                "is_estimated": "INTEGER NOT NULL DEFAULT 0",
            },
            "analysis_runs": {
                "scan_id": "INTEGER",
            },
            "features": {
                "noteworthy": "INTEGER NOT NULL DEFAULT 0",
                "trend_note": "TEXT NOT NULL DEFAULT ''",
                "trend": "TEXT NOT NULL DEFAULT ''",
                "trend_evidence": "TEXT NOT NULL DEFAULT ''",
                "trend_source": "TEXT NOT NULL DEFAULT ''",
                "trend_checked_at": "TEXT NOT NULL DEFAULT ''",
            },
        }
        conn = self.connect()
        for table, extras in additions.items():
            existing = self._table_columns(table)
            if not existing:
                continue
            for name, decl in extras.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        feature_cols = self._table_columns("features")
        if "requisite" in feature_cols and "noteworthy" in feature_cols:
            conn.execute(
                "UPDATE features SET noteworthy = requisite WHERE noteworthy = 0 AND requisite = 1"
            )
        conn.execute(
            "UPDATE features SET commonality_class = 'widespread' WHERE commonality_class = 'table_stakes'"
        )
        conn.execute(
            "UPDATE features SET commonality_class = 'noteworthy' WHERE commonality_class = 'requisite'"
        )

    def _backfill_legacy_scan(self) -> None:
        """Give pre-1.2 rows a scan id so later scans can keep history."""
        conn = self.connect()
        orphan = conn.execute(
            "SELECT COUNT(*) AS n FROM competitors WHERE scan_id IS NULL"
        ).fetchone()
        if not orphan or int(orphan["n"]) == 0:
            return
        scans = conn.execute("SELECT COUNT(*) AS n FROM scan_runs").fetchone()
        if scans and int(scans["n"]) == 0:
            conn.execute(
                """
                INSERT INTO scan_runs (run_at, competitor_count, scenario_count)
                VALUES (?, ?, ?)
                """,
                (
                    utc_now(),
                    int(conn.execute("SELECT COUNT(*) FROM competitors").fetchone()[0]),
                    int(conn.execute("SELECT COUNT(*) FROM pricing_scenarios").fetchone()[0]),
                ),
            )
        scan_id = conn.execute("SELECT MIN(id) FROM scan_runs").fetchone()[0]
        if scan_id is None:
            return
        conn.execute("UPDATE competitors SET scan_id = ? WHERE scan_id IS NULL", (scan_id,))
        conn.execute("UPDATE pricing_scenarios SET scan_id = ? WHERE scan_id IS NULL", (scan_id,))
        conn.execute("UPDATE analysis_runs SET scan_id = ? WHERE scan_id IS NULL", (scan_id,))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> PricingDatabase:
        self.init()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def latest_scan_id(self) -> int | None:
        row = self.connect().execute("SELECT MAX(id) AS id FROM scan_runs").fetchone()
        if row is None or row["id"] is None:
            return None
        return int(row["id"])

    def clear_scan_data(self) -> None:
        """Kept for callers that still ask to replace. History is preserved.

        A new ingest opens a new scan instead of deleting earlier competitor rows.
        """
        return

    def upsert_competitor(self, payload: dict[str, Any], *, scraped_at: str | None = None) -> int:
        name = _text(payload.get("name"))
        if not name:
            raise ValueError("competitor name is required")
        when = scraped_at or _text(payload.get("scraped_at")) or utc_now()
        conn = self.connect()
        scan_id = _optional_int(payload.get("scan_id"))
        tier, tier_basis = classify_competitor_tier(payload)
        size_basis = _text(payload.get("size_basis")) or infer_size_basis(payload)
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
            0,
            _optional_int(payload.get("size_rank")),
            _text(payload.get("source_url")),
            when,
            scan_id,
            _text(payload.get("region")),
            size_basis,
            _competitor_type(payload.get("competitor_type")),
            tier,
            _text(payload.get("tier_basis")) or tier_basis,
            _level3(payload.get("confidence")),
        )
        cur = conn.execute(
            """
            INSERT INTO competitors (
                name, website_url, segment_group, executive_summary, product_summary,
                value_proposition, estimated_market_cap, estimated_revenue, employee_count,
                funding, target_customer, is_top_3_largest, size_rank, source_url, scraped_at,
                scan_id, region, size_basis, competitor_type, competitor_tier, tier_basis, confidence
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            values,
        )
        conn.commit()
        return int(cur.lastrowid)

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
        currency = _text(payload.get("currency") or scenario_obj.get("currency") or "USD") or "USD"
        fx_rate = _optional_float(payload.get("fx_rate_to_usd") or scenario_obj.get("fx_rate_to_usd"))
        amount = payload.get("normalized_amount_usd")
        if amount is None:
            amount = comparable_amount_usd(
                scenario_type,
                scenario_obj,
                currency,
                fx_rate_to_usd=fx_rate,
            )
        when = scraped_at or _text(payload.get("scraped_at")) or utc_now()
        interval = _optional_text(payload.get("billing_interval") or scenario_obj.get("billing_interval"))
        scan_id = _optional_int(payload.get("scan_id"))
        if scan_id is None:
            row = self.connect().execute(
                "SELECT scan_id FROM competitors WHERE id = ?",
                (competitor_id,),
            ).fetchone()
            scan_id = _optional_int(row["scan_id"]) if row is not None else None
        scenario_id = _text(payload.get("scenario_id") or scenario_obj.get("scenario_id"))
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT INTO pricing_scenarios (
                competitor_id, scenario_type, label, normalized_amount_usd,
                billing_interval, currency, scenario_json, source_url, scraped_at,
                scan_id, scenario_id, price_basis, fx_rate_to_usd, fx_rate_date, is_estimated
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                competitor_id,
                scenario_type,
                _text(payload.get("label") or scenario_obj.get("label")),
                _optional_float(amount),
                interval,
                currency,
                json.dumps(scenario_obj, ensure_ascii=True, sort_keys=True),
                _text(payload.get("source_url") or scenario_obj.get("source_url")),
                when,
                scan_id,
                scenario_id,
                scenario_basis(scenario_type, interval),
                fx_rate,
                _optional_text(payload.get("fx_rate_date") or scenario_obj.get("fx_rate_date")),
                1 if _truthy(payload.get("is_estimated") or scenario_obj.get("is_estimated")) else 0,
            ),
        )
        conn.commit()
        new_id = int(cur.lastrowid)
        if not scenario_id:
            scenario_id = f"price-{new_id:04d}"
            conn.execute(
                "UPDATE pricing_scenarios SET scenario_id = ? WHERE id = ?",
                (scenario_id, new_id),
            )
            conn.commit()
        return new_id

    def ingest_pricing_data(
        self,
        payload: dict[str, Any],
        *,
        replace: bool = True,
        stage_run_number: int | None = None,
        model_run_id: str | None = None,
    ) -> dict[str, int]:
        """Load a Stage 02 ``pricing_data`` object as a new scan. Earlier scans stay."""
        del replace  # History is kept. The flag remains so older callers still work.
        if not isinstance(payload, dict):
            raise ValueError("pricing_data must be an object")
        competitors = payload.get("competitors")
        if not isinstance(competitors, list):
            raise ValueError("pricing_data.competitors must be a list")
        scraped_at = _text(payload.get("scraped_at")) or utc_now()
        kept, dropped = apply_competitor_caps(competitors)
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT INTO scan_runs (run_at, stage_run_number, model_run_id, dropped_count)
            VALUES (?, ?, ?, ?)
            """,
            (scraped_at, stage_run_number, model_run_id, dropped),
        )
        scan_id = int(cur.lastrowid)
        conn.commit()
        competitor_count = 0
        scenario_count = 0
        id_by_name: dict[str, int] = {}
        for item in kept:
            row = dict(item)
            row["scan_id"] = scan_id
            competitor_id = self.upsert_competitor(row, scraped_at=scraped_at)
            id_by_name[_text(row.get("name")).casefold()] = competitor_id
            competitor_count += 1
            scenarios = row.get("pricing_scenarios") or row.get("scenarios") or []
            if isinstance(scenarios, dict):
                scenarios = _flatten_scenario_arrays(scenarios)
            if not isinstance(scenarios, list):
                continue
            for scenario in scenarios:
                if not isinstance(scenario, dict):
                    continue
                scenario_row = dict(scenario)
                scenario_row["scan_id"] = scan_id
                self.add_scenario(competitor_id, scenario_row, scraped_at=scraped_at)
                scenario_count += 1
        self._store_feature_matrix(payload, scan_id, id_by_name)
        self._store_value_chain(payload, scan_id)
        self.compute_feature_prevalence(scan_id)
        counts = self.tier_counts(scan_id)
        large_cap, small_cap = competitor_caps()
        conn.execute(
            """
            UPDATE scan_runs SET
                competitor_count = ?, scenario_count = ?,
                large_competitor_count = ?, smaller_competitor_count = ?,
                unclassified_competitor_count = ?,
                large_cap_reached = ?, smaller_cap_reached = ?
            WHERE id = ?
            """,
            (
                competitor_count,
                scenario_count,
                counts["large_well_known"],
                counts["smaller"],
                counts["unclassified"],
                1 if counts["large_well_known"] >= large_cap else 0,
                1 if counts["smaller"] >= small_cap else 0,
                scan_id,
            ),
        )
        conn.commit()
        return {
            "competitors": competitor_count,
            "scenarios": scenario_count,
            "scan_id": scan_id,
            "dropped": dropped,
            "large_well_known": counts["large_well_known"],
            "smaller": counts["smaller"],
            "unclassified": counts["unclassified"],
        }

    def mark_top_three(self) -> None:
        """Top-three is derived from size_rank. Kept so older callers do not break."""
        return

    def tier_counts(self, scan_id: int | None = None) -> dict[str, int]:
        counts = {tier: 0 for tier in COMPETITOR_TIERS}
        for row in self.list_competitors(scan_id):
            tier = _text(row["competitor_tier"]) or "unclassified"
            if tier not in counts:
                tier = "unclassified"
            counts[tier] += 1
        return counts

    def list_competitors(self, scan_id: int | None = None) -> list[sqlite3.Row]:
        wanted = self.latest_scan_id() if scan_id is None else scan_id
        if wanted is None:
            return list(self.connect().execute("SELECT * FROM competitors ORDER BY id ASC"))
        return list(
            self.connect().execute(
                "SELECT * FROM competitors WHERE scan_id = ? ORDER BY id ASC",
                (wanted,),
            )
        )

    def list_scenarios(self, competitor_id: int | None = None) -> list[sqlite3.Row]:
        scan_id = self.latest_scan_id()
        if competitor_id is None:
            if scan_id is None:
                return list(self.connect().execute("SELECT * FROM pricing_scenarios ORDER BY id ASC"))
            return list(
                self.connect().execute(
                    "SELECT * FROM pricing_scenarios WHERE scan_id = ? ORDER BY id ASC",
                    (scan_id,),
                )
            )
        return list(
            self.connect().execute(
                "SELECT * FROM pricing_scenarios WHERE competitor_id = ? ORDER BY id ASC",
                (competitor_id,),
            )
        )

    def list_features(self, scan_id: int | None = None) -> list[sqlite3.Row]:
        wanted = self.latest_scan_id() if scan_id is None else scan_id
        if wanted is None:
            return list(self.connect().execute("SELECT * FROM features ORDER BY id ASC"))
        return list(
            self.connect().execute(
                "SELECT * FROM features WHERE scan_id = ? ORDER BY id ASC",
                (wanted,),
            )
        )

    def store_landscape(self, payload: dict[str, Any]) -> None:
        """Replace the latest landscape rows. Earlier competitor scans stay."""
        conn = self.connect()
        conn.execute("DELETE FROM market_factors")
        conn.execute("DELETE FROM value_chain_players")
        conn.execute("DELETE FROM ecosystem_players WHERE player_id LIKE 'land-%'")
        when = utc_now()
        players = payload.get("players") if isinstance(payload.get("players"), list) else []
        for index, item in enumerate(players, start=1):
            if not isinstance(item, dict):
                continue
            player_id = _text(item.get("player_id")) or f"land-{index:04d}"
            classification = _classification(item.get("classification") or item.get("role"))
            conn.execute(
                """
                INSERT INTO value_chain_players (
                    player_id, name, role, classification, trend, evidence,
                    source_url, confidence, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    player_id,
                    _text(item.get("name")),
                    _text(item.get("role")),
                    classification,
                    _text(item.get("trend")) or "Unknown",
                    _text(item.get("evidence")),
                    _text(item.get("source_url")),
                    _level3(item.get("confidence")),
                    when,
                ),
            )
            conn.execute(
                """
                INSERT INTO ecosystem_players (
                    player_id, name, role_in_chain, classification, partner_type,
                    controls_budget, controls_customer_relationship, switching_power,
                    is_control_point, relationship_intent, rationale, competitor_id,
                    source_url, confidence
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    player_id,
                    _text(item.get("name")),
                    _text(item.get("role")),
                    classification,
                    _optional_text(item.get("partner_type")),
                    0,
                    0,
                    "unknown",
                    0,
                    "neutral",
                    _text(item.get("trend")),
                    None,
                    _text(item.get("source_url")),
                    _level3(item.get("confidence")),
                ),
            )
        sections = (
            ("market_size", _market_size_rows(payload.get("market_size"))),
            ("demand", payload.get("demand")),
            ("technology", payload.get("technologies")),
            ("dependency", payload.get("dependencies")),
        )
        for section, rows in sections:
            if not isinstance(rows, list):
                continue
            for index, item in enumerate(rows, start=1):
                if not isinstance(item, dict):
                    continue
                trend = _text(item.get("trend")) or "Unknown"
                if trend not in {"Growing", "Stable", "Shrinking", "Unknown"}:
                    trend = "Unknown"
                conn.execute(
                    """
                    INSERT INTO market_factors (
                        factor_id, section, name, kind, detail, trend, evidence,
                        source_url, confidence, impact, mitigation, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"{section}-{index:04d}",
                        section,
                        _text(item.get("name") or item.get("measure")),
                        _text(item.get("kind")),
                        _text(item.get("value") or item.get("effect") or item.get("detail")),
                        trend,
                        _text(item.get("evidence") or item.get("method") or item.get("sources")),
                        _text(item.get("source_url")),
                        _level3(item.get("confidence")),
                        _text(item.get("impact")),
                        _text(item.get("mitigation")),
                        when,
                    ),
                )
        conn.commit()

    def store_differentiators(self, payload: dict[str, Any]) -> None:
        conn = self.connect()
        for table in ("differentiators", "differentiator_assumptions", "differentiator_analogs", "mvp_proposals"):
            conn.execute(f"DELETE FROM {table}")
        when = utc_now()
        for item in payload.get("differentiators") or []:
            if not isinstance(item, dict):
                continue
            conn.execute(
                """
                INSERT INTO differentiators (
                    differentiator_id, name, type, source, impact_rating, recommendation, trend_check, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(item.get("id")),
                    _text(item.get("name")),
                    _text(item.get("type")) or "other",
                    _text(item.get("source")),
                    _text(item.get("impact_rating")),
                    _text(item.get("recommendation")),
                    _text(item.get("trend_check")),
                    when,
                ),
            )
        for item in payload.get("assumptions") or []:
            if not isinstance(item, dict):
                continue
            conn.execute(
                """
                INSERT INTO differentiator_assumptions (
                    assumption_id, differentiator_id, statement, verdict, evidence, confidence, test_plan
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(item.get("id")),
                    _text(item.get("differentiator_id")),
                    _text(item.get("statement")),
                    _text(item.get("verdict")) or "unknown",
                    _text(item.get("evidence")),
                    _text(item.get("confidence")) or "unknown",
                    _text(item.get("test_plan")),
                ),
            )
        for item in payload.get("analogs") or []:
            if not isinstance(item, dict):
                continue
            conn.execute(
                """
                INSERT INTO differentiator_analogs (
                    analog_id, differentiator_id, case_name, outcome, lesson, source_url
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(item.get("id")),
                    _text(item.get("differentiator_id")),
                    _text(item.get("case_name")),
                    _text(item.get("outcome")),
                    _text(item.get("lesson")),
                    _text(item.get("source_url")),
                ),
            )
        for item in payload.get("mvp_proposals") or []:
            if not isinstance(item, dict):
                continue
            conn.execute(
                """
                INSERT INTO mvp_proposals (
                    mvp_id, differentiator_id, assumption_id, scope, success_metric,
                    time_estimate, cost_estimate, ecosystem, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _text(item.get("id")),
                    _text(item.get("differentiator_id")),
                    _text(item.get("assumption_id")),
                    _text(item.get("scope")),
                    _text(item.get("success_metric")),
                    _text(item.get("time_estimate")),
                    _text(item.get("cost_estimate")),
                    _text(item.get("ecosystem")),
                    "proposed",
                ),
            )
        conn.commit()

    def differentiator_card_lines(self) -> list[str]:
        rows = list(self.connect().execute("SELECT * FROM differentiators ORDER BY id ASC"))
        lines = []
        for row in rows[:5]:
            lines.append(
                f"{row['differentiator_id']}: {row['name']} — {row['recommendation'] or 'review'} ({row['impact_rating'] or 'impact unknown'})"
            )
        mvps = list(self.connect().execute("SELECT mvp_id, scope FROM mvp_proposals ORDER BY id ASC LIMIT 3"))
        for row in mvps:
            lines.append(f"MVP {row['mvp_id']}: {row['scope']}")
        return lines

    def landscape_card_lines(self) -> list[str]:
        rows = list(self.connect().execute("SELECT * FROM market_factors ORDER BY id ASC"))
        if not rows:
            return []
        lines: list[str] = []
        for row in rows:
            if row["section"] == "market_size":
                lines.append(f"{row['name']}: {row['detail'] or 'Unknown'} ({row['trend']})")
        drivers = [row for row in rows if row["section"] == "demand"][:3]
        risks = [row for row in rows if row["section"] == "dependency"][:3]
        for row in drivers:
            lines.append(f"Driver: {row['name']} ({row['trend']})")
        for row in risks:
            lines.append(f"Risk: {row['name']} ({row['trend']})")
        return lines

    def approved_exclusions(self) -> list[sqlite3.Row]:
        return list(
            self.connect().execute(
                "SELECT * FROM exclusion_decisions WHERE status = 'approved' ORDER BY id ASC"
            )
        )

    def feature_summary(self, scan_id: int | None = None) -> dict[str, Any]:
        features = self.list_features(scan_id)
        counts = self.tier_counts(scan_id)
        noteworthy = []
        white = []
        widespread = []
        unmatched = []
        ours = self._our_feature_keys(scan_id)
        for row in features:
            name = _text(row["name"]) or _text(row["feature_key"])
            klass = _text(row["commonality_class"])
            flag = row["noteworthy"] if "noteworthy" in row.keys() else row["requisite"]
            if int(flag or 0) == 1:
                noteworthy.append(
                    {
                        "name": name,
                        "prevalence_pct": row["prevalence_pct"],
                        "feature_key": _text(row["feature_key"]),
                        "trend_note": _text(row["trend_note"]) if "trend_note" in row.keys() else "",
                    }
                )
                if _text(row["feature_key"]) not in ours and name.casefold() not in ours:
                    unmatched.append(name)
            if klass == "white_space":
                white.append(name)
            if klass in {"widespread", "table_stakes"}:
                widespread.append(name)
        return {
            "feature_count": len(features),
            "noteworthy_features": noteworthy,
            "white_space_features": white,
            "widespread_features": widespread,
            "our_offer_unmatched_noteworthy": unmatched,
            "our_advantages": [],
            "scan_id": scan_id if scan_id is not None else self.latest_scan_id(),
            "large_competitor_count": counts["large_well_known"],
            "smaller_competitor_count": counts["smaller"],
            "unclassified_competitor_count": counts["unclassified"],
        }

    def card_summary_lines(self) -> list[str]:
        summary = self.feature_summary()
        large_cap, small_cap = competitor_caps()
        lines = [
            (
                f"Large/well-known: {summary['large_competitor_count']} of {large_cap}. "
                f"Smaller: {summary['smaller_competitor_count']} of {small_cap}. "
                f"Unclassified: {summary['unclassified_competitor_count']}."
            )
        ]
        ranked = sorted(
            self.list_features(),
            key=lambda row: (-(float(row["prevalence_pct"] or 0)), _text(row["name"]).casefold()),
        )
        widespread = [
            row for row in ranked if _text(row["commonality_class"]) == "widespread"
        ]
        noteworthy = [
            row
            for row in ranked
            if int(row["noteworthy"] or 0) == 1 and _text(row["commonality_class"]) != "widespread"
        ]
        if widespread:
            lines.append(f"Widespread ({widespread_threshold():g}%+):")
            for row in widespread:
                lines.append(f"{_text(row['name'])}: {_pct(row['prevalence_pct'])}")
        if noteworthy:
            lines.append(f"Noteworthy ({noteworthy_threshold():g}%+):")
            for row in noteworthy:
                lines.append(f"{_text(row['name'])}: {_pct(row['prevalence_pct'])}")
        if not widespread and not noteworthy:
            lines.append("No noteworthy features were computed for this scan.")
        else:
            lines.append("Review whether to match, differentiate, or avoid.")
        unmatched = summary["our_offer_unmatched_noteworthy"]
        if unmatched:
            lines.append(
                "Our planned offer does not currently include: "
                + ", ".join(unmatched)
                + ". That is a review note, not a requirement to add them."
            )
        return lines

    def save_feature_trend(
        self,
        feature_id: int,
        *,
        trend: str,
        evidence: str,
        source: str,
        checked_at: str,
    ) -> None:
        conn = self.connect()
        conn.execute(
            """
            UPDATE features SET
                trend = ?, trend_evidence = ?, trend_source = ?, trend_checked_at = ?,
                trend_note = ?
            WHERE id = ?
            """,
            (trend, evidence, source, checked_at, evidence, feature_id),
        )
        conn.commit()

    def cached_feature_trend(self, feature_key: str) -> dict[str, str] | None:
        if not feature_key:
            return None
        row = self.connect().execute(
            """
            SELECT trend, trend_evidence, trend_source, trend_checked_at
            FROM features
            WHERE feature_key = ? AND trend_checked_at != ''
            ORDER BY trend_checked_at DESC
            LIMIT 1
            """,
            (feature_key,),
        ).fetchone()
        if row is None:
            return None
        checked = _text(row["trend_checked_at"])
        try:
            when = datetime.strptime(checked, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
        if datetime.now(timezone.utc) - when > timedelta(days=30):
            return None
        trend = _text(row["trend"])
        if trend not in {"Growing", "Stable", "Phasing out", "Unknown"}:
            return None
        return {
            "trend": trend,
            "trend_evidence": _text(row["trend_evidence"]),
            "trend_source": _text(row["trend_source"]),
            "trend_checked_at": checked,
        }

    def feature_source_urls(self, feature_id: int) -> list[str]:
        rows = self.connect().execute(
            """
            SELECT DISTINCT c.source_url, c.website_url
            FROM plan_features p
            JOIN competitors c ON c.id = p.competitor_id
            WHERE p.feature_id = ? AND p.owner = 'competitor' AND p.coverage IN ('full', 'partial')
            """,
            (feature_id,),
        )
        urls: list[str] = []
        for row in rows:
            for key in ("source_url", "website_url"):
                url = _text(row[key])
                if url and url not in urls:
                    urls.append(url)
        return urls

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
        payload = snapshot.as_dict()
        payload["feature_summary"] = self.feature_summary()
        payload["tier_counts"] = self.tier_counts()
        cur = conn.execute(
            """
            INSERT INTO analysis_runs (run_at, total_competitors, segmented, summary_json, scan_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                utc_now(),
                snapshot.stats.count,
                1 if snapshot.segmented else 0,
                json.dumps(payload, ensure_ascii=True, sort_keys=True),
                self.latest_scan_id(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)

    def render_markdown_report(self, analysis: CompetitiveAnalysis | None = None) -> str:
        snapshot = analysis or self.analyze()
        summary = self.feature_summary()
        large_cap, small_cap = competitor_caps()
        lines = [
            "## Competitive pricing analysis",
            "",
            f"Competitors analyzed (N): {snapshot.stats.count}",
            (
                f"Large/well-known: {summary['large_competitor_count']} of {large_cap}. "
                f"Smaller: {summary['smaller_competitor_count']} of {small_cap}. "
                f"Unclassified: {summary['unclassified_competitor_count']}."
            ),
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
        lines.extend(self._feature_report_lines())
        lines.extend(self._feature_matrix_lines())
        return "\n".join(lines).rstrip() + "\n"

    def _feature_report_lines(self) -> list[str]:
        features = [
            row
            for row in self.list_features()
            if int(row["noteworthy"] or 0) == 1 or _text(row["commonality_class"]) == "widespread"
        ]
        features.sort(key=lambda row: (-(float(row["prevalence_pct"] or 0)), _text(row["name"]).casefold()))
        lines = ["", "## Noteworthy and widespread features", ""]
        if not features:
            lines.append("No noteworthy or widespread features were computed for this scan.")
            lines.append("")
            return lines
        lines.append(
            "These features are common enough to review. A common feature is not automatically required. "
            "Review whether to match, differentiate, or avoid."
        )
        lines.append("")
        lines.extend(
            [
                "| Feature | Description | Commonality % | Tier | Trend | Trend evidence |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for row in features:
            tier = "widespread" if _text(row["commonality_class"]) == "widespread" else "noteworthy"
            trend = _text(row["trend"]) if "trend" in row.keys() else ""
            evidence = _text(row["trend_evidence"]) if "trend_evidence" in row.keys() else ""
            source = _text(row["trend_source"]) if "trend_source" in row.keys() else ""
            if evidence and source:
                evidence = f"{evidence} ({source})"
            lines.append(
                "| {name} | {desc} | {prev} | {tier} | {trend} | {evidence} |".format(
                    name=_text(row["name"]) or _text(row["feature_key"]),
                    desc=_text(row["description"]) or "Not recorded.",
                    prev=_pct(row["prevalence_pct"]),
                    tier=tier,
                    trend=trend or "Unknown",
                    evidence=evidence or "Not checked.",
                )
            )
        lines.append("")
        return lines

    def _feature_matrix_lines(self) -> list[str]:
        features = list(self.list_features())
        competitors = list(self.list_competitors())
        lines = ["", "## Competitor feature matrix", ""]
        if not features or not competitors:
            lines.append("No competitor feature matrix was stored for this scan.")
            lines.append("")
            return lines
        chosen = features
        note = ""
        if len(features) > 12:
            chosen = [
                row
                for row in features
                if int(row["noteworthy"] or 0) == 1 or _text(row["commonality_class"]) == "widespread"
            ]
            note = (
                "The matrix shows noteworthy and widespread features only, "
                "because the full feature list would be hard to read."
            )
        if not chosen:
            lines.append("No noteworthy or widespread features were available for the matrix.")
            lines.append("")
            return lines
        coverage = self._coverage_map()
        header = "| Competitor | Tier | " + " | ".join(_text(row["name"]) for row in chosen) + " |"
        rule = "| :--- | :--- | " + " | ".join(":---:" for _ in chosen) + " |"
        lines.extend([header, rule])
        tier_label = {"large_well_known": "large", "smaller": "small", "unclassified": "unclassified"}
        for competitor in competitors:
            cells = []
            for feature in chosen:
                mark = coverage.get((int(competitor["id"]), int(feature["id"])), "")
                cells.append(mark)
            tier = tier_label.get(_text(competitor["competitor_tier"]), "unclassified")
            lines.append(
                "| {name} | {tier} | {cells} |".format(
                    name=_text(competitor["name"]),
                    tier=tier,
                    cells=" | ".join(cells),
                )
            )
        percents = [_pct(row["prevalence_pct"]) for row in chosen]
        lines.append("| Commonality % |  | " + " | ".join(percents) + " |")
        lines.append("")
        lines.append("`x` means the competitor offers the feature in full. `(x)` means partial coverage. A blank cell means the feature was not offered or was not assessed.")
        if note:
            lines.append(note)
        lines.append("")
        return lines

    def _coverage_map(self) -> dict[tuple[int, int], str]:
        found: dict[tuple[int, int], str] = {}
        rows = self.connect().execute(
            """
            SELECT competitor_id, feature_id, coverage
            FROM plan_features
            WHERE scan_id = ? AND owner = 'competitor'
            """,
            (self.latest_scan_id(),),
        )
        for row in rows:
            competitor_id = _optional_int(row["competitor_id"])
            if competitor_id is None:
                continue
            key = (competitor_id, int(row["feature_id"]))
            coverage = _text(row["coverage"])
            if coverage == "full":
                found[key] = "x"
            elif coverage == "partial" and found.get(key) != "x":
                found[key] = "(x)"
        return found

    def _store_feature_matrix(
        self,
        payload: dict[str, Any],
        scan_id: int,
        id_by_name: dict[str, int],
    ) -> None:
        features = payload.get("features")
        if not isinstance(features, list):
            features = []
        conn = self.connect()
        key_to_id: dict[str, int] = {}
        for item in features:
            if not isinstance(item, dict):
                continue
            name = _text(item.get("name") or item.get("feature_key"))
            if not name:
                continue
            key = _text(item.get("feature_key")) or re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
            cur = conn.execute(
                """
                INSERT INTO features (scan_id, feature_key, name, description, category, weight, trend_note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scan_id,
                    key,
                    name,
                    _text(item.get("description")),
                    _text(item.get("category")),
                    _optional_float(item.get("weight")),
                    _text(item.get("trend_note") or item.get("trend")),
                ),
            )
            key_to_id[key] = int(cur.lastrowid)
        plan_rows = payload.get("plan_features")
        if not isinstance(plan_rows, list):
            plan_rows = []
        for item in plan_rows:
            if not isinstance(item, dict):
                continue
            key = _text(item.get("feature_key") or item.get("feature"))
            feature_id = key_to_id.get(key)
            if feature_id is None:
                continue
            coverage = _text(item.get("coverage")).casefold() or "unknown"
            if coverage not in FEATURE_COVERAGE:
                coverage = "unknown"
            owner = _text(item.get("owner")).casefold() or "competitor"
            if owner not in {"competitor", "ours"}:
                owner = "competitor"
            competitor_name = _text(item.get("competitor")).casefold()
            conn.execute(
                """
                INSERT INTO plan_features (
                    scan_id, scenario_id, feature_id, coverage, note, source_url, owner, competitor_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    scan_id,
                    _text(item.get("scenario_id")),
                    feature_id,
                    coverage,
                    _text(item.get("note")),
                    _text(item.get("source_url")),
                    owner,
                    id_by_name.get(competitor_name),
                ),
            )
        conn.commit()

    def _store_value_chain(self, payload: dict[str, Any], scan_id: int) -> None:
        conn = self.connect()
        steps = payload.get("value_chain_steps") or payload.get("value_chain")
        if isinstance(steps, dict):
            steps = steps.get("steps")
        if isinstance(steps, list):
            for index, item in enumerate(steps, start=1):
                if not isinstance(item, dict):
                    continue
                players = item.get("players") if isinstance(item.get("players"), list) else []
                conn.execute(
                    """
                    INSERT INTO value_chain_steps (
                        scan_id, step_id, step_order, name, description, players_json, mapped_at, run_number
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        scan_id,
                        _text(item.get("step_id")) or f"step-{index:04d}",
                        _optional_int(item.get("order")) or index,
                        _text(item.get("name")),
                        _text(item.get("description")),
                        json.dumps(players, ensure_ascii=True),
                        utc_now(),
                        _optional_int(item.get("run_number")),
                    ),
                )
        players = payload.get("ecosystem_players")
        if isinstance(players, list):
            for index, item in enumerate(players, start=1):
                if not isinstance(item, dict):
                    continue
                conn.execute(
                    """
                    INSERT INTO ecosystem_players (
                        player_id, name, role_in_chain, classification, partner_type,
                        controls_budget, controls_customer_relationship, switching_power,
                        is_control_point, relationship_intent, rationale, competitor_id,
                        source_url, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _text(item.get("player_id")) or f"player-{index:04d}",
                        _text(item.get("name")),
                        _text(item.get("role_in_chain")),
                        _classification(item.get("classification")),
                        _optional_text(item.get("partner_type")),
                        1 if _truthy(item.get("controls_budget")) else 0,
                        1 if _truthy(item.get("controls_customer_relationship")) else 0,
                        _level3(item.get("switching_power")),
                        1 if _truthy(item.get("is_control_point")) else 0,
                        _intent(item.get("relationship_intent")),
                        _text(item.get("rationale")),
                        _optional_int(item.get("competitor_id")),
                        _text(item.get("source_url")),
                        _level3(item.get("confidence")),
                    ),
                )
        exclusions = payload.get("exclusion_decisions")
        if isinstance(exclusions, list):
            for index, item in enumerate(exclusions, start=1):
                if not isinstance(item, dict):
                    continue
                conn.execute(
                    """
                    INSERT INTO exclusion_decisions (
                        exclusion_id, what_we_will_not_provide, because, protects_player_id,
                        stage, decided_by, decided_at, decision_id, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _text(item.get("exclusion_id")) or f"ex-{index:04d}",
                        _text(item.get("what_we_will_not_provide")),
                        _text(item.get("because")),
                        _optional_text(item.get("protects_player_id")),
                        _text(item.get("stage")),
                        _text(item.get("decided_by")),
                        _optional_text(item.get("decided_at")),
                        _optional_text(item.get("decision_id")),
                        _exclusion_status(item.get("status")),
                    ),
                )
        conn.commit()

    def compute_feature_prevalence(self, scan_id: int | None = None) -> None:
        wanted = scan_id if scan_id is not None else self.latest_scan_id()
        if wanted is None:
            return
        competitors = self.list_competitors(wanted)
        by_id = {int(row["id"]): row for row in competitors}
        threshold = noteworthy_threshold()
        stakes = widespread_threshold()
        conn = self.connect()
        for feature in self.list_features(wanted):
            rows = list(
                conn.execute(
                    "SELECT * FROM plan_features WHERE scan_id = ? AND feature_id = ? AND owner = 'competitor'",
                    (wanted, int(feature["id"])),
                )
            )
            assessed: set[int] = set()
            has: set[int] = set()
            large_assessed: set[int] = set()
            large_has: set[int] = set()
            small_assessed: set[int] = set()
            small_has: set[int] = set()
            for row in rows:
                competitor_id = _optional_int(row["competitor_id"])
                if competitor_id is None or competitor_id not in by_id:
                    continue
                coverage = _text(row["coverage"])
                if coverage == "unknown":
                    continue
                assessed.add(competitor_id)
                tier = _text(by_id[competitor_id]["competitor_tier"])
                if tier == "large_well_known":
                    large_assessed.add(competitor_id)
                elif tier == "smaller":
                    small_assessed.add(competitor_id)
                if coverage in {"full", "partial"}:
                    has.add(competitor_id)
                    if tier == "large_well_known":
                        large_has.add(competitor_id)
                    elif tier == "smaller":
                        small_has.add(competitor_id)
            prevalence = _ratio(len(has), len(assessed))
            noteworthy = 1 if prevalence is not None and prevalence >= threshold else 0
            klass = _commonality(prevalence, threshold, stakes)
            conn.execute(
                """
                UPDATE features SET
                    competitors_with_feature = ?, competitors_assessed = ?,
                    prevalence_pct = ?, prevalence_large_pct = ?, prevalence_smaller_pct = ?,
                    noteworthy = ?, commonality_class = ?
                WHERE id = ?
                """,
                (
                    len(has),
                    len(assessed),
                    prevalence,
                    _ratio(len(large_has), len(large_assessed)),
                    _ratio(len(small_has), len(small_assessed)),
                    noteworthy,
                    klass,
                    int(feature["id"]),
                ),
            )
        conn.commit()

    def _our_feature_keys(self, scan_id: int | None) -> set[str]:
        wanted = scan_id if scan_id is not None else self.latest_scan_id()
        if wanted is None:
            return set()
        keys: set[str] = set()
        rows = self.connect().execute(
            """
            SELECT f.feature_key, f.name, p.coverage
            FROM plan_features p
            JOIN features f ON f.id = p.feature_id
            WHERE p.scan_id = ? AND p.owner = 'ours'
            """,
            (wanted,),
        )
        for row in rows:
            if _text(row["coverage"]) in {"full", "partial"}:
                keys.add(_text(row["feature_key"]))
                keys.add(_text(row["name"]).casefold())
        return keys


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


def comparable_amount_usd(
    scenario_type: str,
    scenario: dict[str, Any],
    currency: Any = None,
    *,
    fx_rate_to_usd: float | None = None,
) -> float | None:
    """Pick one comparable USD number from a structured scenario.

    A non-USD price is converted only when ``fx_rate_to_usd`` is stored.
    Without a rate the price stays out of the USD stats.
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
    if code == "USD":
        return raw
    rate = fx_rate_to_usd if fx_rate_to_usd is not None else _optional_float(scenario.get("fx_rate_to_usd"))
    if rate is None or rate <= 0:
        return None
    return raw * rate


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


def default_competitor_db_path(repo: str | Path) -> Path:
    """Prefer data/competitor.db. Fall back to data/pricing.db until migrate renames it."""
    root = Path(repo) / "data"
    current = root / "competitor.db"
    legacy = root / "pricing.db"
    if current.exists() or not legacy.exists():
        return current
    return legacy


def default_pricing_db_path(repo: str | Path) -> Path:
    return default_competitor_db_path(repo)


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
    if name in {"quarter", "quarterly"}:
        return value / 3.0
    if name in {"multi_year"}:
        return value / 24.0
    if name in {"week", "weekly"}:
        return value * 52.0 / 12.0
    if name in {"day", "daily"}:
        return value * 365.0 / 12.0
    if name in {"one_time"}:
        return value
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


def competitor_caps() -> tuple[int, int]:
    return (
        _env_int("COMPETITOR_LARGE_CAP", DEFAULT_LARGE_CAP),
        _env_int("COMPETITOR_SMALL_CAP", DEFAULT_SMALL_CAP),
    )


def classify_competitor_tier(payload: dict[str, Any]) -> tuple[str, str]:
    raw = _text(payload.get("competitor_tier")).casefold().replace("-", "_").replace(" ", "_")
    aliases = {
        "large": "large_well_known",
        "well_known": "large_well_known",
        "large_well_known": "large_well_known",
        "smaller": "smaller",
        "small": "smaller",
        "unclassified": "unclassified",
    }
    if raw in aliases:
        return aliases[raw], _text(payload.get("tier_basis")) or "provided by the scan"
    score = competitor_size_score(payload)
    rank = _optional_int(payload.get("size_rank"))
    if (rank is not None and 0 < rank <= 10) or (score is not None and score >= 100_000_000):
        return "large_well_known", "size signal or size rank"
    if score is not None or _text(payload.get("name")):
        if score is None and not _text(payload.get("website_url")):
            return "unclassified", "no size or recognition signal"
        return "smaller", "named competitor without a large-company signal"
    return "unclassified", "not enough information to tier"


def apply_competitor_caps(competitors: list[Any]) -> tuple[list[dict[str, Any]], int]:
    large_cap, small_cap = competitor_caps()
    buckets: dict[str, list[dict[str, Any]]] = {tier: [] for tier in COMPETITOR_TIERS}
    for item in competitors:
        if not isinstance(item, dict) or not _text(item.get("name")):
            continue
        tier, basis = classify_competitor_tier(item)
        row = dict(item)
        row["competitor_tier"] = tier
        row.setdefault("tier_basis", basis)
        buckets[tier].append(row)
    kept: list[dict[str, Any]] = []
    dropped = 0
    limits = {
        "large_well_known": large_cap,
        "smaller": small_cap,
        "unclassified": small_cap,
    }
    for tier in COMPETITOR_TIERS:
        rows = buckets[tier]
        rows.sort(key=_support_rank)
        kept.extend(rows[: limits[tier]])
        dropped += max(0, len(rows) - limits[tier])
    return kept, dropped


def infer_size_basis(payload: dict[str, Any]) -> str:
    if parse_size_number(payload.get("estimated_market_cap")) is not None:
        return "market_cap"
    if parse_size_number(payload.get("estimated_revenue")) is not None:
        return "revenue"
    if _optional_int(payload.get("employee_count")):
        return "employees"
    if parse_size_number(payload.get("funding")) is not None:
        return "funding"
    return ""


def _support_rank(item: dict[str, Any]) -> tuple:
    score = competitor_size_score(item) or 0.0
    has_source = 1 if _text(item.get("source_url")) else 0
    return (-has_source, -score, _text(item.get("name")).casefold())


def noteworthy_threshold() -> float:
    return _threshold_with_fallback(
        "FEATURE_NOTEWORTHY_THRESHOLD_PCT",
        "FEATURE_REQUISITE_THRESHOLD_PCT",
        DEFAULT_NOTEWORTHY_PCT,
    )


def widespread_threshold() -> float:
    return _threshold_with_fallback(
        "FEATURE_WIDESPREAD_THRESHOLD_PCT",
        "FEATURE_TABLE_STAKES_THRESHOLD_PCT",
        DEFAULT_WIDESPREAD_PCT,
    )


def _threshold_with_fallback(name: str, legacy: str, default: float) -> float:
    if os.environ.get(name, "").strip():
        return _threshold(name, default)
    return _threshold(legacy, default)


def _commonality(prevalence: float | None, noteworthy_at: float, widespread_at: float) -> str:
    if prevalence is None or prevalence <= 0:
        return "white_space"
    if prevalence >= widespread_at:
        return "widespread"
    if prevalence >= noteworthy_at:
        return "noteworthy"
    return "occasional"


def _ratio(part: int, whole: int) -> float | None:
    if whole <= 0:
        return None
    return round((part / whole) * 100.0, 2)


def _pct(value: Any) -> str:
    number = _optional_float(value)
    if number is None:
        return "n/a"
    return f"{number:.0f}%"


def _threshold(name: str, default: float) -> float:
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


def _level3(value: Any) -> str:
    text = _text(value).casefold()
    if text in {"high", "medium", "low", "unknown"}:
        return text
    return "unknown"


def _competitor_type(value: Any) -> str:
    text = _text(value).casefold()
    if text in {"direct", "indirect", "substitute", "incumbent_manual", "unknown"}:
        return text
    return "unknown"


def _classification(value: Any) -> str:
    text = _text(value).casefold()
    aliases = {"channel": "partner", "platform": "other", "platform_owner": "other"}
    text = aliases.get(text, text)
    allowed = {"customer", "partner", "complementor", "competitor", "supplier", "regulator", "other"}
    return text if text in allowed else "other"


def _intent(value: Any) -> str:
    text = _text(value).casefold()
    allowed = {"sell_to", "partner_with", "compete", "avoid", "neutral"}
    return text if text in allowed else "neutral"


def _market_size_rows(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    rows = []
    for key in ("tam", "sam", "som"):
        item = value.get(key) if isinstance(value.get(key), dict) else {}
        rows.append(
            {
                "name": key.upper(),
                "value": item.get("value"),
                "method": item.get("method"),
                "sources": item.get("sources"),
                "trend": item.get("trend") or "Unknown",
                "confidence": item.get("confidence") or "unknown",
                "source_url": item.get("source_url") or "",
            }
        )
    return rows


def _exclusion_status(value: Any) -> str:
    text = _text(value).casefold()
    allowed = {"proposed", "approved", "rejected", "retired"}
    return text if text in allowed else "proposed"
