# Security-first agent system design

A design companion to [ROADMAP.md](../../ROADMAP.md), which defines the build order and pass criteria. Start with one supervised coding worker and private remote access. The hub, bundles, and messaging sections describe later options, not prerequisites or customer production infrastructure.

## First milestone

The first internal milestone is one supervised worker on Ubuntu. Keep VS Code + GitHub Copilot as the coding workflow. Pilot T3 Code separately for remote sessions and diff review from the MacBook and phone.

### What to build

1. **Ubuntu pilot host.** Use a disposable test repository with no company source or production credentials. Repeat the supervised VS Code + Copilot task over Remote SSH.
2. **Private access.** Use Tailscale for authorized MacBook and phone access. Open no public ports.
3. **Remote sessions and review.** Verify that the pinned T3 Code release supports a supervised worker and both clients over Tailscale. Do not assume it can attach to VS Code Copilot sessions. If it needs a separate CLI, use that CLI only for the T3 Code trial. Run one worker at a time in a separate disposable worktree.
4. **Configuration in Git.** Record non-secret setup steps, versions, access rules, and results.

### Done when

* ☐ One supervised Ubuntu task produces a local diff and passes its tests without pushing.
* ☐ The MacBook and phone reach the T3 Code test session and can review its diff from outside the home network via Tailscale.
* ☐ Unauthorized access is denied. Denial or disconnect never auto-approves an action.
* ☐ The operator can stop the worker and revoke access. Record isolation checks separately before using anything beyond disposable data.

### Out of scope for now

Additional workers, NATS, microVM selection, a custom credential proxy, extra servers, and memory automation. Hermes and Telegram are not part of the platform plan. Customer services follow the separate delivery track in the roadmap.

## Core principles

1. **Workers never receive production credentials.** Use disposable test data and approved, scoped authentication in the pilot. For later workloads that require protected tool credentials, test a broker or scoped service outside the worker boundary before introducing real secrets.
2. **One container per agent, one project folder each.** No shared folders between agents, and never mount the Docker socket inside a container.  
3. **Limit the network.** Each agent can reach only the sites it needs. Nothing else goes out.  
4. **Humans approve risky actions.** Protect the main branch. Deleting data, spending money, sending email as the company, or widening an agent's permissions all need your sign-off.  
5. **Cap the damage.** Every agent has a spending cap, an action log, and a kill switch.  
6. **Stronger walls for risky work only.** Untrusted code, unknown repositories and unattended runs go into a microVM, where each run gets its own kernel. Trusted code in your own repos can stay in Docker.

## Per-agent checklist

For every new agent, write a small config file in the repo that answers these:

* Name and role: what is this agent for?  
* Project folder: the one folder it may read and write.  
* Model: which model and which provider.  
* Credentials: which placeholder tokens it gets, and which real destinations each may reach.  
* Network allowlist: the sites it may contact.  
* Spending cap: daily and monthly limits.  
* Approval rules: which actions pause for a human.  
* Trust level: trusted code in Docker, or untrusted code in a microVM.  
* Logs: where its full log lives, plus a short daily digest.

## Secrets rules

* No secrets in the repository, ever. Not in config files, not in examples.  
* Each server holds its own keys, stored on that server only.  
* Business accounts only, with two-factor authentication.  
* Rotate keys on a schedule, and immediately if an agent misbehaves.

## Portable setup: the big picture

The goal is a system you can rebuild on any machine, in any country, by cloning one repository and running one setup script. Three things stay separate, and keeping them separate is what makes it portable and safe.

1. **The blueprint lives in Git.** The repository holds agent configs, project definitions, setup scripts, and documentation. It never holds secrets. If every machine died, the blueprint survives on GitHub.  
2. **Live coordination lives on a hub.** One always-on machine, currently the Ubuntu laptop, keeps devices in sync in real time, so nothing waits on a five-minute Git poll.  
3. **Secrets live on each machine only.** Every server keeps its own keys, in its own secure store, and never copies them elsewhere.

### Roles of each device

| Device | Role | Always on? | Holds |
| :---- | :---- | :---- | :---- |
| Ubuntu laptop | Hub: syncs devices and runs the main agents | Yes | Agent containers, its own keys, a copy of the repo |
| MacBook Pro | Control seat: where you work and review | No | A clone of the repo, access to every agent over Tailscale |
| Phone | T3 Code remote session and diff review over Tailscale | No | Device and session credentials only; no worker or provider credentials |
| Extra servers you buy later | More workers | Yes | A clone of the repo, their own keys, their own node name |

### How it connects

Tailscale puts every device on one private network, so the hub is reachable from anywhere, not only at home. Devices pull updates from the hub. The hub never holds the keys to the other machines, so a compromised hub cannot take over the rest.

### The hub is a single point of failure

If the Ubuntu laptop is lost, stolen, or left behind in a move, anything only it holds is gone. Mitigations: Git keeps the blueprint, encrypted backups cover the agent data, and any other machine can be promoted to hub by running the same setup script and restoring the latest backup.

## Repository layout

Keep architecture and runbooks under `docs/`, and leave node specs, project manifests, coordination scripts, and task state under the existing [control plane](../../agent-control-plane/README.txt). Put the first customer service under `services/<service-name>/` with its own tests and deployment files. Create new folders only when they have real content.

Customer services share this source repository, not the internal tracker runtime, credentials, or data. Keep secrets and runtime files outside the checkout. Add secret scanning before introducing service configuration; ignore rules alone do not prevent leaks.

## Bootstrap: setting up a new machine

This is a future hub bootstrap, not the A2 setup. Document the pilot steps first. If a repeatable hub setup becomes necessary, its script must be safe to run twice and work on a blank Ubuntu install. In order:

1. Install the base tools: Git, Docker, and Tailscale.  
2. Join the private network and give the machine a unique node name.  
3. Clone the repository.  
4. Ask for this machine's keys and store them in the local secure store, never in the repo.  
5. Start the credential proxy, so agents only ever see placeholder tokens.  
6. Start the agent containers listed in this node's file.  
7. Run a self-test: each agent reaches only its allowed destinations, and its spending cap and kill switch respond.  
8. Report success or failure to the operator and record it locally.

Moving to a new laptop, job, or country then means steps 1 to 8 again, plus restoring the latest backup if you want the old agent memory.

## Choosing the isolation level

Match the wall to the risk. Move an agent up a level when its work gets riskier, without changing anything else in its config.

| Level | Use for | Tooling |
| :---- | :---- | :---- |
| 1\. Docker container | Your own trusted code and repos, agents with limited keys | Docker with one folder mounted, no Docker socket, network allowlist |
| 2\. Kernel sandbox around the coding tool | Everyday coding agents such as OpenCode | A sandbox like nono, wrapped around the tool inside the container |
| 3\. MicroVM | Untrusted repos, unknown dependencies, unattended runs, browser automation | A microVM such as BoxLite, so each run has its own kernel |

The roadmap you already have covers levels 2 and 3 in detail. Treat its newer sandbox products as early software and test them before trusting them with real credentials.

## Sync and backups

* Devices pull from the hub over Tailscale. The hub does not push into other machines.  
* Git stays the source of truth for the blueprint. Do not edit agent configs only on the hub without committing them.  
* Back up agent memory and logs from the hub to encrypted storage on a schedule, and test a restore at least once.  
* Keep full logs on the machine and send only short daily digests, with the log name, size, and a count of errors or odd actions.  
* Keep a printed or offline copy of the recovery steps, since the hub may be the machine you cannot reach.

## Phased plan

Follow [ROADMAP.md](../../ROADMAP.md) for phase order. Start with A1 and A2: supervised VS Code + Copilot, then one Ubuntu worker and the private T3 Code pilot. Validate stronger isolation and recovery before unattended work. Add the hub, reusable bundles, or messaging only when a real workflow needs them.

## Communication between agents and devices

If multiple workers later need live updates, evaluate a small NATS server on the hub, reachable only over Tailscale. Start with status notifications, not a second source of task ownership. No broker is required for the initial T3 Code pilot.

MQTT alone is the weaker fit. It was built for large fleets of simple, intermittently connected sensors, and an IETF overview notes its authentication and access control may fall short for complex multi-agent systems.

### Two layers, two jobs

| Layer | Job | Choice |
| :---- | :---- | :---- |
| Transport | Move messages between devices and agents | NATS on the hub, over Tailscale |
| Agent protocols | How agents talk to tools and to each other | MCP for tools where needed; A2A only if agents from different vendors must cooperate |

### What goes over the bus

* Task updates: task ID, status, and a reference to the result. A notification never authorizes execution.
* Heartbeats: every agent reports in on a schedule.  
* Alerts: errors, spending jumps, and approval requests. Choose an operator notification channel only when needed.
* Never secrets. Keys stay in each machine's secure store and the credential proxy.

### Bus rules

* One identity per agent, with permission to publish and subscribe only on its own subjects.  
* The hub holds no keys to other machines.  
* Messages carry a task id, an agent name, and a timestamp, so every action can be traced in the log.

## Recovery, monitoring and cost safety nets

| Area | Practice |
| :---- | :---- |
| Lost phone or laptop | Revoke Tailscale device access and T3 Code sessions for that device. Verify it cannot reconnect. |
| Dead hub | Run the bootstrap script on any other machine, then restore the latest encrypted backup. Keep a one-page recovery sheet offline. |
| Access | One key per agent with its own limit. Rotate keys every few months, and immediately after odd behavior. |
| Monitoring | Start with local status and logs. Add alerts for missing heartbeats, repeated errors, or spending jumps when operating multiple workers. |
| Total cost | Verify whether the provider limit actually blocks spend or only sends an alert. Use runtime limits if the provider cannot enforce a hard cap. |
| Legal basics | Read the terms of every account an agent uses. No public posting without your approval until trust is earned. |
| Testing | Throwaway accounts and a test container. Try every new agent config there first. |

## Running many agents across machines

Multi-agent coordination is a distributed systems problem, not a model problem. Published production reviews say most failures come from coordination rather than model quality, and one survey cites 58% to 515% extra tokens spent on coordination and production failure rates of 41% to 87%. Start with a few agents on clearly separate work, and add more only when the first ones run reliably.

### Working rules

1. **Pull, don't push.** Workers pull work as capacity becomes available. A messaging broker can report status, but it does not grant claims.
2. **Claim before working.** Under the [tracker protocol](../../agent-control-plane/AGENTS.txt), workers wait until their exact claim is reconciled uncontested on main before touching the target repo. Stop at lease expiry.
3. **Make tasks safe to repeat.** A retry after a crash must not duplicate work, send a message twice, or spend money twice.  
4. **Split the work so agents do not overlap.** Freeze shared interfaces first. Give each agent its own slice of the codebase, in its own Git worktree or branch, so no two agents edit the same files mid-task.  
5. **Humans own boundaries and verification.** You set the goals, the limits, and the approvals. Agents do the implementation inside those limits. Review the merged result, and require sign-off before anything reaches the main branch.  
6. **Watch everything.** Every task has an id, an owner, a start time, and a result in the log. Alert when a queue grows, an agent goes silent, or throughput drops.

### Suggested starting lineup

| Agent | Job | Isolation |
| :---- | :---- | :---- |
| Human operator | Starts and reviews supervised tasks; delegates coordination only when needed | No separate agent required |
| Coding worker | Takes coding tasks for one project, works in its own branch | Docker with a kernel sandbox |
| Reviewer | Reads the worker's branch and runs the tests, never edits | Docker, read-only access to the code |
| Digest writer | Summarizes logs into one short daily report | Docker, read-only access to logs |

### Failure modes to plan for

* An agent loops and burns money: spending caps and a kill switch.  
* Two agents change the same file: separate worktrees and a merge review.  
* A task is lost when a machine dies: the claim expires after a timeout and the task returns to the queue.  
* One slow agent blocks the others: pull-based queues, never chains where each agent waits on the previous one.  
* A message is processed twice: tasks are safe to repeat and carry unique ids.

## Memory across machines and temporary containers

A container can be thrown away as long as necessary state lives outside it. Workers read approved project context at the start and record handoff information at the end so work can resume on another machine.

### Three places for memory

| Memory | What it holds | Where it lives | How workers use it |
| :---- | :---- | :---- | :---- |
| Project memory | Decisions, conventions, failed attempts, what is next | Plain text files in the project's Git repo | Read at the start of every task; updates go through a reviewed branch |
| Company memory | The coordinator's notes and learned skills, task history, anything not tied to one project | A folder on the hub, backed up on a schedule | Reached over Tailscale through a small memory service or the message bus |
| Scratch memory | Notes for the task in progress | A temporary folder in the worker's container | Discarded when the task ends |

### Rules

1. **Read first, write last.** Every task starts by loading the project memory file and the task history, and ends by writing what was done, what failed, and what is next.  
2. **Keep memory files short.** A page that says what the project is, the conventions, the open problems, and the next steps beats a long transcript. Summarize old entries instead of piling them up.  
3. **Review memory changes like code.** Agent-written memory can encode wrong lessons and repeat them. Changes to shared memory go through a branch and your approval.  
4. **One writer at a time.** Only one agent updates a given memory file at once, which avoids conflicting edits.  
5. **No secrets in memory.** Memory files never hold keys, passwords, or private account details.  
6. **Back up the hub's memory.** The hub is a single point of failure, so its memory folder is included in the encrypted backup, and a restore is tested.

### Handover test

Before trusting the setup, start a fresh container on a different machine and give it a half-finished task. If it continues correctly from the memory files alone, the design works. If it asks you to explain the project again, the memory files are missing something.

## Information flow: NATS for updates, Git for memory

NATS carries small, fast information. Git holds long-term memory and decisions. Everything agent-related lives in one repository, the agent tracker repository, organized by folder.

### Who does what

| Part | Job | What it carries |
| :---- | :---- | :---- |
| Optional NATS on the hub | Live communication between agents and devices | Status updates, heartbeats, and alerts; no task authority |
| Git (the tracker repository) | Long-term memory and the blueprint | Decisions, conventions, failed attempts, agent configs, policies, setup scripts |
| Hub folders | Large files and long logs | Full logs, big artifacts, backups |

### The memory flow

1. A worker finishes a task and reports the result to the hub over NATS.  
2. The hub is the only writer. It turns the result into a short memory update in the memory folder of the tracker repository.  
3. The hub pushes the update to a dedicated branch, not to main, and opens a pull request.  
4. You review and approve the merge. Branch protection on main enforces this.  
5. Workers pull from the repository at the start of each task, so they always read the approved memory.

### Repository folders for memory

* memory/company/ for notes that apply to everything.  
* memory/projects/\<project name\>/ for decisions, conventions, failed attempts, and next steps for each project.  
* memory/tasks/ for short task summaries, not full logs.

### Permissions

* The hub has a Git key limited to this one repository, allowed to push to branches but not to main.  
* Workers can read approved memory, but cannot push to main. Tracker workers publish only to their own node branches under the existing control-plane rules.
* Only you can merge into main.  
* No secrets are ever committed. A pre-commit scan blocks key-shaped strings.

### Trade-off to revisit

Keeping all memory in one repository is simple. The cost is that project-specific memory does not travel with that project's code. If a product later moves to its own team or repository, copy its memory folder along with it.

## First-week checklist

Use these checks for the first internal milestone. Do not build the hub first.

* ☐ **Supervised Ubuntu run.** Repeat the MacBook task in VS Code via Remote SSH. Confirm the tests ran on Ubuntu and no changes were pushed.
* ☐ **T3 Code over Tailscale.** Check one supervised test session from both devices. Verify access denial, diff review, and that rejected or interrupted approvals do not authorize actions.
* ☐ **Stop and revoke.** Stop the worker from the Ubuntu host, find its redacted activity log, revoke a test device, and confirm it cannot reconnect.

Leave NATS, extra agents, and microVMs for later phases.

## Assumptions to verify

Some statements in this design come from general knowledge or vendor material and have not been checked against current documentation. Verify each one when you reach the step that depends on it.

| Assumption | Check when | How to check |
| :---- | :---- | :---- |
| NATS per-agent permissions and JetStream storage work as described | If messaging is needed | Read the current NATS documentation and test with two throwaway agents |
| DeepSeek V4.1 Flash prices, off-peak hours, and cache discounts | Before relying on cost estimates | Read DeepSeek's own pricing page, then compare your first day's bill |
| Cost per task figures for each harness | Before choosing a coding tool | Run the same small task through each and compare your own bills |
| OpenCode needs version 1.1.10 or newer, and a sandbox | Before installing it | Check the project's current security notes and release page |
| The sandbox, microVM, and credential-proxy candidates | Before relying on them | Test on the intended host before trusting them with real credentials |
| T3 Code supports the selected worker, supervised approvals, and both clients over Tailscale | During A2 | Check the pinned release's documentation and test with a disposable repository |
| Tailscale access rules and device revocation work as intended | During A2 | Test access with an authorized device and an unauthorized or revoked device |

## Open decisions

* Which worker the pinned T3 Code release supports for the remote pilot, if a separate CLI is needed. VS Code + Copilot remains the default coding workflow.
* Whether future multi-worker status updates justify adding NATS alongside the Git tracker.
* How workers reach the hub's company memory: a small memory service, or the message bus.  
* Where encrypted backups live.  
* Which game engine the first project uses, if any.  
* What each bundle is built from: a Docker image plus a data folder, or something different, once the proof of concept shows what works.

## Proof of concept on one laptop: isolated bundles

No rented server is needed to prove the concept. The Ubuntu laptop acts as the server and runs several agents at once, each in its own isolated bundle. The same structure is how hosting companies serve many customers, so a bundle can later move to a rented server by copying its image and its folder.

### What one bundle contains

| Part | What it is | Shared with other bundles? |
| :---- | :---- | :---- |
| Image | The blueprint for the agent: tools, runtime, and base settings | Yes. One image serves every bundle. |
| Container | One running copy of the image | No |
| Data folder | The bundle's own memory, notes, and working files, mounted into the container | No |
| Config file | Role, model, spending cap, allowed sites, approval rules | No |
| Keys | Its own placeholder tokens or limited keys | No |
| Network rules | The sites this bundle may reach | No |
| Name and ports | A unique name, with no ports shared with others | No |

The image makes every bundle the same. The data folder, config, and keys make each one unique.

### Rules for bundles

1. **Nothing shared between bundles.** No common folders, no shared keys, no shared Docker socket, no way for one bundle to read another's data.  
2. **One folder per bundle.** Everything the agent remembers lives in its own mounted folder, so removing the container loses nothing.  
3. **Resource limits.** Each container gets its own limits on memory and processor use, so one runaway agent cannot starve the rest of the laptop.  
4. **Separate backups.** Each bundle's folder is backed up on its own, so one customer's data can be restored without touching another's.  
5. **Create from a template.** A script builds a new bundle from the same template: a new folder, a new config, a new name. Adding a bundle should take minutes.  
6. **Delete cleanly.** Removing a customer means removing their container, folder, config, and keys, with nothing left behind.

### Example layout on the laptop

bundles/  
  centameta-coder/          coding worker for your own products  
    config.yaml  
    data/  
  customer-a/               a test customer  
    config.yaml  
    data/  
  customer-b/  
    config.yaml  
    data/

### Honest limits of one laptop

* Containers share the laptop's kernel. For your own agents and test customers this is fine.  
* For real paying customers, move their bundles to stronger isolation, such as a microVM, or to separate machines. The bundle structure stays the same, only the wall around it changes.  
* The laptop is a single point of failure: if it is off, every bundle is off. Backups and the recovery sheet cover this.  
* Heavy models will not run on the laptop, so bundles call model providers over the internet. Each bundle's spending cap protects you from surprise bills.

### What this proof of concept should show

* Two bundles with different configs run side by side without seeing each other's data.  
* Removing one bundle leaves the other untouched.  
* A new bundle can be created from the template in minutes.  
* A bundle's folder, copied to another machine, runs there with the same memory.

## Isolation options and current preference

The options below do different jobs. A wall separates workloads. A policy layer decides what a sandboxed agent may reach and holds its keys outside the wall. Choose one wall first, then check whether it already includes the policy features you need.

### The layers

| Layer | Job | Examples |
| :---- | :---- | :---- |
| Wall | Separates one workload from another and from the host | Docker container (weak), gVisor (stronger), microVM such as Firecracker or Kata Containers (strongest, each workload has its own kernel) |
| Ready-made sandbox tools | A wall plus network rules, key handling, and a usable command line | Docker Sandboxes (sbx), Microsandbox, nono, OpenShell |
| Policy and credential rules | Which sites and actions are allowed, and keys held outside the box | Built into the tools above, strongest in OpenShell and nono |

### Comparison of the four tools

Scores and findings come from a Kudelski Security report of 23 November 2026\. It was based on documentation and short real use, not a security audit, and the researchers did not try to escape any sandbox. None of the four has reached version 1.0.

| Tool | Wall | Security score (of 5\) | Strengths | Weaknesses |
| :---- | :---- | :---- | :---- | :---- |
| Docker Sandboxes | MicroVM | 4.5 | Most polished; Docker's own workflow; live approval of blocked requests | Closed source; Docker account required; some filesystem controls are paid features; several security fixes disclosed recently |
| NVIDIA OpenShell | Container or microVM, your choice | 4.5 | Richest policy and credential handling; per-command network rules; policy changes are logged and versioned | Heavy and early; some bugs; installation not straightforward; microVM backend still experimental |
| nono | Linux kernel restrictions, no virtual machine | 4 | Instant start; best credential handling, including safe OAuth logins; filesystem rollback | Shares the host kernel, so a lighter wall; no UDP filtering |
| Microsandbox | MicroVM | 4 | Open source; microVM walls; strong resource limits; no account needed | No filtering by web path; credentials scoped to a domain only; no log of blocked requests; less tailored to coding agents |

Gaps shared by all four: none can deny one file inside an allowed folder, and none has a built-in management dashboard.

### Current preference (provisional, untested)

* **For your own trusted agents:** Docker containers with the locked-down settings in the core principles, plus nono around the coding tool for key handling. This is fast and cheap.  
* **For customer workloads:** a microVM wall, so each customer has their own kernel. The shortlist is Docker Sandboxes for ease of use, or Microsandbox if open source and no account matter more.  
* **For policy and credentials at scale:** evaluate OpenShell later, once there are many agents and teams. It is probably too heavy for the first proof of concept.  
* **Simplest hard separation:** one small server per customer, with no clever software at all.

Build bundles as ordinary Docker images with no Docker socket and no special host mounts, so they move into a microVM tool with little change.

### What to verify before committing

* Whether the laptop supports hardware virtualization, which microVM tools need.  
* Docker Sandboxes licensing, since a review notes it requires Docker Desktop with a commercial license for larger companies, and whether it runs on Ubuntu.  
* Which of the four handles your customers' key and network rules without extra tools.  
* Restart behavior, logs, and backups for each, by trying two test bundles side by side.  
* The last part of the Kudelski report, which has the rest of the comparison table and its conclusions. It has not been read yet.

## Rust-first stack

Prefer Rust for custom code where it helps maintenance. Finished tools can use any language. Rust is a tie-breaker, not a reason to replace VS Code, Copilot, or T3 Code. Evaluate ADK-Rust separately for one customer-facing service.

### Choice for each part

| Part | Rust-first choice | Maturity and notes | Fallback (not Rust) |
| :---- | :---- | :---- | :---- |
| Sandbox wall | Microsandbox (microVMs on libkrun, with Rust SDK) | Version 0.7, security score 4 of 5 in the Kudelski report; open source | Docker Sandboxes (Go, closed source) |
| Key handling around trusted agents | nono | Version 0.76, score 4 of 5; very good credential handling; shares the host kernel | None needed |
| Policy layer at scale | OpenShell | Version 0.1.8, score 4.5 of 5; heavy and early, so evaluate later | None needed |
| Other Rust agent runtimes to compare | ZeroClaw, IronClaw | Mentioned in comparison articles only; not checked | Not selected |
| Coding workers | Codex CLI, Goose | CLI candidates, not required for the VS Code + Copilot workflow | OpenCode (needs a patched version and a sandbox) |
| Messaging between agents | Zenoh or RobustMQ, to be evaluated against NATS | NATS is Go. Its Rust client is mature, and a benchmark paper lists Zenoh as a Rust broker with good latency. RobustMQ is a Rust broker that speaks several protocols including NATS. Apache Iggy is Rust but is a durable message stream, closer to Kafka, with a lower performance ceiling than NATS. | NATS server (Go), used from Rust code |
| Agent orchestration code | ADK-Rust, or a thin Rust service | Compare in the first customer-service prototype | Python tools, only if needed |
| Memory | Plain files in Git, read and written by Rust code | No special tool needed | None needed |
| Setup scripts | Short shell scripts first, rewritten in Rust once stable | A bootstrap script does not need to be Rust on day one | Shell |

### How to apply this

1. Treat the table as a map, not a commitment. Most Rust choices are young, with version numbers below 1.0.  
2. Keep each part behind a clear interface: a message subject, a command line, or a config file. Then replacing a Python or Go piece with a Rust one means changing one box.  
3. Test each Rust choice against the fallback on a small task before relying on it. The Handover test and the two-bundle test already in this document apply to every new part.  
4. Start with the sandbox and the agent runtime. Messaging can wait until you have more than a couple of agents.

### Open questions for the Rust-first plan

* Can Zenoh or RobustMQ give per-agent permissions as good as NATS? Not yet verified.  
* Which Rust coding worker handles real project work best with a cheap model such as DeepSeek V4.1 Flash?  
* Does Microsandbox's Rust SDK give enough control to build a bundle manager in Rust?

## New customers: template, memory, and privacy

Each customer gets a bundle created from one template. The bundle holds an agent plus a small set of plain files that act as that customer's long-term memory. A new customer means a new bundle with nearly empty files.

### Customer memory files

| File | What it holds | Who writes it |
| :---- | :---- | :---- |
| Task board | A simple Kanban list: to do, doing, waiting for approval, done | The agent proposes, you approve |
| Decision log | Dated decisions and the reason for each | The agent drafts, you review |
| Error log | Dated failures, causes, and fixes | The agent writes |
| Guidance | Tone, rules, things never to do, who approves what | You write; the agent may only suggest changes |

### Rules for customer memory

1. **Keep customers completely separate.** Their files live in their own folder, and no agent ever reads another customer's memory.  
2. **Keep files short and dated.** A fresh agent should read them in a minute. Summarize old entries instead of piling them up.  
3. **Guidance is the most valuable file.** A wrong lesson in it repeats forever, so only you change it. Agents suggest, you approve.  
4. **No secrets in these files.** Memory files are readable by the agent by design.  
5. **Back up each customer's folder separately,** so one customer can be restored or removed without touching another.  
6. **Plan for leaving.** A customer can be exported as a folder and then deleted cleanly from the server, the backups, and the vault.  
7. **Check privacy duties with a lawyer.** Customer data and the agent's notes about them may carry legal obligations, depending on the customer and country.

### Two jobs for encryption

Encryption does two different jobs, and only one of them keeps data from agents.

1. **Protecting data at rest.** If the laptop is stolen or a backup leaks, the data is unreadable. This does not hide anything from an agent, because an agent reads decrypted files.  
2. **Keeping secrets away from agents.** This needs a vault outside the sandbox. The agent never holds real keys, passwords, or customer details it does not need. A proxy injects keys only for approved sites, and only while a task runs.

What an agent needs stays in its folder in plain, readable form: memory files, task board, guidance. What it must never see lives in the vault: account credentials, payment details, customer contact details, and API keys.

### Tools for each job

| Job | Option | Notes |
| :---- | :---- | :---- |
| Encrypt the disk | LUKS (cryptsetup), the standard on Ubuntu | Protects against a stolen laptop. Turn it on from day one. |
| Encrypt backups | restic, borg, or age | Encrypt backups independently, and keep their keys somewhere else. |
| Secrets, lightest start | SOPS with age | Encrypted secret files, which can even be committed to Git, with nothing running. The age private key must never be lost or committed. |
| Secrets, full server | OpenBao (open-source Vault) or Infisical | Rotation, audit logs, and per-agent access. Heavier to run. Infisical is recommended in one guide for agents. |
| Secrets, password-manager style | Bitwarden Secrets Manager, or 1Password | nono's credential proxy can read secrets from these. |
| Delivering keys to agents | The credential proxy in nono, OpenShell, or the microVM tool | The agent holds a placeholder, and the proxy swaps in the real key for approved destinations only. |

Start with LUKS, encrypted backups, and SOPS with age. Move to OpenBao or Infisical when there are many customers and you need rotation and audit trails.

### Before using any of these

The tool list comes from comparison articles and has not been tested. Check each tool's licence and maintenance status, test a restore from an encrypted backup, and test that an agent inside a bundle cannot read the vault.