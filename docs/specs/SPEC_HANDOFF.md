# SPEC_HANDOFF: Template (<=600 tokens, Caveman full)
status: DRAFT
milestone: M1-VPS-BOOTSTRAP
repo: /srv/projects/repo

## 1. Flags & Boundaries
high_risk: false
contract_change: false
spec_gap_found: false
needs_human_gate: false
ALLOWED_PATHS: []
DISALLOWED_PATHS: ["infra/**", "contracts/**", "auth/**"]

## 2. Frozen Contract References (Read-Only unless contract_change: true)
- src/contracts/primitives.ts
- src/contracts/entities.ts
- src/contracts/local-repo.ts
- src/contracts/sync-api.ts

## 3. Intent & Flow
Describe single bounded task here.

## 4. Acceptance Criteria
- [ ] Criterion 1
- [ ] Criterion 2

## 5. Testing Protocol
If `high_risk: true` OR `contract_change: true`, run DeepSeek-V4.1-Flash adversarial suite on WSL2 Docker Twin; else run `npx tsc --noEmit && npm run test:contracts && npm run test:unit` via RTK filter.
