# Software Factory Ops & DevOps Runbook

Lean operational standards for the 6 GB KnownHost AlmaLinux VPS (4 vCPUs, 4 GB NVMe swap).

## 1. Observability & Silent-Failure Alerting
- Systemd `OnFailure=notify-telegram@%n.service` drop-in on `factory-runner.service`.
- 5-minute stateful cron (`*/5 * * * * /srv/factory/bin/healthcheck.sh >/dev/null 2>&1`): checks `factory-runner.service`, Vikunja (`:3456/api/v1/info`), webhook port (`:8001/healthz`), available RAM (`< 800 MB`), and disk (`> 85%`). Alerts Telegram only on OK <-> CRITICAL transitions.

## 2. Backups, Disaster Recovery & Secrets Rotation
- Nightly encrypted cron (`0 3 * * * /srv/factory/bin/backup_factory.sh >/dev/null 2>&1`): safe SQLite `.backup` of `factory_state.db`, Vikunja Postgres `pg_dump`, `/srv/factory/.env`, encrypted with `age`, pushed off-VPS via `rclone`, 14-day local retention.
- Quarterly restore drill: decrypt with offline `age` key, `PRAGMA integrity_check;`, test Postgres restore in scratch container, dry-run `gatekeeper --verify-only`.
- Rotate every 90 days: `VIKUNJA_API_TOKEN`, `VIKUNJA_WEBHOOK_SECRET`, `DEEPINFRA_API_KEY`, `ZAI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `MINIMAX_API_KEY` in `/srv/factory/.env` then `systemctl restart factory-runner.service`.

## 3. CI/CD Promotion (Stage 09)
- **VPS Containers:** `ops/bin/promote_vps.sh <repo_path> <service_dir> <health_url>` (pulls `main`, rebuilds, waits 15s, checks HTTP 200, auto-rolls back to previous SHA on failure).
- **Static / Edge Sites:** Push to `main` triggers Cloudflare Pages/Workers deployment via GitHub Actions with Telegram notification.
