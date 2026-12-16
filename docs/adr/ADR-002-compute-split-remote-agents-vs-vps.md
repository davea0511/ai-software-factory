# ADR-002: Compute Split — Antigravity Remote Agents vs. KnownHost 6 GB VPS

- **Status:** Accepted (2026-12)
- **Context:** Heavy coding loops, headless browsers, and Docker builds on a 6 GB AlmaLinux VPS risk OOM-kills.
- **Decision:** Cloud coding/PRs/swarms run on Antigravity Remote Agents (Google AI Ultra). The KnownHost 6 GB VPS runs persistent services only (Vikunja, `factory_runner.py`, `gatekeeper.py`, webhooks, staging, single-shot `hermes chat -q`). Adversarial tests run on the local WSL2 Docker Twin (6 GB RAM / 2 vCPUs). >1.5 GB batch ETL/scraping uses Google Colab High-RAM CPU (`runtime.unassign()`).
- **Consequences:** VPS stays safely under ~3.6 GB peak; `healthcheck.sh` alerts below 800 MB available RAM.
