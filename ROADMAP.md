# Centameta Roadmap: Coding Agents and Customer Agent Services

Centameta has two goals: use coding agents to build customer solutions from a MacBook, an Ubuntu workstation, or a Linux cloud server; and ship agents that run as part of those solutions. Use separate runtimes, identities, and deployment paths for these jobs.

**Start with A1 and B1.** Use VS Code and GitHub Copilot for supervised development. The first remote milestone is one supervised Ubuntu worker, with T3 Code for remote sessions and review from the MacBook and phone over Tailscale. Evaluate ADK-Rust separately in one customer-facing prototype. Do not adopt ADK-Rust as the coding harness or make it a platform standard before the prototype passes. The architecture has passed a desk review, not a runtime test. Advance on recorded results, not dates. Track B does not depend on workmux, the Git tracker, mobile access, or unattended coding.

## Track A: Build customer solutions with coding agents

Share repository instructions, task briefs, and test commands across hosts. Keep credentials and sandbox profiles host-specific. A worktree separates edits, a sandbox restricts execution, and the Git tracker records coordination. None replaces the others.

### A1: Prove one supervised run on the MacBook

1. Open a plain Git worktree from a known commit in one trusted, disposable test repository with no company source or real secrets.
2. Use the existing VS Code and Copilot setup. Keep tool approvals on, prefer workspace-scoped capabilities, and verify any terminal sandbox or OS isolation before relying on it. Approval prompts are not a filesystem sandbox.
3. Give Copilot one small edit-and-test task. Review tool actions and the resulting diff. Do not push, and keep production and Git push credentials out of the worker environment.

**Pass when:** Copilot can edit the worktree and run its tests under human supervision, and the task leaves a reviewable diff without pushing. Separately test whether the execution boundary blocks reads of a known dummy secret and writes to a sibling directory. If those checks fail or no boundary is configured, keep the setup supervised and limited to disposable data. Record results without saving credentials. Use only disposable source with a hosted model until Centameta approves what may be sent.

### A2: Prove the remote Ubuntu workflow

Use the [Ubuntu pilot runbook](docs/runbooks/ubuntu-pilot.md) for setup, private pairing, and verification.

- Open the Ubuntu worktree from the MacBook with VS Code Remote - SSH. Repeat A1 using the same commit, task brief, and test command. Confirm that edits and tests run on Ubuntu. Verify its execution boundary separately; do not assume the MacBook's settings or results carry over.
- Pilot T3 Code separately for remote sessions and diff review. Pin a release and verify that it supports the selected worker, supervised approvals, and MacBook and phone access via Tailscale. Do not assume it can attach to a VS Code Copilot session. If a separate CLI is required, use it only for the T3 Code pilot; it is not a prerequisite for the VS Code workflow. Use one worker at a time and do not point both sessions at the same live worktree.
- Limit Tailscale access to authorized users and devices. Do not expose a public port. Record the launch steps, runtime restrictions, credentials required, and how to stop the session and revoke device access.
- When a Linux cloud development host is needed, repeat the same supervised coding and isolation checks there before using it for customer work. Cloud development access is not a prerequisite for the Ubuntu remote milestone.

**Pass when:** VS Code + Copilot produces a local diff on Ubuntu without pushing, both authorized devices can reach the T3 Code test session and review its diff over Tailscale, an unauthorized device cannot connect, and denial or disconnect does not result in automatic approval. If any T3 Code check fails, keep using VS Code and leave remote agent actions disabled until resolved. Do not use a host for customer work until its isolation and source-handling requirements are met.

### A3: Add parallel worktrees if needed

- Add workmux only on a host that has passed the single-worker checks. Pin and test its version and config. Use `base_branch: auto` if worktrees should start from the effective main branch rather than the checked-out branch. Ensure every worker pane uses the tested sandbox profile.
- Do not copy `.env.local` or share writable `node_modules` or `.venv` directories between worktrees. Use per-worktree dependencies and explicit non-secret fixtures.
- Keep local, redacted run logs. Add projectmem or a second worker only if a concrete need comes up; neither is required for this phase.

**Pass when:** Two concurrent tasks run and test in separate worktrees, produce separate reviewable diffs, and neither worker can modify the other's workspace or dependencies.

### A4: Validate tracker coordination before multi-node dispatch

- Follow the [control-plane operator guide](agent-control-plane/README.txt). Register one node, use an exclusive checkout, and verify that worker credentials cannot update main or the coordinator's policy. Run repository validation, the node probe, and the DAG check.
- With a disposable task, run the poller manually and inspect the proposal and reconciliation. The poller proposes claims; it does not start workers or stop them at lease expiry. Keep automatic execution off.
- Exercise accepted, stale, and competing proposals. Confirm an operator can recover a displaced or rejected proposal without rewriting the append-only event history. Treat the coordinator as reconciliation, not as a durable queue.

**Pass when:** The exact accepted claim is visible uncontested on main, stale or competing proposals do not authorize work, and recovery is documented and demonstrated.

### A5: Expand supervised remote access only if needed

- After A2, expand T3 Code to another approved host or user only when needed. Keep the same private access, sandbox, and credential restrictions. Do not let a remote UI approval override tracker gates or expand runtime permissions.

**Pass when:** The A2 access and approval checks also pass for the new host or user, and revoking access blocks new connections.

### A6: Gate unattended coding on stronger isolation and recovery

- Start only when there is a concrete need for unattended jobs, untrusted inputs, or multi-node dispatch. Complete A4 before enabling tracker-driven execution. Choose one supported hardware-isolated runtime for the unattended or untrusted workload. Verify virtualization, mount restrictions, outbound policy, credential isolation, and cleanup on each intended execution host.
- Build and test the execution bridge separately from the poller. Verify the exact uncontested claim on main and the required human approvals before touching the target repo. Stop the worker and its child processes if the lease expires or authority cannot be confirmed at renewal. Keep credentials and policy outside the worker's control.
- Start with local, redacted logs. Add a hosted or self-hosted observability stack only when local logs no longer meet a defined need.

**Pass when:** Stale, rejected, or expired claims never launch work; lease expiry stops a running job; crashes, retries, or duplicate delivery do not start a second worker for the same claim; and cancellation leaves no running worker or orphaned sandbox. Use disposable tasks to record these results before enabling unattended execution.

### A7: Add narrowly scoped coding integrations

Add one authenticated event source and one approved repository only after A6 passes. Start with draft changes for human review, not automatic merges or production actions. Keep policy, secrets, and permission changes under human control. If agents propose changes to shared skills or rules, review them as pull requests rather than applying them to live worker state.

**Pass when:** Duplicate or unauthorized events cannot create extra jobs, each job is traceable from event to reviewed result, and an operator has tested pause and recovery procedures.

## Track B: Ship customer agent services

Build each service in this repository under `services/<service-name>/`, starting with one real prototype. Keep its code, tests, and deployment files together. Deploy it independently of the internal control plane; keep customer data, credentials, and runtime logs out of Git.

### B1: Prototype one workflow and decide on ADK-Rust

- Pick one customer workflow with a clear success measure. Start with synthetic data and a read-only or draft-only result, such as drafting a support reply from approved docs without sending it.
- Test a pinned [ADK-Rust](https://adk-rust.com/en/docs) release behind a small, versioned HTTP API. Keep domain logic, authorization, and tool implementations independent of framework types. Use the same application code for development on MacBook or Ubuntu and deploy a pinned Linux container to one cloud staging environment.
- Compare against a plain service using a model SDK. Choose ADK-Rust if its runtime capabilities solve an observed need, such as tool orchestration or durable sessions. Prefer the simpler service if the workflow is one model call plus deterministic steps.

**Pass when:** The same acceptance cases pass locally and in cloud staging, and the team records the chosen runtime, the reason, and the measured task quality, latency, and cost. No customer data or production credentials are needed to pass B1.

### B2: Harden for a limited customer pilot

- Use customer-scoped service identities and secrets, authenticated endpoints, and server-side authorization on tools and data access. If the deployment serves multiple customers, test that one cannot access another's data, sessions, or artifacts. Agree with the customer on model-provider data handling and retention before using their data.
- Set timeouts and spend limits. Test retries and cancellation. Require explicit human approval for consequential writes; use idempotency so a retried request cannot repeat a side effect. Keep deployment credentials and arbitrary shell access out of the service.
- Capture redacted logs and per-task cost, define escalation and support ownership, and document how to disable the agent or roll back the release.

**Pass when:** Authorization, data isolation, timeout, retry, and approval tests pass in staging; cost and latency meet agreed limits; and an operator has exercised disable and rollback. Then enable one approved workflow for one customer.

### B3: Make production delivery repeatable

- Promote the tested container artifact from staging rather than rebuilding it for production. Document configuration, upgrade and rollback, and recovery for any persistent state.
- Verify the customer's hosting and data requirements before each deployment. Add another runtime, provider, or orchestration layer only when a delivery requirement justifies it.

**Pass when:** An operator can deploy and roll back a release using the runbook, recover persistent state if used, and trace a failed customer request without exposing customer data.

See the [architecture and security design](docs/architecture/platform-and-security.md) for design context. Use this file for phase order and acceptance criteria.
