# FACTORY_BUILD.md — Grok Bot Execution Entry Point

Always-on factory floor for `ai-software-factory`. The planning baseline in `ARCHITECTURE.md` (6 GB, 4 vCPU, 4 GB swap, Caddy) is **not** the host that was built. Use the as-built facts in this file.

## 1. Read First (In Order)
1. `ARCHITECTURE.md` — topology, dual-state model, track definitions. Host numbers there are the original budget, not `thetick`.
2. `AGENTS.md` — standing rules, recovery flags, preflight.
3. `docs/runbooks/devops-runbook.md` — what is actually running, and how to operate it.
4. `docs/BUILD_LOG.md` — checkpoint log in Mountain Time.
5. This file, including [Post-Launch / Deferred Until System Is Live](#post-launch--deferred-until-system-is-live).

## 2. As-Built VPS (`thetick`)
- Host `thetick`: AlmaLinux 8.10 in an OpenVZ container, kernel 4.18, 6 CPU, 10 GB RAM, **no swap** (OpenVZ limitation), 200 GB disk.
- Docker CE 29.10.2, Compose plugin v5.8.1, overlay2, cgroupfs v1.
- Reverse proxy is **Tailscale Serve** (`https://thetick.tail68a304.ts.net/`, tailnet-only, Let's Encrypt). DirectAdmin/Apache still owns ports 80 and 443 and was not modified. An unused Apache sample sits at `/srv/factory/apache/factory-proxy.conf.example`.
- Serve routes: `/` -> `http://127.0.0.1:3456`, `/webhooks/vikunja` -> `http://127.0.0.1:8001/webhooks/vikunja`.
- Python 3.11.13 is installed beside the untouched system Python 3.6.8. Venv: `/srv/factory/venv` (`fastapi`, `uvicorn`, `PyYAML`, `httpx`; `sqlite3` is stdlib).
- Vikunja v2.8.0 and Postgres 16 from `/srv/factory/vikunja/docker-compose.yml`, bound to `127.0.0.1:3456`, 200 MB memory caps, `registration_enabled: false`. API tokens: `/api/v1/tokens`. Secrets under `/srv/factory/secrets/` mode `0600`.
- System user `hermes` (nologin). `/srv/factory/data` is `hermes:hermes`. `/srv/factory/.env` is mode `0600`, root, placeholders only.
- systemd: `factory-runner.service` (**disabled** until this code is installed and `.env` is real), `notify-telegram@.service`, `OnFailure=` drop-in. Unit contract: `ExecStart=/srv/factory/venv/bin/python3 /srv/factory/factory_runner.py`, `WorkingDirectory=/srv/factory`, `EnvironmentFile=/srv/factory/.env`.
- Ops scripts are installed in `/srv/factory/bin/`. `/etc/cron.d/factory` runs `healthcheck.sh` every 5 minutes. The 3 AM backup line is commented out.

## 3. Hard Constraints
- **Compute split:** cloud agents do repo/PR work. This VPS runs Vikunja, `factory_runner.py`, `gatekeeper.py`, webhooks, staging, and single-shot `hermes chat -q` (max 1–2). No Playwright/Chromium and no heavy image builds.
- **Dual-state:** Git (`PROJECT_STATE.yaml`, <=500 tokens) is canonical. Vikunja is a one-way mirror. `gatekeeper.py` may GET the Vikunja API; it does not write cards back.
- **Memory:** `free -m` before heavy commands. Abort if available RAM is under 800 MB. There is no swap.
- **Secrets:** never commit tokens. Placeholders stay `CHANGE_ME...`. Telegram senders must no-op when the token or chat id is empty or starts with `CHANGE_ME`.
- **Contracts:** `src/contracts/{primitives,entities,local-repo,sync-api}.ts` stay read-only unless `contract_change: true`.
- **Checkpoints:** do not repeat Checkpoints 0–3. They are done. Stop and ask for "Go" before Checkpoint 4, and do not start the deferred list below until the system is live.

## 4. Checkpoints

### Checkpoint 0 — Preflight (done 2026-12-15, evening MT)
Read-only inspection of `thetick`. AlmaLinux 8.10 OpenVZ, 6 CPU, 10 GB RAM, no swap, 200 GB disk about 22% used, system Python 3.6.8, Apache/DirectAdmin on 80/443, Docker not installed yet.

### Checkpoint 1 — Vikunja (done 2026-12-16, 1:56–2:01 PM MT)
Vikunja v2.8.0 + Postgres 16 on `127.0.0.1:3456`. `factory-admin` and `hermes-bot` credentials in `/srv/factory/secrets/` (`0600`). Track A: Discovery (9 columns) and Track B: Delivery (9 columns, WIP limit 2 on `05. Sub-MVP Build Queue`). Default columns removed. Survived a container restart.

### Checkpoint 2 — Python, systemd, Tailscale Serve (done 2026-12-16)
- Part 1 (2:31–2:36 PM MT): public registration off; API tokens confirmed at `/api/v1/tokens`; Python 3.11.13 and `/srv/factory/venv`; `/srv/factory/.env`; `hermes`; `/srv/factory/data`; `factory-runner.service` disabled; `notify-telegram@.service`; `OnFailure=` drop-in. Apache untouched.
- Part 2 (7:56–7:58 PM MT): Tailscale Serve + HTTPS on the `the-austins.com` tailnet. `VIKUNJA_SERVICE_PUBLICURL=https://thetick.tail68a304.ts.net/`. HTTP 200 over Let's Encrypt. Path and query string preserved on the webhook route.

### Checkpoint 3 — Ops scripts and cron (done 2026-12-16, 8:22–8:26 PM MT)
`healthcheck.sh`, `backup_factory.sh`, and `promote_vps.sh` installed in `/srv/factory/bin/` (`755`). `/srv/factory/backups/local` is mode `700`. Health cron verified at 8:25 PM MT: Vikunja, RAM, and disk passed; runner/`8001` failed, which is expected while the unit is disabled. Backup cron left commented out.

### Post-Checkpoint-3 Step 1 — Runner and gatekeeper (this repo; not deployed)
`factory_runner.py` and `gatekeeper.py` live at the repo root so they match the systemd paths once copied to `/srv/factory/`. The unit stays disabled until David replaces `.env` placeholders and installs the files. Do not enable it from a cloud agent.

Board titles the gatekeeper matches (numeric prefix optional, case-insensitive). These follow `ARCHITECTURE.md` plus the confirmed column `05. Sub-MVP Build Queue`. If a live column title differs, say so before Checkpoint 4; unknown titles are stored and not treated as a stage move.

| Track | Columns |
| :--- | :--- |
| A Discovery | `01. Raw Concept`, `02. Market Scan`, `03. ICP`, `04. Unit Economics`, `05. Feasibility`, `06. GTM`, `07. Risk/Legal`, `08. Human Go/No-Go`, `09. Graduated/Archived` |
| B Delivery | `01. Intake`, `02. PRD`, `03. Contract Lock`, `04. Human Sign-Off`, `05. Sub-MVP Build Queue` (WIP 2), `06. Automated QA`, `07. Human Diff/Demo Gate`, `08. Merge & Deploy`, `09. Mandatory Staging Gate Approval & Release` |

Human gates: Track A `08`; Track B `04`, `07`, and `09`. Entering one sets `needs_human_gate`, writes `gate_alerts`, and sends Telegram when the bot is configured.

Repo tests (no VPS required):

```bash
python3 -m unittest discover -s tests -v
```

### Checkpoint 4 — End-to-end smoke (`FEAT-0001`) — waiting for Go
Not started. After the runner is installed and `.env` is real: move `FEAT-0001: Implement Core Health Check Endpoint` on Track B and confirm HMAC -> `202 Accepted` -> `PROJECT_STATE.yaml` commit -> Telegram gate alert.

## Post-Launch / Deferred Until System Is Live

Do not do these as part of bringing the runner up. Do them once Vikunja, the runner, and a real `.env` are in service, then prove a restore before enabling the night backup.

- [ ] Install `age` and `rclone` from upstream releases. They are not in the AlmaLinux 8 or EPEL repos.
- [ ] Generate an `age` keypair. Keep the private key off the VPS. Add `BACKUP_AGE_PUBLIC_KEY` to `/srv/factory/.env`.
- [ ] Configure the `rclone` remote `remote-r2` (or the chosen off-box remote).
- [ ] Update `ops/bin/backup_factory.sh` so the archive includes `/srv/factory/secrets/` along with `/srv/factory/.env`. Before a backup runs, `factory_state.db` must exist and be owned by `hermes`.
- [ ] Guard the Telegram `curl` calls in `ops/bin/healthcheck.sh` and `ops/bin/promote_vps.sh` so a `CHANGE_ME` placeholder (or an empty value) does not call `api.telegram.org`. `promote_vps.sh` runs `docker compose up -d --build`; use that carefully on this VPS (no swap, DirectAdmin neighbors, 200 MB Vikunja caps).
- [ ] Run a backup and a restore test (`age` decrypt, `PRAGMA integrity_check`, scratch Postgres restore, `gatekeeper.py --verify-only`). Only then uncomment `0 3 * * *` in `/etc/cron.d/factory`.
