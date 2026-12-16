# ADR-003: Contract-First Development with Frozen TypeScript & Zod Schemas

- **Status:** Accepted (2026-12)
- **Context:** Manual OpenAPI YAML drifts from code, and silent interface edits break concurrent micro-PRs.
- **Decision:** Lock four TypeScript + Zod v4 contract files before coding: `src/contracts/{primitives,entities,local-repo,sync-api}.ts`. Read-only unless `contract_change: true`. Pre-merge gate: `npx tsc --noEmit && npm run test:contracts && npm run test:unit`.
- **Consequences:** Compile-time types and runtime validation share one source of truth.
