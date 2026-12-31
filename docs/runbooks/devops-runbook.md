# Software Factory Ops & DevOps Runbook

Operations for `thetick`: AlmaLinux 8.10 OpenVZ, kernel 4.18, 6 CPU, 10 GB RAM, no swap (OpenVZ), 200 GB disk. Docker CE 29.10.2, Compose v5.8.1, overlay2, cgroupfs v1.

Planning notes that mention a 6 GB box, NVMe swap, or Caddy are stale. Apache/DirectAdmin still owns 80/443 and must stay untouched. Ingress is Tailscale Serve on `https://thetick.tail68a304.ts.net/` (tailnet-only, Let's Encrypt).

| Public path | Upstream |
| :--- | :--- |
| `/` | `http://127.0.0.1:3456` (Vikunja) |
| `/webhooks/vikunja` | `http://127.0.0.1:8001/webhooks/vikunja` (`factory_runner.py`) |
| `/artifacts` | `http://127.0.0.1:8001/artifacts` (read-only markdown viewer; add this Serve route at deploy) |

Deferred work, including backup encryption and the Telegram placeholder guards in the shell scripts, is the checklist [Post-Launch / Deferred Until System Is Live](../../FACTORY_BUILD.md#post-launch--deferred-until-system-is-live). The runner is in service. That checklist is still open, and the night backup stays commented out.

## 1. What is installed
- Vikunja v2.8.0 + Postgres 16 in `/srv/factory/vikunja/docker-compose.yml`, `127.0.0.1:3456`, 200 MB memory caps, public registration off. Tokens are issued at `/api/v1/tokens`. Account material is in `/srv/factory/secrets/` (`0600`).
- Python 3.11.13 and `/srv/factory/venv`. System Python 3.6.8 is unchanged.
- `hermes` is a nologin system user. `/srv/factory/data` is `hermes:hermes` (SQLite and Gemini artifacts live here). `/srv/factory/.env` is `0600` and root-owned. It holds the live Vikunja API token, webhook secret, Telegram settings, and Gemini settings. Those values stay on the VPS. Copy `.env.example` when building a new host.
- `factory-runner.service` is **enabled and active**. `factory_runner.py` and `gatekeeper.py` are installed in `/srv/factory/`. `notify-telegram@.service` and the `OnFailure=` drop-in are installed.
- Unit contract: `ExecStart=/srv/factory/venv/bin/python3 /srv/factory/factory_runner.py`, `WorkingDirectory=/srv/factory`, `EnvironmentFile=/srv/factory/.env`. The process must run as `hermes` so it can create `/srv/factory/data/factory_state.db`.
- `/srv/factory/bin/` holds `healthcheck.sh`, `backup_factory.sh`, and `promote_vps.sh` (`755`). `/srv/factory/backups/local` is `700`.

Redeploy from this repo after a code change (leave the unit stopped if a secret still starts with `CHANGE_ME`):

```bash
install -o hermes -g hermes -m 0755 factory_runner.py gatekeeper.py stage_executor.py backfill_artifact.py product_tracker.py competitor_db.py pricing_db.py feature_trends.py landscape_stage.py differentiator_stage.py migrate_track_a_buckets.py decision_gate.py /srv/factory/
mkdir -p /srv/factory/schema /srv/factory/repos
install -o hermes -g hermes -m 0644 schema/PRODUCT_STATE_SCHEMA.yaml /srv/factory/schema/PRODUCT_STATE_SCHEMA.yaml
chown hermes:hermes /srv/factory/schema /srv/factory/repos
systemctl enable --now factory-runner.service
```

`hermes` needs a non-interactive git identity and write access to `REPO_ROOT` (`/srv/projects/repo`) because stage moves commit only `PROJECT_STATE.yaml`.

## 2. Environment

`/srv/factory/.env` is loaded by systemd. The Python process does not read that file itself. Empty values and values that start with `CHANGE_ME` are placeholders.

| Variable | Role |
| :--- | :--- |
| `VIKUNJA_WEBHOOK_SECRET` | HMAC-SHA256 key for `X-Vikunja-Signature` (hex of the raw body). Unusable secret -> HTTP 401. |
| `VIKUNJA_API_URL` | API root, e.g. `http://127.0.0.1:3456/api/v1`. Bearer token. Reads for gates; comments and attachments after a successful stage. |
| `VIKUNJA_API_TOKEN` | `Authorization: Bearer` for Vikunja v2.8.0. The `hermes-bot` token needs comment and attachment permissions. |
| `STATE_DB_PATH` | Default `/srv/factory/data/factory_state.db`. |
| `REPO_ROOT` | Default `/srv/projects/repo`. |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Skipped by `gatekeeper.py` when empty or `CHANGE_ME...`. |
| `HERMES_BOT_USERNAME` | Default `hermes-bot`. Those events return 202 and are not applied. |
| `GEMINI_API_KEY` | Google Gemini API key for automated stage work. Empty or `CHANGE_ME...` skips the model call, records a failed `stage_runs` row, and sends a Telegram error when Telegram is configured. |
| `GEMINI_MODEL` | Optional. Default `gemini-4-hydrogen`. |
| `GEMINI_MAX_ATTEMPTS` | Optional. Default `4`. Total Gemini tries for one stage, including the first call. |
| `GEMINI_RETRY_BASE_DELAY` | Optional. Default `1` second. First backoff ceiling before jitter. |
| `GEMINI_RETRY_MAX_DELAY` | Optional. Default `16` seconds. Caps backoff and `Retry-After`. |
| `GEMINI_WEB_SEARCH` | Optional. Default `true`. When on, Track A discovery stages 01-07 call Gemini with Google Search grounding so the write-up can use current web facts. Set `false` to disable. Uses the existing `GEMINI_API_KEY`. No extra package install. |
| `GEMINI_WEB_SEARCH_STAGES` | Optional stage titles, separated by commas, semicolons, or `|`. Empty keeps the Track A discovery default. Use this to turn search on for fewer stages, or to add a Track B stage. |
| `GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS` | Optional. Default `32768`. Output token budget for Gemini calls that use Google Search grounding. Thinking and search count against this budget. Calls without search stay at `4096`. Allowed range is `1` to `65536`. |
| `ARTIFACTS_DIR` | Optional. Default is an `artifacts` folder beside `STATE_DB_PATH`. |
| `ARTIFACTS_PUBLIC_URL` | Optional tailnet URL for `/artifacts`, e.g. `https://thetick.tail68a304.ts.net:8443/artifacts`. Empty or `CHANGE_ME` omits the card link. `ARTIFACTS_BASE_URL` is an alias. |
| `PRODUCT_REPOS_DIR` | Optional. When set, card moves and stage runs update a per-product Git working copy under this directory. Default CLI root is `/srv/factory/repos`. Empty leaves tracking off. |
| `PRODUCT_GIT_SYNC` | Optional. Default `false`. When `true`, the product tracker pushes after each local commit. A failed push keeps the local commit and sets `pending_push: true`. |
| `PRODUCT_REPO_MAP` | Optional JSON object or `task:slug` pairs that map a Vikunja task id or identifier to a product slug. |
| `FACTORY_ENV_FILE` | Optional. The `product_tracker.py` CLI loads this file, default `/srv/factory/.env`, without overriding variables already set in the environment. |
| `FACTORY_DECISION_GATE` | Optional. Default `false`. When `true`, Track A stages write a Gemini gate memo and wait for a `/gate` comment. |
| `COMPETITOR_LARGE_CAP` | Optional. Default `20`. Maximum large or well-known competitors kept in a Stage 03 scan. |
| `COMPETITOR_SMALL_CAP` | Optional. Default `20`. Maximum smaller competitors kept in a Stage 03 scan. |
| `FEATURE_NOTEWORTHY_THRESHOLD_PCT` | Optional. Default `30`. A feature is noteworthy when prevalence is at or above this percent. `FEATURE_REQUISITE_THRESHOLD_PCT` is still read if the new name is unset. |
| `FEATURE_WIDESPREAD_THRESHOLD_PCT` | Optional. Default `80`. Prevalence at or above this percent is widespread. `FEATURE_TABLE_STAKES_THRESHOLD_PCT` is still read if the new name is unset. |
| `FEATURE_TREND_LOOKUP` | Optional. Default `true`. When `true`, Stage 03 checks feature trends with a time budget. Stage 02 may reuse the same Wayback lookup when a factor trend is Unknown. Set `false` to skip the lookups. |
| `FEATURE_TREND_MAX_LOOKUPS` | Optional. Default `12`. Maximum Wayback lookups in one Stage 02 trend pass. |
| `FEATURE_TREND_TIMEOUT_SEC` | Optional. Default `8`. Timeout for one trend network call. |
| `FEATURE_TREND_BUDGET_SEC` | Optional. Default `45`. Total time budget for one trend pass. |
| Track A bucket migrate | Dry run: `/srv/factory/venv/bin/python /srv/factory/migrate_track_a_buckets.py`. Apply with `--apply`. It renames buckets and inserts `04. Key Differentiator Stress-Test`. It does not move cards. If the token gets HTTP 401 on bucket writes, set `VIKUNJA_DB_CONTAINER` and re-run with `--apply --db-fallback`. System `python3` on the VPS is 3.6.8; use the venv interpreter. |
| Product migrate | `/srv/factory/venv/bin/python /srv/factory/product_tracker.py migrate --slug leanative-com`. Remaps old stage titles and adds the new Stage 02 as not run. |
| Landscape backfill | `/srv/factory/venv/bin/python /srv/factory/product_tracker.py backfill-landscape --slug leanative-com`. Runs the new stage later without moving the card backward. |
| Landscape reparse | `/srv/factory/venv/bin/python /srv/factory/product_tracker.py reparse-landscape --slug leanative-com`. Rebuilds the landscape report and database from the saved write-up. It does not call Gemini. If the raw write-up was not saved, the command says so. |
| Differentiator backfill | `/srv/factory/venv/bin/python /srv/factory/product_tracker.py backfill-differentiator --slug leanative-com`. Runs Stage 04 later without moving the card, and posts the card summary when Vikunja is configured. |
| `FACTORY_BIND_HOST` / `FACTORY_BIND_PORT` | Code default `127.0.0.1` and `8001`. On `thetick`, `.env` sets `FACTORY_BIND_HOST=0.0.0.0`. Port 8001 stays closed to the public internet. The csf rule is `tcp|in|d=8001|s=172.18.0.0/16` (Docker bridge only). |

Webhook results: missing signature or unusable secret -> **401**; signature present but wrong -> **403**; verified event -> **202** (duplicates and `hermes-bot` included). `GET /healthz` returns `{"status":"ok","service":"factory_runner"}`.

Vikunja compose sets `VIKUNJA_OUTGOINGREQUESTS_ALLOWNONROUTABLEIPS: "true"` so the container can reach the host. Track B webhook #2 posts to `http://172.18.0.1:8001/webhooks/vikunja`. That delivery was verified live (HTTP 202, valid HMAC). Tailscale Serve still publishes `/webhooks/vikunja` on the tailnet for the same runner port.

Kanban position comes from `data.task.buckets`, not `task.bucket_id` (that field stays 0 on a column move). A positive bucket `limit` overrides the built-in WIP cap of 2 on `05. Sub-MVP Build Queue`. With a token, the backup count is `GET /projects/{id}/views/{view}/tasks` (`GET .../buckets` reports `count: 0` on Vikunja v2.8.0). An empty bucket may omit `tasks`; that counts as zero. With no API token, the cap uses SQLite tasks the runner has already seen, which under-counts until the board has been observed or the token is set.

Stage commits write `pre_effort_sha` as the parent HEAD, then a follow-up commit stores that first commit in `post_effort_sha`. A commit cannot contain its own hash. `HEAD~1` is the stage change.

Automated stages run Gemini after the webhook returns 202, so Vikunja is not held open for the model call. Track A discovery stages 01-08 also enable Gemini Google Search grounding by default, so market, competitor, pricing, and compliance write-ups can use current web sources. Those live-search calls use a `32768` output token budget so Gemini thinking and search still leave room for the write-up. Calls without search stay at `4096`. Returned source titles and URLs are appended to the saved Markdown as a `Sources` section. Track B stays without search unless `GEMINI_WEB_SEARCH_STAGES` names those columns. Temporary Gemini outages (HTTP 429/503, timeouts) are retried with backoff; auth, bad-request, and invalid-model errors fail immediately. Logs and Telegram alerts name the HTTP status or exception type and never include the API key. Human gates stay paused for a person. The runner does not advance a card into or past `10. Human Go/No-Go Review Gate`, `04. Human Gate: Contract Sign-Off`, `07. Human Gate: Diff & Demo Review`, or `09. Mandatory Staging Gate Approval & Release`. After a successful automated stage, the runner posts a Vikunja comment headed `Executive Summary: {identifier} — {stage}` with a 200-word bullet outline, then attaches the raw `.md` file. If `ARTIFACTS_PUBLIC_URL` is set, the comment says to read the full write-up for complete details and links to `GET /artifacts/...`. The comment also notes that the complete raw Markdown file is attached. A Vikunja comment or attachment failure is logged and named in Telegram; the stage still stays succeeded and the artifact file is kept. Telegram names the next column; a person still moves the card. `hermes-bot` events are ignored, so those writes do not loop.

`GET /artifacts/{path}` serves a saved `.md` file as HTML. `?raw=1` returns the markdown as `text/plain`. Paths that escape `ARTIFACTS_DIR`, non-`.md` files, and missing files are rejected.

To backfill an existing write-up, for example card #3 Stage 01:

```bash
set -a && source /srv/factory/.env && set +a
/srv/factory/venv/bin/python3 /srv/factory/backfill_artifact.py \
  --task-id 3 \
  --artifact /srv/factory/data/artifacts/track-a/<ident>/01.-raw-concept---thesis.md
```

Without `--force`, the script skips a comment or attachment that is already on the card.

Dry-run after a restore (no commit, no Telegram):

```bash
set -a && source /srv/factory/.env && set +a
/srv/factory/venv/bin/python3 /srv/factory/gatekeeper.py --verify-only
```

Repo tests, from a checkout with the venv packages installed:

```bash
python3 -m unittest discover -s tests -v
```

## 3. Observability
- `OnFailure=notify-telegram@%n.service` is attached to `factory-runner.service`.
- `/etc/cron.d/factory` runs `*/5 * * * * /srv/factory/bin/healthcheck.sh`. The script checks the systemd unit, Vikunja `127.0.0.1:3456/api/v1/info`, `127.0.0.1:8001/healthz`, available RAM under 800 MB, and disk over 85%. It alerts only on OK <-> CRITICAL transitions.
- The runner is active. `/srv/factory/bin/healthcheck.sh` reports `OK`. The 8:25 PM MT Checkpoint 3 run was `CRITICAL` only while the unit was still disabled. That state has since flipped to `OK`.
- `healthcheck.sh` still `curl`s Telegram whenever it decides to notify. It does **not** yet ignore `CHANGE_ME`. That guard is on the deferred checklist. With placeholder credentials the `curl` fails closed (`|| true`) and does not page anyone.

## 4. Backups
The 3 AM line in `/etc/cron.d/factory` is **commented out**. `backup_factory.sh` is installed but must not be scheduled until `age`, `rclone`, `BACKUP_AGE_PUBLIC_KEY`, the `remote-r2` remote, and a real `factory_state.db` owned by `hermes` are in place. The script today archives a SQLite `.backup`, a Vikunja `pg_dump`, and `/srv/factory/.env`. It does not yet archive `/srv/factory/secrets/`. Both gaps are on the deferred checklist.

Rotation every 90 days, after the runner is live: `VIKUNJA_API_TOKEN`, `VIKUNJA_WEBHOOK_SECRET`, `GEMINI_API_KEY`, `DEEPINFRA_API_KEY`, `ZAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `MINIMAX_API_KEY` in `/srv/factory/.env`, then `systemctl restart factory-runner.service`.

Quarterly restore drill: decrypt with the offline `age` key, `PRAGMA integrity_check`, restore Postgres into a scratch container, then `gatekeeper.py --verify-only`.

## 5. Promotion
`ops/bin/promote_vps.sh <repo_path> <service_dir> <health_url>` fast-forwards `main`, runs `docker compose up -d --build`, waits 15 seconds, expects HTTP 200, and rolls back to the previous SHA on failure.

Use it carefully on this VPS. There is no swap, Apache/DirectAdmin shares the box, and Vikunja is capped at 200 MB. A `--build` is a real image build. The script sends Telegram when both variables are non-empty; it does **not** yet treat `CHANGE_ME` as unset. That guard is deferred with the healthcheck change.
