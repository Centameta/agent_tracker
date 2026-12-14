PHASE 1 (NOW) — Local Ubuntu
═══════════════════════════════════════
  Paseo daemon (or T3 Code)
  ├── Codex CLI, OpenCode, Goose (agent CLIs)
  ├── nono (Landlock + seccomp sandbox)
  ├── workmux (terminal parallelism, optional)
  ├── projectmem (repo-local failure log)
  └── Laminar (OTLP → ClickHouse)

PHASE 2 (NOW) — Mobile Management
═══════════════════════════════════════
  Paseo mobile app (iOS + Android)
  ├── Full feature parity: agents, diffs, terminals, approvals
  ├── E2E encrypted relay to your Ubuntu daemon
  ├── Voice mode for hands-free task assignment
  └── Zero build effort — install and pair

PHASE 2.5 (Q2-Q3 2027) — Custom Mobile
═══════════════════════════════════════
  Fork Paseo mobile or build on Expo
  ├── Company SSO / SAML
  ├── Custom approval workflows (multi-signer)
  ├── Branded enterprise UX
  └── Deep integration with ADK-Rust action ledger

PHASE 3 (Q3-Q4 2027) — Enterprise Self-Evolving
═══════════════════════════════════════
  ADK-Rust (production-ready) as custom agent layer
  ├── Evolution loop: observe → propose → test → approve → deploy
  ├── Frozen floor: guardrails, tool scopes, identity (untouchable)
  ├── memvid-rs (versioned semantic memory)
  ├── BoxLite / OpenShell (microVM for untrusted evolution)
  ├── Laminar + action ledger (full audit trail)
  └── CI/CD integration for self-modification releases   