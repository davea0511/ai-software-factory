# Factory Data Dictionary

This document matches `schema/PRODUCT_STATE_SCHEMA.yaml`. Use it when reading or writing a product `PROJECT_STATE.yaml`, a pricing scenario array, or a product `data/competitor.db` file.

The factory's own root `PROJECT_STATE.yaml` is a separate operations file. Product repos use the fields below.

Schema version: `1.6.0`

New sections must be added to the schema on purpose. `productState` still allows extra top-level fields so a migration can land before every reader is updated.

## 1. Product identity

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `schema_version` | string | yes | Version of this schema that the file follows. |
| `product_id` | string | yes | Stable product id, usually the Vikunja identifier. |
| `slug` | string | yes | Filesystem-safe folder name for the product repo. |
| `name` | string | yes | Human product name. |
| `description` | string | no | Short product description. The landscape prompt uses it so the model analyzes the business, not only the website. |
| `analysis_focus` | string | no | Optional focus. When set, it is placed at the top of the landscape prompt. |
| `owner` | string | yes | Person or role that owns the product. |
| `created_at` | UTC timestamp | yes | When the product record was created. |
| `updated_at` | UTC timestamp | yes | When the product record last changed. |
| `status` | enum | yes | `in_play`, `on_hold`, `killed`, or `launched`. |
| `authored_by` | enum | no | Who last drafted the record: `owner`, `factory_model`, `consultant_manual`, or `other`. |
| `source_of_truth` | enum | no | Always `github`. The repo wins if a Drive copy disagrees. |

Product status answers whether the product as a whole is moving. Stage status answers how the latest run of one stage went. Waiting for a gate decision is stage status `awaiting_review`, not a product status.

Old values are migrated in place: `discovery`, `building`, and `gate_review` become `in_play`; `paused` and `pending` become `on_hold`; `terminated` becomes `killed`.

## 2. Pipeline position

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `current_track` | enum | yes | `A` for discovery, `B` for delivery. |
| `current_stage` | string | yes | Current Track A or Track B stage title. On kill this stays the stage where the product was killed. |
| `next_gate` | string or null | yes | Next human gate, or null when none remains. |
| `blocked_on` | string or null | yes | The specific thing being waited on, or null. Cleared on kill. |
| `status_history` | list | no | Each status change: `from`, `to`, `changed_at`, `decision_id`. |

## 3. Links and docs

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `github_repo` | string | yes | GitHub URL or local path of the product repository. |
| `vikunja_project_id` | integer or null | yes | Vikunja project id. |
| `vikunja_task_id` | integer or null | yes | Vikunja task id. |
| `vikunja_card_url` | string | yes | URL of the Vikunja card, or an empty string. |
| `google_drive_folder_id` | string | yes | Google Drive folder id, or an empty string. |
| `prd_path` | string | yes | Path of the product PRD. Default `docs/PRD.md`. |
| `prd_version` | string | yes | Version label of the current PRD. |
| `prd_updated_at` | UTC timestamp or null | no | When `docs/PRD.md` last changed. |
| `prd_commit_sha` | string or null | no | Commit that last changed the PRD. |
| `drive_assets` | list | no | Non-code Drive files: `name`, `drive_file_id`, `kind`, `is_read_only_mirror`, `updated_at`. `kind` is `brand_kit`, `deck`, `spreadsheet`, `export`, `document`, or `other`. |
| `repo_provisioning` | object | no | How the repo was created and whether the last push worked. Never stores a token. Fields: `created_by`, `created_at`, `visibility`, `default_branch`, `auth_method`, `last_push_status`, `last_push_error`. |

## 4. Stage progress (`stages`)

`stages` is a map. Each key is a Track A or Track B stage title.

| Field | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `status` | enum | yes | `not_started`, `running`, `succeeded`, `failed`, `skipped`, `blocked`, or `awaiting_review`. |
| `run_count` | integer | yes | How many times this stage has been started. |
| `last_run_at` | UTC timestamp or null | yes | Latest run time. |
| `artifact_path` | string or null | yes | Path of the latest write-up. |
| `source_count` | integer | yes | Live web sources attached to the latest run. |
| `summary` | string | yes | One-sentence result of the latest run. |
| `artifact_history` | list | no | Earlier write-ups: `run_number`, `artifact_path`, `run_at`, `summary`, `trigger` (`initial`, `deeper`, `retry`, `manual_rerun`), `status` (`current` or `superseded`). |
| `model_run_id` | string or null | no | Model call that produced the latest write-up. |
| `deeper_focus` | list of strings | no | Pattern ids or notes the latest deeper run focused on. |

Track A stages:

- `01. Raw Concept & Thesis`
- `02. Market Landscape & Trends`
- `03. Market & Competitor Wide Scan`
- `04. Key Differentiator Stress-Test`
- `05. ICP & Pain-Point Validation`
- `06. Unit Economics & Pricing Stress-Test`
- `07. Technical Feasibility & Moat Audit`
- `08. Go-to-Market & Distribution Fit`
- `09. Risk, Legal & Compliance Gate`
- `10. Human Go/No-Go Review Gate`
- `11. Graduated to PRD / Archived`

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
| `custom_metrics` | list | yes | Extra metrics. Each item has `name`, `value`, `unit`, `stage`, `recorded_at`, and `source`. Optional: `source_url`, `confidence` (`high`, `medium`, `low`, `unknown`), `run_number`. |
| `icp` | object | no | Our chosen customer: `name`, `description`, `segment_label`, `decided_at`. |
| `market` | object | no | `target_regions` and `base_currency`. |
| `data_freshness` | object | no | `pricing_last_scraped_at` and `stale_after_days`. |

Stages 01 to 07 may end with a fenced `stage_outputs` JSON block. Python copies its metrics, decisions, and open questions into this file.

## 6. Pricing scenario arrays (`pricing_scenarios`)

These arrays are our own planned prices. Competitor prices live in `data/competitor.db`.

A product may fill more than one array. Empty arrays are valid. Shared optional fields may appear on every scenario type: `scenario_id`, `billing_unit`, `annual_price`, `annual_discount_pct`, `discounts`, `minimum_commitment_amount`, `minimum_quantity`, `add_ons`, `region`, `price_effective_from`, `price_effective_to`, `tax_included`, `features`, `is_estimated`, `source_url`, `observed_at`, and `plan_audience`.

`plan_audience` is the customer segment the plan is sold to. `billing_unit` is `flat`, `per_seat`, `per_location`, `per_project`, `per_unit`, or `other`. `billing_interval` is `one_time`, `day`, `week`, `month`, `quarter`, `year`, or `multi_year`.

### 6.1 `one_time`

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

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Plan name. |
| `amount` | number | Charge for one billing interval. |
| `currency` | string | ISO 4217 code. |
| `billing_interval` | enum | How often the charge repeats. |
| `setup_fee` | number | One-time setup fee. Use `0` when there is none. |
| `minimum_term_months` | integer | Minimum commitment. Use `0` for month-to-month. |
| `features` | list of strings | Included features. |

### 6.3 `tiered`

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `billing_model` | enum | `volume`, `graduated`, or `stairstep`. |
| `billing_interval` | enum or null | Recurring interval, or null for a one-time tiered price. |
| `currency` | string | ISO 4217 code. |
| `tiers` | list | Quantity bands: `tier_name`, `min_qty`, `max_qty`, `flat_amount`, `unit_amount`, `unit`, `features`. |

### 6.4 `usage_based`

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
| `billing_interval` | enum | How often the base fee is charged. |
| `features` | list of strings | Included features. |

### 6.5 `hybrid`

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Offer name. |
| `upfront_amount` | number | Amount charged at the start. |
| `recurring_amount` | number | Amount charged each interval. |
| `billing_interval` | enum | How often the recurring fee repeats. |
| `usage_unit` | string | Metered unit, or an empty string. |
| `usage_rate` | number | Price per usage unit. |
| `currency` | string | ISO 4217 code. |
| `features` | list of strings | Included features. |

### 6.6 `freemium_or_trial`

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Free plan or trial name. |
| `trial_days` | integer | Trial length. Use `0` for a lasting free plan. |
| `free_limits` | string | What the free plan or trial allows. |
| `converts_to_amount` | number | Paid amount after trial or upgrade. |
| `billing_interval` | enum | Interval of the paid plan. |
| `currency` | string | ISO 4217 code. |
| `credit_card_required` | boolean or null | Whether a card is required to start. |
| `features` | list of strings | Included features. |

### 6.7 `custom_quote`

| Field | Type | Description |
| :--- | :--- | :--- |
| `label` | string | Quote offer name. |
| `starting_at` | number or null | Public starting price, or null when unpublished. |
| `currency` | string | ISO 4217 code. |
| `pricing_drivers` | list of strings | Factors that change the quote. |
| `notes` | string | Extra sales context. |
| `observed_low` | number or null | Low end of a known quote range. |
| `observed_high` | number or null | High end of a known quote range. |
| `features` | list of strings | Included features. |

### 6.8 Pricing decision

| Field | Type | Description |
| :--- | :--- | :--- |
| `pricing_strategy` | object | `selected_scenario_type`, `selected_label`, `positioning` (`below_market`, `at_market`, `above_market`, `freemium_led`), `rationale`, `decided_by`, `decided_at`, `decision_id`. |
| `pricing_comparison` | object | Our price against the market on one basis: `price_basis`, `our_normalized_amount_usd`, `market_median_usd`, `market_low_usd`, `market_high_usd`, `percentile_vs_market`, `analysis_run_id`, `compared_at`. |

## 7. Decision and gate log

Each decision item:

| Field | Type | Description |
| :--- | :--- | :--- |
| `decision_id` | string | Stable id, for example `dec-0001`. Every decision uses this form. |
| `date` | UTC timestamp | When the decision was made. |
| `stage` | string | Stage title or code. |
| `is_gate` | boolean | True when the decision was made at a human gate. |
| `topic` | string | Short name of the decision. |
| `choice` | string | What was chosen. Gate rows use `deeper`, `pivot`, `approve-pivot`, `reject-pivot`, `proceed`, `hold`, `resume`, or `kill`. |
| `reason` | object | `reason_category`, `reason_text`, `evidence_refs`, `pattern_ids`. |
| `decided_by` | string | Person accountable for the decision. |
| `authored_by` | enum | Who drafted the analysis: `owner`, `factory_model`, `consultant_manual`, or `other`. |
| `quantifiable_impact` | string | Number or measurable effect, or an empty string. |
| `gate_id` | string or null | Link to a gate review, numbered `gate-0001` from gate reviews only. |
| `pivot_id` | string or null | Link to a pivot record. |
| `pivot_dimensions` | list | `strategy`, `product`, `features`, `scope`, `customer_segment`, `competition`, `pricing`, `partners`, and optionally `business_model`, `go_to_market`, `technology`. |
| `decision_source` | enum | `comment`, `label`, or `manual`. |
| `agreed_with_recommendation` | boolean or null | Whether the choice matched the memo recommendation. |
| `vikunja_comment_posted` | boolean or null | Whether the card comment succeeded. |
| `vikunja_card_moved` | boolean or null | Whether the card move succeeded. |
| `vikunja_target_column` | string or null | Column the card was meant to move to. Kill uses `Killed`. |
| `supersedes_decision_id` | string or null | Earlier decision this one replaced. |
| `evidence_refs` | list of strings | Write-ups, metrics, or URLs that support the decision. |

`gate_reviews` stores each memo as data: `gate_id`, `stage`, `stage_run_number`, `memo_path`, `memo_written_at`, `model_run_id`, `recommended_decision`, `recommendation_rationale`, `status` (`awaiting_decision`, `decided`, `superseded`, `on_hold`), `patterns`, and `pivot_options`.

`pivots` stores each proposal: `pivot_id`, `gate_id`, `proposal_path`, `dimensions`, `proposed_files`, `applied_files`, `status` (`proposed`, `applied`, `rejected`, `superseded`), `approved_by`, `approved_at`, `applied_commit_sha`, `prd_version_before`, `prd_version_after`, `authored_by`.

Kill, deeper, pivot, and hold require a non-empty `reason_text`. The factory model assigns `reason_category` from the list for that decision. A command or label without a reason is rejected and the card is asked to comment the command plus a reason.

## 8. Open questions (`open_questions`)

| Field | Type | Description |
| :--- | :--- | :--- |
| `id` | string | Stable question id. |
| `stage` | string | Stage that raised the question. |
| `question` | string | Question text. |
| `status` | enum | `open`, `resolved`, `dropped`, or `deferred`. |
| `resolved_decision_id` | string or null | Decision that closed the question. |
| `raised_at` | UTC timestamp or null | When the question came up. |
| `owner` | string | Who should answer it. |

## 9. Provenance, checks, and registers

| Field | Type | Description |
| :--- | :--- | :--- |
| `model_runs` | list | One entry per AI call: `model_run_id`, `stage`, `gate_id`, `purpose`, `provider`, `model`, `model_version`, `prompt_id`, `prompt_version`, `web_search`, `started_at`, `finished_at`, `input_tokens`, `output_thinking_tokens`, `estimated_cost_usd`, `attempts`, `result`, `artifact_path`. |
| `prd_consistency_checks` | list | Pre-build PRD versus Drive checks: `check_id`, `checked_at`, `prd_commit_sha`, `drive_folder_id`, `result`, `status`, `model_run_id`, `findings`. |
| `sources` | list | Citations: `source_id`, `url`, `title`, `publisher`, `accessed_at`, `stage`. |
| `assumptions` | list | `assumption_id`, `statement`, `stage`, `confidence`, `status`, `test_plan`, `decision_id`. |
| `risks` | list | `risk_id`, `description`, `category`, `likelihood`, `impact`, `mitigation`, `owner`, `status`. |
| `validation_experiments` | list | `experiment_id`, `hypothesis`, `method`, `success_metric`, `target_value`, `actual_value`, `result`, `run_at`. |
| `approvals` | list | `approval_id`, `subject`, `subject_id`, `approved_by`, `approved_at`, `channel`, `notes`. |
| `manual_steps_remaining` | list of strings | Factory steps still done by hand. |
| `feature_summary` | object | Counts and lists computed from the feature matrix, including `noteworthy_features` and `widespread_features`. These are review lists, not requirements. |
| `value_chain` | object | Short summary. Player rows live in `competitor.db`. |

## 10. Sync metadata (`sync`)

| Field | Type | Description |
| :--- | :--- | :--- |
| `last_synced_at` | UTC timestamp or null | Last successful GitHub push. |
| `last_commit_sha` | string or null | SHA of the previous content commit when this file was written. A commit cannot store its own hash. After a successful sync, `git rev-parse HEAD` is the commit that was just pushed. |
| `pending_push` | boolean | True when a local commit still needs to be pushed. |

## 11. Competitor database (`data/competitor.db`)

Each product repo stores scraped competitor prices, the feature matrix, and value-chain players in SQLite. A Stage 03 competitor-scan rerun adds a new `scan_id` and keeps earlier scans. Stage 02 stores market landscape rows. Reports read the latest scan.

### 11.1 Table `competitors`

| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | integer | Primary key. |
| `scan_id` | integer | Scan this row belongs to. |
| `name` | text | Company name. |
| `website_url` | text | Public website. |
| `segment_group` | text | Product-type or market-segment grouping used for price stats. |
| `executive_summary` | text | Short company summary. |
| `product_summary` | text | Competing product summary. |
| `value_proposition` | text | Why a customer would pick this competitor. |
| `estimated_market_cap` | text | Market cap or company size as text. |
| `estimated_revenue` | text | Estimated revenue as text. |
| `employee_count` | integer or null | Employee count. |
| `funding` | text | Funding raised as text. |
| `target_customer` | text | Who they sell to. |
| `size_rank` | integer or null | `1` is the largest company. Top-three is derived from this rank. |
| `size_basis` | text | Which signal decided size: `market_cap`, `revenue`, `employees`, or `funding`. |
| `region` | text | Country or market the competitor mainly serves. |
| `competitor_type` | text | `direct`, `indirect`, `substitute`, `incumbent_manual`, or `unknown`. |
| `competitor_tier` | text | `large_well_known`, `smaller`, or `unclassified`. |
| `tier_basis` | text | Why the competitor was placed in that tier. |
| `confidence` | text | `high`, `medium`, `low`, or `unknown`. |
| `source_url` | text | Source page. |
| `scraped_at` | text | UTC scrape time. |

`COMPETITOR_LARGE_CAP` and `COMPETITOR_SMALL_CAP` default to 20. Extra competitors beyond a cap are dropped and counted.

### 11.2 Table `pricing_scenarios`

| Column | Type | Description |
| :--- | :--- | :--- |
| `id` | integer | Primary key. |
| `scan_id` | integer | Scan this row belongs to. |
| `competitor_id` | integer | Foreign key to `competitors.id`. |
| `scenario_id` | text | Stable plan id. |
| `scenario_type` | text | One of the seven pricing model names. |
| `label` | text | Offer name. |
| `normalized_amount_usd` | real or null | Comparable USD number for one pricing basis. |
| `price_basis` | text | Derived comparison group. Never entered by hand. |
| `billing_interval` | text or null | Billing interval when the offer has one. |
| `currency` | text | Original currency. |
| `fx_rate_to_usd` | real or null | Exchange rate used when the price was not already USD. |
| `fx_rate_date` | text or null | Date of that exchange rate. |
| `is_estimated` | integer | `1` when the price was estimated rather than published. |
| `scenario_json` | text | Full structured scenario object as JSON. |
| `source_url` | text | Source page. |
| `scraped_at` | text | UTC scrape time. |

### 11.3 Tables `scan_runs` and `analysis_runs`

`scan_runs` stores one row per scan: `id`, `run_at`, `stage_run_number`, `model_run_id`, competitor and scenario counts, tier counts, `large_cap_reached`, `smaller_cap_reached`, and `dropped_count`.

`analysis_runs` stores `id`, `scan_id`, `run_at`, `total_competitors`, `segmented`, and `summary_json`.

### 11.4 Feature matrix

`features` stores the market feature list and computed commonality: `feature_key`, `name`, `description`, `category`, `weight`, `competitors_with_feature`, `competitors_assessed`, `prevalence_pct`, `prevalence_large_pct`, `prevalence_smaller_pct`, `noteworthy`, `commonality_class`, `trend_note`, `trend`, `trend_evidence`, `trend_source`, `trend_checked_at`.

Prevalence counts competitors, not plans. Partial coverage counts as having the feature. Unknown coverage is left out of the denominator. `noteworthy` is true when prevalence is at or above `FEATURE_NOTEWORTHY_THRESHOLD_PCT` (default 30). The old name `FEATURE_REQUISITE_THRESHOLD_PCT` is still read if the new name is unset. `widespread` starts at `FEATURE_WIDESPREAD_THRESHOLD_PCT` (default 80); `FEATURE_TABLE_STAKES_THRESHOLD_PCT` is the fallback. `white_space` is 0 percent. A common feature is not treated as required. The report asks David to review whether to match, differentiate, or avoid it. `trend` is `Growing`, `Stable`, `Phasing out`, or `Unknown`. `trend_evidence` is a short note, and `trend_source` names Wayback, Google Trends, or Gemini. A checked trend is reused for 30 days so a rerun does not repeat the lookups.

`plan_features` stores one row per plan and feature: `scenario_id`, `feature_id`, `coverage` (`full`, `partial`, `none`, `unknown`), `note`, `source_url`, `owner` (`competitor` or `ours`), `competitor_id`.

### 11.5 Value chain

`value_chain_steps` stores `step_id`, `step_order`, `name`, `description`, `players_json`, `mapped_at`, `run_number`.

`ecosystem_players` stores `player_id`, `name`, `role_in_chain`, `classification`, `partner_type`, `controls_budget`, `controls_customer_relationship`, `switching_power`, `is_control_point`, `relationship_intent`, `rationale`, `competitor_id`, `source_url`, `confidence`.

`value_chain_players` stores the Stage 02 landscape players: `player_id`, `name`, `role`, `classification`, `trend`, `evidence`, `source_url`, `confidence`, `recorded_at`. The same players are also copied into `ecosystem_players` so later stages can reuse the existing value-chain table.

`market_factors` stores Stage 02 factors: `factor_id`, `section` (`market_size`, `demand`, `technology`, `dependency`), `name`, `kind`, `detail`, `trend` (`Growing`, `Stable`, `Shrinking`, `Unknown`), `evidence`, `source_url`, `confidence`, `impact`, `mitigation`, `recorded_at`.

`exclusion_decisions` stores deliberate "we will not provide X" rows: `exclusion_id`, `what_we_will_not_provide`, `because`, `protects_player_id`, `stage`, `decided_by`, `decided_at`, `decision_id`, `status` (`proposed`, `approved`, `rejected`, `retired`). Later stages must not propose work that breaks an approved exclusion.

## 12. Competitive analysis numbers

For each product, the competitive pricing report shows:

- `N`: total competitors used in the analysis
- Counts per tier, for example large/well-known out of the large cap and smaller out of the small cap
- Separate `low`, `high`, `mean`, and `median` for each pricing basis: one-time, recurring monthly, usage-based, hybrid, and custom quote. Bases are never mixed in one distribution.
- A segment-by-segment split when product-type or market-segment groups have a tighter price spread than the combined pool, still within one pricing basis
- Up to 5 featured competitors: the 3 largest companies when size is known, plus the highest-priced competitor and the lowest-priced competitor, with duplicates removed
- When no size signal is known (`size_rank`, market cap, revenue, employees, or funding), the report says size is unknown, does not label anyone largest, and fills featured slots with high-price and low-price competitors
- For each featured competitor: name, company summary, product summary, value proposition, estimated market cap, target customer, and the actual price
- Feature prevalence, noteworthy features, and widespread features, framed as items to review rather than requirements
- A trend table for those features, and a competitor-by-feature matrix. In the matrix, `x` is full coverage and `(x)` is partial coverage. The bottom row is commonality percent.

## 13. In-place upgrade

Existing product repos, including `leanative-com`, upgrade without data loss:

```bash
/srv/factory/venv/bin/python /srv/factory/product_tracker.py migrate --slug leanative-com
```

That command rewrites old status values, decision ids, reason objects, and feature-summary keys. It also remaps old Track A stage titles to the 1.5 numbering and adds `02. Market Landscape & Trends` as not run. If both landscape report files exist, it removes the stray `docs/discovery/02.-market-landscape-trends.md` copy and keeps `docs/discovery/02-market-landscape-trends.md`. It renames `data/pricing.db` to `data/competitor.db` with `git mv` so history is kept, adds new columns, and recomputes noteworthy flags. Earlier competitor rows stay. Running it again does not rename a second time or drop rows.
