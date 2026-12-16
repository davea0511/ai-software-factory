# ADR-001: Git-First State with One-Way Vikunja Mirror

- **Status:** Accepted (2026-12)
- **Context:** Two-way sync between a Kanban UI and version control causes state drift, race conditions, and webhook loops.
- **Decision:** Git is the sole canonical source of truth via `PROJECT_STATE.yaml` (<=500 tokens), updated with `pre_effort_utc`, `pre_effort_sha`, `post_effort_utc`, and `post_effort_sha`. Vikunja is a one-way visual mirror and manual trigger board only. Two-way sync scripts are banned. `factory_runner.py` resolves bucket moves via `data.task.buckets` and drops `hermes-bot` events.
- **Consequences:** Auditable, rollbackable state in Git; visual triage in Vikunja/Telegram without state corruption.
