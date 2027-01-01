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
- Serve routes: `/` -> `http://127.0.0.1:3456`, `/webhooks/vikunja` -> `http://127.0.0.1:8001/webhooks/vikunja`. After this change is deployed, add `/artifacts` -> `http://127.0.0.1:8001/artifacts`.
- Python 3.11.13 is installed beside the untouched system Python 3.6.8. Venv: `/srv/factory/venv` (`fastapi`, `uvicorn`, `PyYAML`, `httpx`; `sqlite3` is stdlib). Gemini stage calls use `httpx` against the Google Generative Language API.
- Vikunja v2.8.0 and Postgres 16 from `/srv/factory/vikunja/docker-compose.yml`, bound to `127.0.0.1:3456`, 200 MB memory caps, `registration_enabled: false`. API tokens: `/api/v1/tokens`. Secrets under `/srv/factory/secrets/` mode `0600`.
- System user `hermes` (nologin). `/srv/factory/data` is `hermes:hermes`. `/srv/factory/.env` is mode `0600`, root-owned, and holds the live Vikunja API token, webhook secret, Telegram settings, and Gemini settings. Those values stay on the VPS. A sample file is `.env.example`.
- systemd: `factory-runner.service` is **enabled and active**. `notify-telegram@.service` and the `OnFailure=` drop-in are installed. Unit contract: `ExecStart=/srv/factory/venv/bin/python3 /srv/factory/factory_runner.py`, `WorkingDirectory=/srv/factory`, `EnvironmentFile=/srv/factory/.env`.
- Direct Vikunja → runner delivery: compose sets `VIKUNJA_OUTGOINGREQUESTS_ALLOWNONROUTABLEIPS: "true"`, csf allows `tcp|in|d=8001|s=172.18.0.0/16`, and `.env` sets `FACTORY_BIND_HOST=0.0.0.0`. Port 8001 stays closed to the public internet. Track B webhook #2 is `http://172.18.0.1:8001/webhooks/vikunja`.
- Ops scripts are installed in `/srv/factory/bin/`. `/etc/cron.d/factory` runs `healthcheck.sh` every 5 minutes. The 3 AM backup line is commented out. `/srv/factory/bin/healthcheck.sh` reports `OK`.

## 3. Hard Constraints
- **Compute split:** cloud agents do repo/PR work. This VPS runs Vikunja, `factory_runner.py`, `gatekeeper.py`, webhooks, staging, and single-shot `hermes chat -q` (max 1–2). No Playwright/Chromium and no heavy image builds.
- **Dual-state:** Git (`PROJECT_STATE.yaml`, <=500 tokens) is canonical. Vikunja is a one-way mirror. `gatekeeper.py` may GET the Vikunja API. After a successful Gemini stage the runner may post a comment and attach the markdown write-up. It does not move cards.
- **Memory:** `free -m` before heavy commands. Abort if available RAM is under 800 MB. There is no swap.
- **Secrets:** never commit tokens. Placeholders stay `CHANGE_ME...`. Telegram senders must no-op when the token or chat id is empty or starts with `CHANGE_ME`.
- **Contracts:** `src/contracts/{primitives,entities,local-repo,sync-api}.ts` stay read-only unless `contract_change: true`.
- **Checkpoints:** Checkpoints 0–3 are done. Checkpoint 4 (runner live, direct webhook, live column titles) is recorded below. The deferred backup list is still open.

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

### Post-Checkpoint-3 Step 1 — Runner and gatekeeper (deployed in Checkpoint 4)
`factory_runner.py` and `gatekeeper.py` live at the repo root and are installed at `/srv/factory/`. `factory-runner.service` is enabled and active.

Board titles the gatekeeper matches (numeric prefix optional, case-insensitive). These are the live Vikunja column titles. `ARCHITECTURE.md` still uses the shorter planning names. Unknown titles are stored and are not treated as a stage move.

| Track | Columns |
| :--- | :--- |
| A Discovery (project 3, view 20) | `01. Raw Concept & Thesis`, `02. Market Landscape & Trends`, `03. Market & Competitor Wide Scan`, `04. Key Differentiator Stress-Test`, `05. ICP & Pain-Point Validation`, `06. Unit Economics & Pricing Stress-Test`, `07. Technical Feasibility & Moat Audit`, `08. Go-to-Market & Distribution Fit`, `09. Risk, Legal & Compliance Gate`, `10. Human Go/No-Go Review Gate`, `11. Graduated to PRD / Archived` |
| B Delivery (project 4, view 24) | `01. Backlog & Idea Intake`, `02. Modular PRD Drafting`, `03. Contract & Schema Lock`, `04. Human Gate: Contract Sign-Off`, `05. Sub-MVP Build Queue` (WIP 2), `06. Automated Verification & QA`, `07. Human Gate: Diff & Demo Review`, `08. Merged & Deployed`, `09. Mandatory Staging Gate Approval & Release` |

Human gates: `10. Human Go/No-Go Review Gate`, `04. Human Gate: Contract Sign-Off`, `07. Human Gate: Diff & Demo Review`, and `09. Mandatory Staging Gate Approval & Release`. Entering one sets `needs_human_gate`, writes `gate_alerts`, and sends Telegram when the bot is configured. The factory does not run Gemini on those columns and does not move a card past them. The backup WIP count calls `GET /projects/{id}/views/{view}/tasks`.

When a card enters an automated Track A or Track B column, `factory_runner.py` still returns HTTP 202, then `stage_executor.py` calls Gemini in the background with `GEMINI_API_KEY` and optional `GEMINI_MODEL` (default `gemini-4-hydrogen`). Track A discovery stages 01-08 also send Gemini's Google Search grounding tool by default, using the same API key, so competitor, pricing, market, and compliance notes can use current web sources. `GEMINI_WEB_SEARCH=false` turns that off. `GEMINI_WEB_SEARCH_STAGES` can narrow or retarget the stage list. Live-search calls send `maxOutputTokens` `32768` by default (`GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS`) so Gemini thinking and search grounding still leave room for the write-up. Calls without search stay at `4096`. Returned source titles and URLs are appended to the saved Markdown. Transient Gemini failures (HTTP 429/503, timeouts, connection errors) are retried with exponential backoff and jitter; `Retry-After` is honored when present. Permanent errors such as HTTP 400/401/403/404 fail immediately. Stage output is stored in SQLite `stage_runs` and as markdown under `ARTIFACTS_DIR` (default: beside `STATE_DB_PATH`). After a successful stage the runner posts a Vikunja comment headed `Executive Summary` with a bullet outline (200 words or fewer), links to the full write-up for complete details when `ARTIFACTS_PUBLIC_URL` is set, and attaches the complete raw `.md` file. `GET /artifacts/{path}` serves that file as read-only HTML. Telegram gets a short summary, or an error alert if the key is missing or the API call fails after retries. Cards are still not moved by the factory. Terminal columns `11. Graduated to PRD / Archived` and `08. Merged & Deployed` do not start a model run.

Optional per-product tracking stays off until `PRODUCT_REPOS_DIR` or `PRODUCT_REPO_MAP` is set. After deploy, copy `product_tracker.py`, `competitor_db.py` and the `pricing_db.py` compatibility shim, and `schema/PRODUCT_STATE_SCHEMA.yaml` with the other factory Python files. Each product working copy lives at `PRODUCT_REPOS_DIR/<slug>` and stores `PROJECT_STATE.yaml`, `ACTIVITY_LOG.md`, `STATUS.md`, `docs/PRD.md`, discovery write-ups, and `data/competitor.db`. `PRODUCT_GIT_SYNC=true` pushes those commits. A GitHub outage leaves `pending_push: true` and does not fail the stage.

Repo tests (no VPS required):

```bash
python3 -m unittest discover -s tests -v
```

### Checkpoint 4 — Runner live (2026-12-17 MT)
`factory-runner.service` is enabled and active on `thetick`. `/srv/factory/.env` holds the live Vikunja API token, webhook secret, and Telegram settings. `/srv/factory/bin/healthcheck.sh` reports `OK`. Telegram alerts use `@leanative_factory_bot` and were verified end to end, including a gate alert at 8:05 AM MT.

Vikunja posts straight to the runner. Compose sets `VIKUNJA_OUTGOINGREQUESTS_ALLOWNONROUTABLEIPS: "true"`. The csf rule is `tcp|in|d=8001|s=172.18.0.0/16`. `.env` sets `FACTORY_BIND_HOST=0.0.0.0`. Port 8001 stays closed to the public internet. Track B webhook #2 is `http://172.18.0.1:8001/webhooks/vikunja` (HTTP 202, valid HMAC, SQLite and git state tracking).

`gatekeeper.py` matches all 18 live column titles. The backup WIP count reads `GET /projects/{id}/views/{view}/tasks` because Vikunja v2.8.0 `GET .../buckets` always returns `count: 0`. An empty bucket may omit `tasks`; that counts as zero.

## Post-Launch / Deferred Until System Is Live

The runner and a real `.env` are in service. These items are still open. Prove a restore before enabling the night backup.

- [ ] Install `age` and `rclone` from upstream releases. They are not in the AlmaLinux 8 or EPEL repos.
- [ ] Generate an `age` keypair. Keep the private key off the VPS. Add `BACKUP_AGE_PUBLIC_KEY` to `/srv/factory/.env`.
- [ ] Configure the `rclone` remote `remote-r2` (or the chosen off-box remote).
- [ ] Update `ops/bin/backup_factory.sh` so the archive includes `/srv/factory/secrets/` along with `/srv/factory/.env`. Before a backup runs, `factory_state.db` must exist and be owned by `hermes`.
- [ ] Guard the Telegram `curl` calls in `ops/bin/healthcheck.sh` and `ops/bin/promote_vps.sh` so a `CHANGE_ME` placeholder (or an empty value) does not call `api.telegram.org`. `promote_vps.sh` runs `docker compose up -d --build`; use that carefully on this VPS (no swap, DirectAdmin neighbors, 200 MB Vikunja caps).
- [ ] Run a backup and a restore test (`age` decrypt, `PRAGMA integrity_check`, scratch Postgres restore, `gatekeeper.py --verify-only`). Only then uncomment `0 3 * * *` in `/etc/cron.d/factory`.
