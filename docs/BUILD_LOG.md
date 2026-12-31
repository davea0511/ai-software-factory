# Build Log

Timestamps are Mountain Time (MT, UTC-7). No secrets are recorded here.

## 2026-12-15 (evening MT) — Repo kickoff and Checkpoint 0

Repo kickoff at `30d4654`. Decided on a Tailscale bridge to the VPS (`thetick.tail68a304.ts.net`, SSH key `grokbot-leanative-vps` on port 2200) so factory operations do not depend on David's PC being on.

Ran Checkpoint 0 as a read-only preflight on `thetick`: AlmaLinux 8.10 in an OpenVZ container, kernel 4.18, 6 CPU, 10 GB RAM, no swap, 200 GB disk about 22% used, system Python 3.6.8, Apache/DirectAdmin on ports 80 and 443, Docker not installed. Requested Docker Engine, Compose, overlay2, and TUN from KnownHost.

## 2026-12-16, 9:48 AM – 10:41 AM MT — Docker Engine

KnownHost enabled TUN and installed Docker CE 29.10.2, Compose plugin v5.8.1, and overlay2 after David chose the real Docker Engine over Podman. Verified over SSH.

## 2026-12-16, 1:56 PM – 2:01 PM MT — Tailscale TUN and Checkpoint 1

Switched `tailscaled` from `--tun=userspace-networking` to normal TUN mode (`tailscale0`, `100.112.19.119`, direct link).

Deployed Vikunja v2.8.0 and Postgres 16 from `/srv/factory/vikunja/docker-compose.yml`, bound to `127.0.0.1:3456`, with 200 MB memory caps. Created `factory-admin` and `hermes-bot`; credentials stored mode `0600` under `/srv/factory/secrets/`. Created Track A: Discovery (9 columns) and Track B: Delivery (9 columns, WIP limit 2 on `05. Sub-MVP Build Queue`), removed the default columns, and verified the board across a container restart.

## 2026-12-16, 2:31 PM – 2:36 PM MT — Checkpoint 2, part 1

Disabled Vikunja public registration (`registration_enabled: false`). Confirmed API tokens at `/api/v1/tokens`.

Installed Python 3.11.13 beside the untouched system Python 3.6.8. Built `/srv/factory/venv` with `fastapi`, `uvicorn`, `PyYAML`, `httpx`, and stdlib `sqlite3`. Created `/srv/factory/.env` (mode `0600`, placeholders only), the `hermes` system user, `/srv/factory/data`, `factory-runner.service` (disabled and inactive), `notify-telegram@.service`, and the `OnFailure=` drop-in.

Left Apache untouched so existing DirectAdmin sites stay up. Saved a syntax-checked Apache sample at `/srv/factory/apache/factory-proxy.conf.example`. It is not enabled.

## 2026-12-16, 7:56 PM – 7:58 PM MT — Checkpoint 2, part 2 (Tailscale Serve)

David selected tailnet-only routing and enabled Tailscale Serve plus HTTPS certificates on the `the-austins.com` tailnet.

Configured `tailscale serve` on `https://thetick.tail68a304.ts.net/`: `/` to `127.0.0.1:3456`, and `/webhooks/vikunja` to `http://127.0.0.1:8001/webhooks/vikunja`. Path and query string are preserved. Updated `VIKUNJA_SERVICE_PUBLICURL` to `https://thetick.tail68a304.ts.net/` and verified HTTP 200 over the Let's Encrypt certificate. Apache was not changed.

## 2026-12-16, 8:22 PM – 8:26 PM MT — Checkpoint 3

Installed `healthcheck.sh`, `backup_factory.sh`, and `promote_vps.sh` verbatim into `/srv/factory/bin/` (mode `755`) and created `/srv/factory/backups/local` (mode `700`).

Added `/etc/cron.d/factory`. The 5-minute healthcheck is active and was verified at 8:25 PM MT: a manual run wrote `CRITICAL`, with Vikunja, RAM, and disk passing, and the runner / port 8001 failing as expected because `factory-runner.service` is still disabled. The 3 AM backup cron is commented out pending `age`, `rclone`, `BACKUP_AGE_PUBLIC_KEY`, the `remote-r2` remote, and a live `factory_state.db`.

## 2026-12-16, 11:09 PM MT — Post-Checkpoint-3 Step 1

Opened pull request https://github.com/davea0511/ai-software-factory/pull/1 for David's review (not merged) covering:

- `factory_runner.py` and `gatekeeper.py`, with unit tests for `/healthz`, HMAC (`202` vs `401`/`403`), SQLite init and idempotency, WIP / human-gate behavior, and Telegram `CHANGE_ME` skips.
- `PROJECT_STATE.yaml`, `FACTORY_BUILD.md`, and `docs/runbooks/devops-runbook.md` updated to the as-built VPS, plus the "Post-Launch / Deferred Until System Is Live" checklist.
- This build log.

The runner is not installed on `thetick` by this change. `factory-runner.service` stays disabled until the files are copied in and `.env` placeholders are replaced.

`python3 -m unittest discover -s tests -v`: 22 tests passed (healthz, HMAC 202/401/403, SQLite init and idempotency, WIP and human gates, Telegram placeholder skip, `gatekeeper.py --verify-only`).

## 2026-12-17 (MT) — Checkpoint 4: runner live and live board titles

Telegram alerts are configured on `@leanative_factory_bot` and verified end to end.

The runner is deployed to `/srv/factory/` on `thetick`. `/srv/factory/.env` is populated with the live Vikunja API token, webhook secret, and Telegram settings. Those values are not recorded here. `factory-runner.service` is enabled and active. `/srv/factory/bin/healthcheck.sh` passes (`OK`).

Direct Vikunja → runner webhook delivery is on. Vikunja compose sets `VIKUNJA_OUTGOINGREQUESTS_ALLOWNONROUTABLEIPS: "true"`. A narrow csf rule allows `tcp|in|d=8001|s=172.18.0.0/16`. `FACTORY_BIND_HOST=0.0.0.0`. Port 8001 stays closed to the public internet. Track B webhook #2 points at `http://172.18.0.1:8001/webhooks/vikunja` and was verified live: HTTP 202, valid HMAC, SQLite and git state tracking, and a real Telegram gate alert at 8:05 AM MT.

Pull request https://github.com/davea0511/ai-software-factory/pull/2 aligns all 18 Vikunja column titles in `gatekeeper.py` with the live boards and fixes `bucket_task_count` so the WIP backup count reads `GET /projects/{id}/views/{view}/tasks`. Vikunja v2.8.0 `GET .../buckets` always returns `count: 0`. An empty bucket may omit `tasks`; that counts as zero.

`python3 -m unittest discover -s tests -v`: 23 tests passed.

## 2026-12-22 (MT) — Gemini stage execution

Opened pull request https://github.com/davea0511/ai-software-factory/pull/3 for David's review (not merged) so moving a card into an automated Track A or Track B column runs Gemini instead of only logging the move. Human gates still pause for a person. The webhook still returns HTTP 202 before the model call finishes. Stage output is saved in SQLite and markdown artifacts, and Telegram gets a short summary or an error if `GEMINI_API_KEY` is missing or the API call fails. `.env.example` documents `GEMINI_API_KEY` and `GEMINI_MODEL`.

`python3 -m unittest discover -s tests -v`: 36 tests passed.

## 2026-12-22 (MT) — Gemini retry handling

Opened pull request https://github.com/davea0511/ai-software-factory/pull/4 for David's review (not merged). The factory runner now retries temporary Gemini failures instead of failing a Track A or Track B stage on the first HTTP 503, HTTP 429, timeout, or connection error. Retries use exponential backoff with jitter, honor `Retry-After` when Gemini sends it, and stop immediately on permanent errors such as HTTP 400, 401, 403, or 404. Logs and Telegram alerts name the status or exception type and do not include the API key. Optional `.env` knobs are `GEMINI_MAX_ATTEMPTS`, `GEMINI_RETRY_BASE_DELAY`, and `GEMINI_RETRY_MAX_DELAY`.

`python3 -m unittest discover -s tests -v`: 44 tests passed.

## 2026-12-22 (MT) — Vikunja stage summaries and artifact viewer

Opened pull request https://github.com/davea0511/ai-software-factory/pull/5 for David's review (not merged) so a completed Gemini stage now posts a Vikunja comment headed `Executive Summary` with a bullet outline of 200 words or fewer, links to the full write-up for complete details, attaches the complete raw `.md` file, and can link to a private read-only `/artifacts` viewer. Comment or attachment failures are logged without the API token and named in Telegram; the stage still stays succeeded and the saved file is kept. `backfill_artifact.py` can post an existing artifact, such as card #3 Stage 01, and skips a duplicate comment unless `--force` is set. Deploy needs `ARTIFACTS_PUBLIC_URL`, Tailscale Serve `/artifacts` to `127.0.0.1:8001/artifacts`, and comment plus attachment permissions on the `hermes-bot` token.

`python3 -m unittest discover -s tests -v`: 58 tests passed.

## 2026-12-30 (MT) — Track A live web search

Opened pull request https://github.com/davea0511/ai-software-factory/pull/6 for David's review (not merged) so Track A discovery stages 01-07 call Gemini with Google Search grounding. The runner still uses the existing `GEMINI_API_KEY` and HTTP client. `GEMINI_WEB_SEARCH` defaults to on and can turn search off. `GEMINI_WEB_SEARCH_STAGES` can limit or retarget the stage list. Saved Markdown write-ups append returned source titles and URLs. Track B stays without search unless those stages are named. Retry handling and the Vikunja Executive Summary comment are unchanged. No new Python package is required. Google currently includes 5,000 grounded search queries per month, then bills extra queries.

`python3 -m unittest discover -s tests -v`: 69 tests passed.

## 2026-12-30 (MT) — Live-search Gemini output token budget

Opened pull request https://github.com/davea0511/ai-software-factory/pull/7 for David's review (not merged). Raised `generationConfig.maxOutputTokens` for Gemini calls that use Google Search grounding from `4096` to `32768`. Track A Stage 02 had failed with `Gemini returned no text` because thinking and search used about 5,051 tokens before any write-up. Calls without search stay at `4096`. Optional `/srv/factory/.env` knob: `GEMINI_WEB_SEARCH_MAX_OUTPUT_TOKENS` (default `32768`, allowed `1` to `65536`). After deploy, restart `factory-runner.service` and rerun the failed discovery stage.

`python3 -m unittest discover -s tests -v`: 71 tests passed.

## 2026-12-31 (MT) — Product tracker, Data Dictionary, and Stage 02 pricing analysis

Opened pull request https://github.com/davea0511/ai-software-factory/pull/8 for David's review (not merged). Each product can now keep a Git-synced working copy with `PROJECT_STATE.yaml`, `ACTIVITY_LOG.md`, `STATUS.md`, `docs/PRD.md`, discovery write-ups, and `data/pricing.db`. The canonical field list is in `schema/PRODUCT_STATE_SCHEMA.yaml` and `docs/DATA_DICTIONARY.md`. Pricing is stored as seven commerce scenario arrays: one-time, recurring, tiered, usage-based, hybrid, freemium or trial, and custom quote. Stage 02 now asks Gemini for a competitive pricing analysis with N, low, high, mean, median, optional segment splits, and up to five featured competitors. Optional `.env` knobs are `PRODUCT_REPOS_DIR`, `PRODUCT_GIT_SYNC`, and `PRODUCT_REPO_MAP`. Tracking stays off until a product repo directory or map is set. A failed GitHub push keeps the local commit and sets `pending_push: true`. After deploy, copy `product_tracker.py`, `pricing_db.py`, and the schema file, then restart `factory-runner.service`.

`python3 -m unittest discover -s tests -v`: 92 tests passed.

## 2026-12-31 (MT) — Product tracker sync and Stage 02 pricing fixes

Opened pull request https://github.com/davea0511/ai-software-factory/pull/9 for David's review (not merged). The tracker CLI now loads `/srv/factory/.env` without overriding variables already set. Each action makes one commit, and a successful push leaves local HEAD matching origin. `last_commit_sha` is redefined as the previous content commit because a commit cannot store its own hash. Activity log appends skip only a retried event that carries the same idempotency key. Competitive stats stay split by pricing basis, and a competitor is labeled largest only when a size signal exists. After deploy, copy the updated tracker, pricing, stage executor, and schema files, then restart `factory-runner.service`. Do not rewrite the leanative.com product repo history; one normal sync after deploy writes corrected `PROJECT_STATE.yaml`.

`python3 -m unittest discover -s tests -v`: 99 tests passed.

## 2026-12-31 (MT) — End-of-phase decision gate

Opened pull request https://github.com/davea0511/ai-software-factory/pull/10, stacked on pull request 9, so each Track A stage can pause for David's decision. The selected Gemini model writes a gate memo. David comments `/gate deeper`, `/gate pivot`, `/gate proceed`, or `/gate terminate` on the Vikunja card. A pivot stays a proposal until `/gate approve-pivot`. The feature stays off unless `FACTORY_DECISION_GATE=true`. Card moves need the Vikunja permission `views_buckets_tasks_update`. The Track A webhook also needs `task.comment.created`.

`python3 -m unittest discover -s tests -v`: 107 tests passed.

## 2026-12-31 (MT) — Schema 1.2.0 and gate reasons

Pull request 9 was merged to main. Pull request 10 now targets main and adds schema 1.2.0. Product status is only `in_play`, `on_hold`, `killed`, or `launched`. Gate commands are `/gate deeper`, `/gate pivot`, `/gate approve-pivot`, `/gate reject-pivot`, `/gate proceed`, `/gate hold`, `/gate resume`, and `/gate kill`. Kill, deeper, pivot, and hold need a reason. Stage 02 keeps scan history, tiers competitors, and marks a feature requisite when more than 30 percent of assessed competitors offer it. Existing product repos upgrade with `product_tracker.py migrate`.

`python3 -m unittest discover -s tests -v`: 117 tests passed.

## 2026-12-31 (MT) — Noteworthy features and competitor database

Opened a follow-up after pull request 10 merged. A feature is noteworthy when 30 percent or more of assessed competitors offer it. The report asks David to review whether to match, differentiate, or avoid it. The 80 percent tier is called widespread, with the same review framing. The product database file is `data/competitor.db`. `product_tracker.py migrate` renames an existing `data/pricing.db` with git history kept.

`python3 -m unittest discover -s tests -v`: 118 tests passed.

## 2026-12-31 (MT) — Stage 02 feature trends and matrix

Opened a follow-up after pull request 12 merged. The Stage 02 card lists widespread and noteworthy features with commonality percent. The product report adds a trend table and a competitor-by-feature matrix. Trend lookup uses Wayback snapshots and the selected Gemini model. Google Trends via pytrends did not run reliably here, so that signal is skipped when the library fails. Schema version is 1.4.0.

`python3 -m unittest discover -s tests -v`: 120 tests passed.

## 2026-12-31 (MT) — Market landscape stage and Track A renumber

Opened a follow-up after pull request 13 merged. Track A now has a new Stage 02, Market Landscape and Trends. The old stages 02 through 07 moved to 03 through 08. The human Go/No-Go gate is now 09, and Graduated is 10. Schema version is 1.5.0. Existing product state remaps on migrate. The Vikunja bucket script has a dry run and does not move cards.

`python3 -m unittest discover -s tests -v`: 124 tests passed.

## 2026-12-31 (MT) — Landscape backfill fixes

Opened a follow-up after pull request 14 merged. The landscape parser now accepts the key names Gemini actually returned, the prompt lists the exact keys, the backfill posts the card summary, and a reparse command rebuilds the report from the saved write-up without calling Gemini. Schema version is 1.5.1.
