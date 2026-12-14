# Local Ubuntu Coding Agent Platform: 3-Phase Roadmap

This roadmap outlines how to run coding agents locally on Ubuntu today, connect them to a mobile control app in Phase 2, and scale into a self-evolving, self-fixing company software platform in Phase 3.

## 1. Platform Audit Summary & Stack Adjustments

Before building, apply these verified updates to the tool lists in your audit files:

| Tool / Component | Verified Status & Action |
| :--- | :--- |
| **T3 Code** (`pingdotgg/t3code`) | MIT-licensed control plane driving local CLIs (Codex, Claude Code, OpenCode, Antigravity, ACP) across Ubuntu desktop/CLI, web, and iOS/Android apps over Tailscale or T3 Connect. Change default `Full access` permission mode to `Supervised` on first run. |
| **Codex CLI** (`openai/codex`) | Single static Rust binary with Linux Landlock support; install `bubblewrap` on Ubuntu for project-folder sandboxing. |
| **workmux** (`raine/workmux`) | Rust CLI pairing `tmux`/`Zellij` windows with isolated git worktrees and one-command merge cleanup. |
| **nono** (`nolabs-ai/nono`) | Unprivileged Rust binary enforcing Linux Landlock/seccomp, cryptographic audit logs, and file rollback. |
| **memvid-core** vs. **memvid-rs** | `memvid/memvid` deprecated v1 QR-video storage in favor of `.mv2` Smart Frames (`memvid-core`). Prefer `memvid-core` over `AllenDang/memvid-rs` (which targets v1). |
| **Paseo** (`getpaseo/paseo`) & **Happy** (`slopus/happy`) | Active open-source harnesses (Apache-2.0 / MIT) with Linux daemons, E2E-encrypted relays, and iOS/Android apps. |
| **OpenHands Agent Canvas** | Supports Slack, GitHub, and Linear triggers, ACP agents (Codex, OpenCode, Claude Code), and Docker/VM backends. |
| **AutoGen / Daytona / Vibe Kanban / Helicone** | AutoGen archived (Nov 2026 -> Microsoft Agent Framework); Daytona OSS archived at `v0.190.0` (fork: Nightona); Vibe Kanban sunsetting hosted service -> community Apache-2.0; Helicone in maintenance mode (Mintlify). |
| **killi / amux / Prometeu** | `killi` is Apple Silicon only (skip on Ubuntu); `amux` is Python + tmux (not Rust); `Prometeu` supports Linux `x86_64` via `.AppImage`. |

## 2. Target 3-Phase Architecture

The key architectural decision is separating **interactive local worktrees** (`workmux` or `T3 Code`) from an always-on **headless Linux Agent Daemon** (`T3 Code t3 serve`, `Paseo`, or `ADK-Rust`) that serves both your mobile client and company CI/issue webhooks.

| Layer | Phase 1: Ubuntu Local | Phase 2: Mobile Control | Phase 3: Company Self-Evolution |
| :--- | :--- | :--- | :--- |
| **Triggers & UI** | Terminal (`tmux` / `workmux`) or **T3 Code** (`.deb` / Web) | **T3 Code** / **Paseo** / **Happy** iOS & Android apps, or Custom Expo | GitHub, Linear, Sentry, Datadog webhooks |
| **Orchestration** | `workmux` or **T3 Code** (git worktrees + threads) | `t3 serve` / Paseo / `ADK-Rust` daemon + checkpoints | OpenHands Agent Canvas or `ADK-Rust` fleet |
| **Worker Harness** | Codex CLI, OpenCode, Goose | Codex CLI, OpenCode, ACP workers | Multi-agent roles (triage, coder, reviewer) |
| **Sandbox & Secrets** | `nono` (Landlock) + `bubblewrap` | `nono` + `Supervised` mode / `1Password op` / HITL push | NVIDIA OpenShell / BoxLite / OpenSandbox KVM |
| **Memory & Rules** | `projectmem` (`.projectmem/` + MCP) | Shared session state + checkpoints | `projectmem` + `Mem0`/`Graphiti` + `SKILL.md` loop |
| **Observability** | Local logs / Laminar | Laminar OTLP traces + status stream | Laminar Signals / Langfuse CI/CD eval gates |

## 3. Phase 1: Local Ubuntu Coding Agent Stack (Week 1)

**Goal:** Run parallel coding agents on Ubuntu without branch collisions or host credential exposure.

### Step 1.1 — Install Core Dependencies & Worker Agents

```bash
# 1. System prerequisites for sandboxing and terminal multiplexing
sudo apt update && sudo apt install -y curl git tmux bubblewrap

# 2. Install Codex CLI (Rust binary) and/or OpenCode / Goose
curl -fsSL https://chatgpt.com/codex/install.sh | sh
# Optional: Goose (AAIF Rust MCP agent)
curl -fsSL https://github.com/aaif-goose/goose/releases/download/stable/download_cli.sh | bash

# 3. Install workmux (terminal-first git worktrees + tmux windows)
cargo install workmux

# 4. Optional GUI/Server Control Plane: T3 Code (Ubuntu CLI + background service)
curl -fsSL https://t3.codes/install.sh | sh
# Or install the .deb from GitHub Releases: sudo apt install ./T3-Code-*.deb

# 5. Install projectmem (repo-local failure log & MCP server)
pipx install projectmem
```

### Step 1.2 — Configure Kernel Sandboxing (`nono`) & Permission Modes

Install `nono` (`nolabs-ai/nono`) and pull or initialize a profile so agents cannot access `~/.ssh`, cloud keys, or directories outside the active worktree:

```bash
# Search and pull a reviewed profile, or initialize a custom local profile
nono profile init local-dev --extends nolabs-ai/pi
nono run --profile local-dev -- codex
```

If using **T3 Code** on Ubuntu, immediately open **Settings → Threads** and switch the default permission mode from `Full access` to **`Supervised`** (or `Auto` for trusted repos) before launching tasks.

### Step 1.3 — Wire Up Parallel Worktrees & Repo Memory

Initialize `projectmem` and `workmux` in each repository:

```bash
cd /path/to/your-repo
pjm init --agent codex
workmux init
```

Example `.workmux.yaml` layout for parallel isolated agents:

```yaml
base_branch: auto
files:
  symlink:
    - node_modules
    - .venv
  copy:
    - .env.local
panes:
  - command: nono run --profile local-dev -- codex
    focus: true
  - command: git status
    split: horizontal
```

- Start a task in an isolated terminal worktree: `workmux add feat-auth` (or start a worktree thread directly inside T3 Code)
- Merge and clean up worktree + branch + tmux window: `workmux merge`

## 4. Phase 2: Mobile App to Trigger & Manage Linux Agents (Weeks 2–4)

**Goal:** Trigger tasks, monitor progress, review diffs, and approve sensitive actions from your phone while agents run on your Ubuntu machine.

### Option A — Fastest Path: Adopt or Fork T3 Code, Paseo, or Happy

Before writing a custom mobile client from scratch, validate your workflow using an open-source daemon + mobile app:

- **T3 Code (`pingdotgg/t3code`, MIT):** Run `t3 serve` (or `t3 service install` for a background systemd/service setup) and `t3 up` on Ubuntu, then pair the official **iOS / Android app** over your local network, **Tailscale**, or **T3 Connect**. You can switch models mid-thread (e.g., hand off from Claude to Codex), review diffs, commit/PR, and securely pass credentials via `request_secret` / `1Password op` without secrets entering the chat transcript.
- **Paseo (`getpaseo/paseo`, Apache-2.0):** Install `@getpaseo/cli` on Ubuntu to run the local daemon (WebSocket API + MCP + git worktrees) and connect via the iOS/Android app over an encrypted relay with zero open firewall ports.
- **Happy (`slopus/happy`, MIT):** Pair your Ubuntu terminal/desktop with the native Swift/Kotlin mobile apps via QR code to steer Codex, Claude Code, or OpenCode sessions remotely.

### Option B — Custom Mobile App Architecture

If you build your own mobile app (or fork T3 Code / Paseo under your own branding), avoid streaming raw terminal PTYs as your primary interface. Build around structured task states:

1. **Private Transport:** Connect the mobile app to your Ubuntu host over **Tailscale** (or WireGuard) rather than exposing public ports.
2. **Stateful Linux Daemon:** Build the daemon using **ADK-Rust** (`axum` + WebSocket/gRPC + durable SQLite/Postgres checkpoints) so tasks survive machine restarts and network drops.
3. **Structured HITL Approval Gates:** Pause execution and send an APNs/FCM push notification whenever an agent requests:
   - A `nono` or `OpenShell` policy expansion (new domain or filesystem path)
   - A destructive shell command or database migration
   - Opening or merging a pull request
4. **Diff & Trace Viewer:** Expose git worktree diffs and token/cost telemetry from the daemon to the mobile UI.

## 5. Phase 2.5: MicroVM Isolation & OTLP Observability (Month 2)

**Goal:** Harden execution for unattended runs and gain full visibility into agent failures and costs.

1. **Step Up to MicroVMs for Untrusted Runs:** Use **NVIDIA OpenShell** (`ai-openshell/openshell`), **BoxLite** (`boxlite-ai/boxlite`), or **OpenSandbox** (Docker/Kata mode) when agents run untrusted dependencies, headless browsers, or integration tests. Keep real API keys in the host egress vault—never inside the sandbox environment.
2. **Deploy Self-Hosted Observability:** Stand up **Laminar** (`lmnr-ai/lmnr`, Apache-2.0, Rust OTLP + ClickHouse) or **Langfuse** (MIT core, ClickHouse-backed) via Docker Compose on your Linux host.
3. **Instrument All Agents:** Export OpenTelemetry spans from `ADK-Rust` and your LLM gateway/proxy so every run's tool calls, latency, token spend, and error trace are queryable.

## 6. Phase 3: Company Integration & Self-Evolving Products (Month 3+)

**Goal:** Integrate the platform into your company engineering workflow so agents autonomously triage bugs, ship fixes, and improve their own capabilities safely.

### Step 6.1 — Event-Driven Company Triggers

Connect webhooks from **GitHub** (issues, failed CI checks), **Linear**, and **Sentry/Datadog** into a centralized control plane:

- **Unattended CI & Webhook Orchestrator:** Use **OpenHands Agent Canvas** or a custom **ADK-Rust** service to auto-triage incoming alerts into isolated worktrees + microVM workers with bounded token/time budgets.
- **Cross-Machine & Human Escalation:** You can optionally expose **T3 Code**'s `/mcp` endpoint or linked-environment feature so engineers can inspect or take over escalated threads from desktop or mobile.

### Step 6.2 — Safe Self-Evolution Loop

Never let an autonomous agent modify its own sandbox rules, credential vault, or core daemon permissions directly. Follow the **Hermes Agent** learning-loop architecture:

- **Immutable Kernel:** Keep `nono` / `OpenShell` policies and the `ADK-Rust` supervisor locked and versioned by engineers.
- **Mutable Skill & Memory Layer:** After every resolved issue or human code-review correction, run a post-task synthesizer that updates:
  - Repo-local `.projectmem/` failure logs (preventing repeat mistakes)
  - Versioned `SKILL.md` and `AGENTS.md` playbooks via Pull Request (requiring human or automated eval approval before merging)

### Step 6.3 — Automated Verification & Eval Gates

Require every autonomous PR to pass three automated gates before human review or auto-merge:

1. **Deterministic Verification:** Unit tests, integration tests, type checks, and linters inside the microVM.
2. **Observability & Eval Gates:** Use **Laminar Signals** (LLM-based failure clustering) or **Langfuse** CI/CD evaluators to detect regressions in agent behavior or output quality.
3. **Formal Policy-Diff Review:** Flag any PR or runtime change that requests new network hosts, secrets, or filesystem scopes for mandatory human sign-off.

## 7. Actionable Execution Checklist

- [ ] **Phase 1 (Week 1):** Install `bubblewrap`, `Codex CLI`/`OpenCode`, `workmux` (or `T3 Code` in `Supervised` mode), `nono`, and `projectmem` on Ubuntu; verify a parallel two-worktree run with Landlock enabled.
- [ ] **Phase 2 (Weeks 2–4):** Test `T3 Code` (`t3 serve` + `t3 up`), `Paseo`, or `Happy` on Ubuntu + mobile over Tailscale; decide whether to adopt/fork one or build a custom Expo/native client talking to `ADK-Rust`.
- [ ] **Phase 2.5 (Month 2):** Deploy self-hosted `Laminar` or `Langfuse` via Docker Compose and configure `OpenShell` / `BoxLite` microVMs with an egress credential vault.
- [ ] **Phase 3 (Month 3+):** Wire GitHub/Linear/Sentry webhooks into `OpenHands Agent Canvas` or `ADK-Rust` to spawn sandboxed worker runs, enforce test + OTLP eval gates on PRs, and enable PR-gated `SKILL.md` self-improvement.