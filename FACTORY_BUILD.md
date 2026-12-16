# FACTORY_BUILD.md — Grok Bot Execution Entry Point

You are setting up the always-on factory floor on Dave Austin's **KnownHost 6 GB AlmaLinux VPS** (4 vCPUs, 4 GB NVMe swap).

## 1. Read First (In Order)
1. `ARCHITECTURE.md` — System topology, 4-tier split, memory caps, dual-state model.
2. `AGENTS.md` — Standing rules, Caveman full compression, preflight guardrails, 7 recovery flags.
3. `docs/runbooks/devops-runbook.md` — Monitoring, nightly backups, secrets rotation, Stage 09 promotion.

## 2. Hard Constraints (Do NOT Violate)
- **Compute Split:** Antigravity Remote Agents (Google AI Ultra) handle cloud coding/PRs. This VPS **only** runs persistent services: Vikunja, `factory_runner.py`, `gatekeeper.py`, webhooks, live staging, and single-shot `hermes chat -q` (max 1–2 concurrent CLI jobs).
- **Dual-State:** Git (`PROJECT_STATE.yaml` <=500 tokens) is the sole source of truth. Vikunja is a **one-way visual mirror** only. Ban two-way sync scripts.
- **Contracts:** Frozen TypeScript/Zod v4 (`src/contracts/{primitives,entities,local-repo,sync-api}.ts`). Do not rewrite as YAML.
- **Safety:** Check `free -m` before any heavy command (abort if available RAM < 800 MB). Never run Playwright/Chromium or heavy Docker builds on this VPS.
- **Keep Me Posted:** Execute strictly in the checkpoints below. **STOP and ask for "Go" after each checkpoint**, and report any errors or surprises immediately.

## 3. Execution Checkpoints

### Checkpoint 0 — Preflight Inspection
Inspect the VPS (`free -m`, `df -h`, `docker --version`, `git --version`, `python3 --version`) and summarize current state before changing anything. Wait for "Go".

### Checkpoint 1 — Vikunja & Bot Account
- Deploy Vikunja via docker-compose on `127.0.0.1:3456`.
- Create the `hermes-bot` service user for webhook loop exclusion.
- Import Track A (9-step Discovery) and Track B (9-step Delivery) buckets with WIP limit 2 on `05. Sub-MVP Build Queue`.
- Wait for "Go".

### Checkpoint 2 — Environment, Python Services & Systemd
- Verify Python venv (`fastapi`, `uvicorn`, `pyyaml`, `httpx`) and `sqlite3`.
- Prepare `/srv/factory/.env` (`chmod 0600`) with placeholder keys for Dave to populate directly on the VPS (do NOT ask for real secrets in chat).
- Install `factory-runner.service`, `notify-telegram@.service`, and the `OnFailure=` drop-in override.
- Configure Caddy reverse proxy routing `/webhooks/vikunja` -> `127.0.0.1:8001` and `/*` -> `127.0.0.1:3456`.
- Wait for "Go".

### Checkpoint 3 — Ops Scripts & Cron
- Install `ops/bin/healthcheck.sh` -> `/srv/factory/bin/healthcheck.sh` (cron `*/5 * * * *`).
- Install `ops/bin/backup_factory.sh` -> `/srv/factory/bin/backup_factory.sh` (cron `0 3 * * *`).
- Install `ops/bin/promote_vps.sh` -> `/srv/factory/bin/promote_vps.sh`.
- Set `chmod +x` and run `healthcheck.sh` once to verify output.
- Wait for "Go".

### Checkpoint 4 — End-to-End Smoke Test (`FEAT-0001`)
- Run Track B smoke test card (`FEAT-0001: Implement Core Health Check Endpoint`) to verify HMAC webhook -> `202 Accepted` -> `PROJECT_STATE.yaml` commit -> Telegram gate alert.
