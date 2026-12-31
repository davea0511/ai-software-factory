# Factory Data Dictionary

This document matches `schema/PRODUCT_STATE_SCHEMA.yaml`. Use it when reading or writing a product `PROJECT_STATE.yaml`, a pricing scenario array, or a product `data/pricing.db` file.

The factory's own root `PROJECT_STATE.yaml` is a separate operations file. Product repos use the fields below.

Schema version: `1.1.0`

## 1. Product identity

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | string | yes | Version of this schema that the file follows. |
| `product_id` | string | yes | Stable product id, usually the Vikunja identifier. |
| `slug` | string | yes | Filesystem-safe folder name for the product repo. |
| `name` | string | yes | Human product name. |
| `owner` | string | yes | Person or role that owns the product. |
| `created_at` | UTC timestamp | yes | When the product record was created. |
| `updated_at` | UTC timestamp | yes | When the product record last changed. |
| `status` | enum | yes | `discovery`, `gate_review`, `building`, `launched`, `paused`, `killed`, `in_play`, `on_hold`, `pending`, or `terminated`. |

## 2. Pipeline position

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `current_track` | enum | yes | `A` for discovery, `B` for delivery. |
| `current_stage` | string | yes | Current Track A or Track B stage title. |
| `next_gate` | string or null | yes | Next human gate, or null when none remains. |
| `blocked_on` | string or null | yes | What is blocking progress, or null when the product is not blocked. |

## 3. Links

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `github_repo` | string | yes | GitHub URL or local path of the product repository. |
| `vikunja_project_id` | integer or null | yes | Vikunja project id. |
| `vikunja_task_id` | integer or null | yes | Vikunja task id. |
| `vikunja_card_url` | string | yes | URL of the Vikunja card, or an empty string. |
| `google_drive_folder_id` | string | yes | Google Drive folder id, or an empty string. |
| `prd_path` | string | yes | Path of the product PRD. Default `docs/PRD.md`. |
| `prd_version` | string | yes | Version label of the current PRD. |

## 4. Stage progress (`stages`)

`stages` is a map. Each key is a Track A or Track B stage title. Every entry uses the same fields:

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `status` | enum | yes | `not_started`, `running`, `succeeded`, `failed`, or `skipped`. |
| `run_count` | integer | yes | How many times this stage has been started. |
| `last_run_at` | UTC timestamp or null | yes | Latest run time. |
| `artifact_path` | string or null | yes | Path of the latest write-up. |
| `source_count` | integer | yes | Live web sources attached to the latest run. |
| `summary` | string | yes | One-sentence result of the latest run. |

Track A stages:

- `01. Raw Concept & Thesis`
- `02. Market & Competitor Wide Scan`
- `03. ICP & Pain-Point Validation`
- `04. Unit Economics & Pricing Stress-Test`
- `05. Technical Feasibility & Moat Audit`
- `06. Go-to-Market & Distribution Fit`
- `07. Risk, Legal & Compliance Gate`
- `08. Human Go/No-Go Review Gate`
- `09. Graduated to PRD / Archived`

Track B stages:

- `01. Backlog & Idea Intake`
- `02. Modular PRD Drafting`
- `03. Contract & Schema Lock`
- `04. Human Gate: Contract Sign-Off`
- `05. Sub-MVP Build Queue`
- `06. Automated Verification & QA`
- `07. Human Gate: Diff & Demo Review`
- `08. Merged & Deployed`
- `09. Mandatory Staging Gate Approval & Release`

## 5. Quantifiable data (`metrics`)

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `target_icp_revenue_min_usd` | number or null | yes | Lower bound of yearly revenue for the target customer. |
| `target_icp_revenue_max_usd` | number or null | yes | Upper bound of yearly revenue for the target customer. |
| `estimated_gross_margin_pct` | object | yes | Gross-margin estimate with optional `low`, `base`, `high`, and `notes`. |
| `validation_interviews_target` | integer | yes | Planned customer interviews. |
| `validation_interviews_completed` | integer | yes | Completed customer interviews. |
| `target_conversion_rate_pct` | number or null | yes | Target conversion rate as a percent. |
| `custom_metrics` | list | yes | Extra metrics. Each item has `name`, `value`, `unit`, `stage`, `recorded_at`, and `source`. |

## 6. Pricing scenario arrays (`pricing_scenarios`)

These arrays follow common ecommerce and service pricing patterns from Schema.org `Offer` / `UnitPriceSpecification` and Stripe Price objects. The factory keeps them at mid-level complexity: structured enough to compare offers, without deep nesting.

A product may fill more than one array. Empty arrays are valid.

### 6.1 `one_time`

One-time purchase.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `amount` | number | Price charged once. |
| `currency` | string | ISO 4217 code, for example `USD`. |
| `unit` | string | What the buyer receives, for example `license` or `project`. |
| `scope_summary` | string | What is included. |
| `credit_or_refund_terms` | string | Refund, credit, or warranty terms. |
| `features` | list of strings | Included features. |

### 6.2 `recurring`

Subscription.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Plan name. |
| `amount` | number | Charge for one billing interval. |
| `currency` | string | ISO 4217 code. |
| `billing_interval` | enum | `day`, `week`, `month`, or `year`. |
| `setup_fee` | number | One-time setup fee. Use `0` when there is none. |
| `minimum_term_months` | integer | Minimum commitment. Use `0` for month-to-month. |
| `features` | list of strings | Included features. |

### 6.3 `tiered`

Volume or graduated quantity bands.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `billing_model` | enum | `volume` or `graduated`. |
| `billing_interval` | enum or null | Recurring interval, or null for a one-time tiered price. |
| `currency` | string | ISO 4217 code. |
| `tiers` | list | Quantity bands. |

Each tier:

| Field | Type | Description |
| :--- | :--- | :--- |
| `tier_name` | string | Band name. |
| `min_qty` | number | Lowest quantity in the band. |
| `max_qty` | number or null | Highest quantity, or null for no upper limit. |
| `flat_amount` | number | Flat fee for the band. |
| `unit_amount` | number | Price per unit in the band. |
| `unit` | string | Unit being counted. |
| `features` | list of strings | Features unlocked in this band. |

### 6.4 `usage_based`

Metered pricing.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `unit_name` | string | What is counted, for example `API call`. |
| `rate_per_unit` | number | Standard price for one unit. |
| `currency` | string | ISO 4217 code. |
| `included_units` | number | Units included before overage. |
| `base_fee` | number | Fee charged even at zero usage. |
| `overage_rate` | number | Price per unit after included units. |
| `cap_amount` | number or null | Optional spend cap. |

### 6.5 `hybrid`

Upfront fee plus a recurring fee, with optional usage.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `upfront_amount` | number | Amount charged at the start. |
| `recurring_amount` | number | Amount charged each interval. |
| `billing_interval` | enum | `day`, `week`, `month`, or `year`. |
| `usage_unit` | string | Metered unit, or an empty string. |
| `usage_rate` | number | Price per usage unit. |
| `currency` | string | ISO 4217 code. |
| `features` | list of strings | Included features. |

### 6.6 `freemium_or_trial`

Free plan or time-limited trial.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Free plan or trial name. |
| `trial_days` | integer | Trial length. Use `0` for a lasting free plan. |
| `free_limits` | string | What the free plan or trial allows. |
| `converts_to_amount` | number | Paid amount after trial or upgrade. |
| `billing_interval` | enum | Interval of the paid plan. |
| `currency` | string | ISO 4217 code. |

### 6.7 `custom_quote`

Sales-led price.

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Quote offer name. |
| `starting_at` | number or null | Public starting price, or null when unpublished. |
| `currency` | string | ISO 4217 code. |
| `pricing_drivers` | list of strings | Factors that change the quote. |
| `notes` | string | Extra sales context. |

## 7. Decision and gate log (`decisions`)

Each item:

| Field | Type | Description |
| :--- | :--- | :--- |
| `decision_id` | string | Stable id, for example `dec-0001`. |
| `date` | UTC timestamp | When the decision was made. |
| `stage` | string | Stage title or code. |
| `is_gate` | boolean | True when the decision was made at a human gate. |
| `topic` | string | Short name of the decision. |
| `choice` | string | What was chosen. |
| `rationale` | string | Why that choice was made. |
| `decided_by` | string | Person or role that decided. |
| `quantifiable_impact` | string | Number or measurable effect, or an empty string. |
| `gate_id` | string | Optional gate id when this row is an end-of-phase decision. |
| `decision` | string | Optional gate choice: `deeper`, `pivot`, `proceed`, `terminate`, or `approve-pivot`. |
| `pivot_dimensions` | list of strings | Optional pivot dimensions such as strategy, pricing, or customer segment. |
| `approved_changes` | string | Optional list of files applied after a pivot approval. |
| `decided_at` | UTC timestamp | Optional time David made the gate decision. |

## 8. Open questions (`open_questions`)

Each item:

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | string | Stable question id. |
| `stage` | string | Stage that raised the question. |
| `question` | string | Question text. |
| `status` | enum | `open`, `resolved`, or `dropped`. |
| `resolved_decision_id` | string or null | Decision that closed the question. |

## 9. Sync metadata (`sync`)

| Field | Type | Description |
| :--- | :--- | :--- |
| `last_synced_at` | UTC timestamp or null | Last successful GitHub push. |
| `last_commit_sha` | string or null | SHA of the previous content commit when this file was written. A commit cannot store its own hash. After a successful sync, `git rev-parse HEAD` is the commit that was just pushed. |
| `pending_push` | boolean | True when a local commit still needs to be pushed. |

## 10. Competitor pricing database (`data/pricing.db`)

Each product repo stores scraped competitor prices in SQLite.

### 10.1 Table `competitors`

| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | integer | Primary key. |
| `name` | text | Company name. |
| `website_url` | text | Public website. |
| `segment_group` | text | Product-type or market-segment grouping. |
| `executive_summary` | text | Short company summary. |
| `product_summary` | text | Competing product summary. |
| `value_proposition` | text | Why a customer would pick this competitor. |
| `estimated_market_cap` | text | Market cap or company size as text. |
| `estimated_revenue` | text | Estimated revenue as text, used as a size signal when present. |
| `employee_count` | integer or null | Employee count, used as a size signal when present. |
| `funding` | text | Funding raised as text, used as a size signal when present. |
| `target_customer` | text | Who they sell to. |
| `is_top_3_largest` | integer | `1` when this is one of the three largest companies and a size signal exists. |
| `size_rank` | integer or null | `1` is the largest company. |
| `source_url` | text | Source page. |
| `scraped_at` | text | UTC scrape time. |

### 10.2 Table `pricing_scenarios`

| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | integer | Primary key. |
| `competitor_id` | integer | Foreign key to `competitors.id`. |
| `scenario_type` | text | One of the seven pricing model names. |
| `label` | text | Offer name. |
| `normalized_amount_usd` | real or null | Comparable USD number used for stats on one pricing basis only. Recurring prices are monthly. One-time prices stay one-time. |
| `billing_interval` | text or null | Billing interval when the offer has one. |
| `currency` | text | Original currency. |
| `scenario_json` | text | Full structured scenario object as JSON. |
| `source_url` | text | Source page. |
| `scraped_at` | text | UTC scrape time. |

### 10.3 Table `analysis_runs`

| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | integer | Primary key. |
| `run_at` | text | UTC analysis time. |
| `total_competitors` | integer | Competitors included in the run. |
| `segmented` | integer | `1` when the report split tighter segment groups. |
| `summary_json` | text | Snapshot of N, low, high, mean, median, featured competitors, and segment stats. |

## 11. Competitive analysis numbers

For each product, the competitive pricing report shows:

- `N`: total competitors used in the analysis
- Separate `low`, `high`, `mean`, and `median` for each pricing basis: one-time, recurring monthly, usage-based, hybrid, and custom quote. Bases are never mixed in one distribution.
- A segment-by-segment split when product-type or market-segment groups have a tighter price spread than the combined pool, still within one pricing basis
- Up to 5 featured competitors: the 3 largest companies when size is known, plus the highest-priced competitor and the lowest-priced competitor, with duplicates removed
- When no size signal is known (`size_rank`, market cap, revenue, employees, or funding), the report says size is unknown, does not label anyone largest, and fills featured slots with high-price and low-price competitors
- For each featured competitor: name, company summary, product summary, value proposition, estimated market cap, target customer, and the actual price
