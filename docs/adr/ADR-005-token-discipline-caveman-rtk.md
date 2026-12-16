# ADR-005: Token Discipline — Caveman Full, RTK Filtering & Prefix Caching

- **Status:** Accepted (2026-12)
- **Context:** Unfiltered test logs, chat histories, and verbose handoffs exhaust context windows and budget.
- **Decision:** Use `caveman-compress` (full register only) on rules, memory, PM synthesis, and `SPEC_HANDOFF.md` (never ultra register; never compress YAML keys, code, TS/Zod types, URLs, or `data-testid`). Pipe builds/tests through `rtk --max-lines=30 --strip-colors --isolate-failures`. Lock bit-identical system prompt + frozen schemas before cache breakpoint anchor. Two-Strike circuit breaker aborts and reverts on Strike 2.
- **Consequences:** ~33–49% reduction on compressed inputs while keeping identifiers exact.
