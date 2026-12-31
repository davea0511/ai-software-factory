# Autonomous AI Software Factory — Architecture Overview

Canonical, contract-first autonomous engineering system bounded to ~$240–$250/month:
- Google AI Ultra Workspace Pool: $200/mo
- Grok Bot (X Premium Pool): $30/mo
- DeepInfra Open-Weight ZDR API: $5–$15/mo
- KnownHost AlmaLinux VPS (4 vCPU, 6 GB RAM, 4 GB NVMe swap): Existing baseline

## 1. Compute & Role Placement Split

| Tier / Plane | Environment | Role & Responsibilities |
| :--- | :--- | :--- |
| **Tier 1: Portfolio Governance** | Web UI / Secure API (`Dave Austin` + `Grok Bot`) | Daily portfolio triage (3–5 active projects), milestone sign-off, 2-strike review. Reads `<2,000`-token distilled digests only. |
| **Tier 2: Business PM** | `gemini.google.com` (Ultra Web Pool) | Stage A natural-English PRD & HTML/Canvas wireframes; Stage B Caveman full `SPEC_HANDOFF.md` (<=600 tokens). Zero production code. |
| **Cloud Coding Lane** | Antigravity Remote Agents (Google AI Ultra) | Default repo execution: GitHub feature builds, PRs, Gemini 4 Neon/Hydrogen loops, `/automation`, `/swarm` in managed Linux containers (PC off). |
| **Always-On Factory Floor** | KnownHost 6 GB AlmaLinux VPS | Persistent services only: Vikunja (one-way Kanban mirror), `factory_runner.py`, `gatekeeper.py`, webhooks, `hermes chat -q`, live staging. Optional `agy remote-control start` for VPS-local/Docker jobs. |
| **Isolated Testing Node** | Local Windows 11 / WSL2 Workstation | Docker Production Twin (6 GB RAM / 2 vCPUs, `make reset-twin`). Adversarial testing managed by Gemini 4 Neon via DeepInfra `DeepSeek-V4.1-Flash`. |
| **Batch Escape Hatch** | Google Colab High-RAM CPU | Opt-in for >1.5 GB batch scraping/ETL only (`[COMPUTE: COLAB_BATCH]`). Must checkpoint to Drive and terminate via `runtime.unassign()`. |

## 2. Four-Layer Separation of Concerns
1. **Single Source of Truth (Git):** `PROJECT_STATE.yaml` (<=500 tokens) committed before/after every lifecycle step, plus frozen TypeScript/Zod contracts (`src/contracts/{primitives,entities,local-repo,sync-api}.ts`).
2. **One-Way Visual Mirror (Vikunja ~150–250 MB RAM):** Human-facing Kanban board and manual trigger surface. Git updates Vikunja one-way; manual card moves emit webhooks only. Two-way sync scripts are banned.
3. **Deterministic State Machine (`factory_runner.py` & `gatekeeper.py` ~35 MB RAM):** Replaces nested AI daemons. Enforces HMAC webhooks, `hermes-bot` loop exclusion, `bucket_id` array lookup, Two-Strike circuit breakers, SQLite `gate_alerts`, and Telegram mobile sign-off gates. Automated Track A / Track B stages call Gemini over HTTP in a background worker (`GEMINI_API_KEY`, optional `GEMINI_MODEL`). Track A discovery stages 01-07 enable Google Search grounding by default so those write-ups can use current web sources; `GEMINI_WEB_SEARCH` turns that off. Live-search calls use a `32768` output token budget (`GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS`); calls without search stay at `4096`. Transient Gemini errors are retried with backoff; permanent errors fail immediately. A successful stage posts a Vikunja comment and attaches the markdown write-up; the factory still does not move cards. Human gates stay paused for a person.
4. **Stateless, Non-Nested AI Shells:** Isolated Gemini HTTP calls and CLI invocations (`agy -p`, `hermes chat -q`) that exit immediately upon output emission.
5. **Optional per-product tracking:** When `PRODUCT_REPOS_DIR` or `PRODUCT_REPO_MAP` is set, `product_tracker.py` keeps a Git working copy for each product (`PROJECT_STATE.yaml`, `ACTIVITY_LOG.md`, `STATUS.md`, `docs/PRD.md`, `docs/discovery/`, `data/competitor.db`). The canonical field list lives in `schema/PRODUCT_STATE_SCHEMA.yaml` and `docs/DATA_DICTIONARY.md`. `PRODUCT_GIT_SYNC=true` pushes after local commits. A failed push sets `pending_push: true` and does not fail the stage. Stage 02 writes the market landscape. Stage 03 writes structured competitor prices that `competitor_db.py` can ingest. These settings are off by default, so existing deployments stay unchanged.

## 3. VPS Memory Budget (6 GB AlmaLinux VPS)
| Component | Nominal RAM | Peak Ceiling |
| :--- | :--- | :--- |
| Vikunja Core & PostgreSQL 16 | 180 MB | 350 MB |
| `factory_runner` & `gatekeeper` (Python/SQLite) | 35 MB | 60 MB |
| Ephemeral `agy` / `hermes` CLI (max 1–2) | 450 MB | 2,048 MB |
| Caddy Reverse Proxy | 25 MB | 40 MB |
| OS, DirectAdmin, Systemd | 800 MB | 1,100 MB |
| Headroom / Page Cache | ~2,910 MB | ~2,395 MB |

## 4. Pipeline & Guardrails
- **Track A (9-Step Discovery):** Raw Concept -> Market Scan -> ICP -> Unit Economics -> Feasibility -> GTM -> Risk/Legal -> Human Go/No-Go -> Graduated/Archived.
- **Track B (9-Step Delivery):** Intake -> PRD -> Contract Lock -> Human Sign-Off -> Sub-MVP Build Queue (WIP: 2) -> Automated QA (`tsc --noEmit && test:contracts && test:unit`) -> Human Diff/Demo Gate -> Merge & Deploy -> Mandatory Staging Gate Approval & Release.
- **Conditional Adversarial Testing:** Full Docker Twin + DeepInfra `DeepSeek-V4.1-Flash` suite runs when `high_risk: true` or `contract_change: true`.
- **Two-Strike Circuit Breaker:** Strike 1 feeds RTK-filtered failure trace for localized fix; Strike 2 aborts, reverts branch (`HEAD~1`), logs SQLite `gate_alerts`, and sends Telegram escalation.
- **Post-Quantum & Crypto-Agility Baseline:** Node.js 24+ / OpenSSL 3.5+ (`X25519MLKEM768`), managed auth or `ES384`/`ML-DSA` (ban `RS256`/`Ed25519`), all crypto wrapped in `CryptoProvider`.
