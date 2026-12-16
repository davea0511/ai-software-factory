# ADR-004: Conditional Adversarial Testing on WSL2 Docker Twin with DeepSeek-V4.1-Flash (ZDR)

- **Status:** Accepted (2026-12)
- **Context:** Commercial models refuse offensive security tests; running full suites on low-risk PRs wastes budget.
- **Decision:** Run adversarial testing inside local WSL2 Docker Twin (`make reset-twin`) driven by Gemini 4 Neon using `deepseek-ai/DeepSeek-V4.1-Flash` on DeepInfra US ZDR (`Qwen3-Coder-480B` escalation; `MiniMax-M4` banned from offensive suites). Trigger conditionally when `high_risk: true` or `contract_change: true`.
- **Consequences:** Avoids safety refusals and stays within ~$5–$15/mo DeepInfra spend.
