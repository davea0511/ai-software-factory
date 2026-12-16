# AGENTS.md — Standing Rules & Execution Directive (Caveman full)

## 1. PARADIGM & COMPUTE SPLIT
- Mode: deterministic, stateless, zero nested AI daemons.
- Cloud coding lane: Antigravity Remote Agents (GitHub PRs, Gemini 4 Neon/Hydrogen, /swarm). PC off ok.
- VPS factory floor (KnownHost 6GB AlmaLinux): Vikunja, factory_runner.py, gatekeeper.py, webhooks, staging, single-shot `hermes chat -q` only. Max 1-2 concurrent CLI jobs.
- Local WSL2 Docker Twin (6GB RAM / 2 vCPUs): adversarial tests (`make reset-twin`) via DeepInfra `DeepSeek-V4.1-Flash`.
- Colab High-RAM CPU: >1.5GB batch scraping/ETL only (`[COMPUTE: COLAB_BATCH]`). Checkpoint Drive, end `runtime.unassign()`.

## 2. STATE & CONTRACTS
- Git = single source of truth (`PROJECT_STATE.yaml` <=500 tokens). Vikunja = one-way visual mirror only. Ban two-way sync.
- Pre/post effort audit required: record `pre_effort_utc`, `pre_effort_sha`, `post_effort_utc`, `post_effort_sha` in `PROJECT_STATE.yaml`.
- Phase 3 Audit: check PRD vs existing repo modules for gaps/conflicts before contract freeze. Ambiguity -> set `spec_gap_found: true`, halt.
- Frozen contracts (`src/contracts/{primitives,entities,local-repo,sync-api}.ts`): READ-ONLY unless `contract_change: true`.
- Disallowed mutation paths by default: `infra/**`, `contracts/**`, `auth/**`.

## 3. MODEL ROUTING
- Gemini 4 Neon: architecture, contracts, blockers, integration debug. `thinking_level: medium` (default) / `high` (Strike 1 escalation).
- Gemini 4 Hydrogen: isolated diffs, repo wiring, tests. `thinking_level: low` or `medium`.
- Tier 4 (DeepInfra ZDR): `DeepSeek-V4.1-Flash` (adversarial fuzzing/micro-PRs), `Qwen3-Coder-480B` (escalation/synthesis). Review format: `file:line | bug | fix`.
- Aux prototyping: `MiniMax-M4` pinned `reasoning_effort: low|medium` (never `max`; ban from offensive security suites). `GLM-5.4` / `GLM-5.3-Flash` (Z.ai) for cheap UI diffs.

## 4. TOKEN DISCIPLINE
- `caveman-compress` (full register): apply to rules, memory, PM synthesis, `SPEC_HANDOFF.md` (<=600 tokens). NEVER use ultra register. NEVER compress YAML keys, code, TS/Zod types, URLs, or `data-testid` IDs.
- Prefix caching: bit-identical system prompt + frozen schemas before CACHE BREAKPOINT ANCHOR. Zero timestamps/UUIDs before anchor.
- RTK log filter: pipe all build/test commands through `| rtk --max-lines=30 --strip-colors --isolate-failures`. Pass output = `TEST SUITE COMPLETED: PASS`.
- Code nav: AST/ctags/Graphify outlines first; read full file only if modifying.

## 5. 7 BOOLEAN RECOVERY FLAGS
- `high_risk`: auth/crypto/migrations/payments -> force Docker Twin adversarial suite + strict staging gate.
- `contract_change`: allows `src/contracts/**` edit -> invalidate cache, force contract review + adversarial suite.
- `loop_suspected`: repeated/circular diffs -> trip Strike 1.
- `scope_drift`: diff outside allowed paths -> abort, discard out-of-scope edits.
- `spec_gap_found`: missing/ambiguous req -> halt contract freeze, route Tier 2.
- `budget_watch`: >=80% milestone/API burn -> downgrade thinking level, limit branching.
- `needs_human_gate`: pause pipeline, log SQLite `gate_alerts`, send Telegram alert.

## 6. TWO-STRIKE & PREFLIGHT
- Gate command: `npx tsc --noEmit && npm run test:contracts && npm run test:unit`.
- Strike 1: inspect RTK failure trace -> targeted fix -> re-run.
- Strike 2: abort, `git checkout .` / revert `HEAD~1`, log `gate_alerts`, write 5-line escalation summary, wait human sign-off.
- Mandatory preflight before VPS/shell jobs: critique scope, confirm compute tier, check `free -m` (abort if VPS avail <800MB), block ToS risks (no OAuth token proxies on `agy`, no Colab keep-alive loops).

## 7. SECURITY BASELINE
- Target Node 24+ / OpenSSL 3.5+ (`X25519MLKEM768` PQ TLS).
- Managed auth or `ES384` / `ML-DSA` JWT signing; ban `RS256` and `Ed25519`.
- Wrap all crypto/KMS calls in `CryptoProvider` interface with variable-length DB columns.
