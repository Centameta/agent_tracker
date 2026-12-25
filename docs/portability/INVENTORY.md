# Hermes container portability inventory

**Purpose:** list every file, setting, and external dependency needed to rebuild
the Hermes container on another host, and mark which items live in Git and which
do not. Refreshed **2026-12-25 (UTC)** by Kanban task `t_def1c7ec` from the live
container and `/workspace/agent_tracker` `main @ 6bca3c4`.

**Legend**

- **Git** — tracked in `agent_tracker` (this repository).
- **Tracked copy** — copied into Git from the live data directory and pushed
  one-direction to the container by `docker/hermes/sync-state.sh`.
- **Not in Git** — lives only in the host-bind-mounted data directory
  (`$HERMES_DATA_DIR`, `/opt/data` in the container). Back up privately or
  re-provision.
- **Secret** — never commit; re-provision on the new host from the operator's
  secret store.

The restore steps are in [RESTORE.md](RESTORE.md). The sync script and tracked
state are in [`docker/hermes/`](../../docker/hermes/README.md).

---

## 1. Rebuild summary

A fresh host needs five groups of things:

| Group | Where it comes from | In Git? |
| --- | --- | --- |
| Container image, Compose, patches, toolchain pins | `docker/agent-dev/`, `docker/hermes/` | Yes |
| Cron/helper scripts, pre-LLM hook, templates, inventories | `helpers/` (mounted at `/workspace/agent_tracker`, linked as `/opt/data/scripts`) | Yes |
| Agent charter and memory (`SOUL.md`, `memories/*.md`) | `docker/hermes/state/` → `sync-state.sh` | Yes (tracked copy) |
| Secrets (model provider keys, GitHub PAT, Drive OAuth) | Operator secret store / `hermes setup` / `gh auth login` | No — Secret |
| Continuity data (board, sessions, cron jobs, skills, plugins, logs) | Private backup of `$HERMES_DATA_DIR`, or rebuilt fresh | No |

A fresh container can boot from Git plus re-provisioned secrets. Historical
board/session data, cron job definitions, skills, and plugins require the private
backup (or recreation) listed in §3.

---

## 2. In Git (`agent_tracker`)

| Path | What it provides | Rebuild role |
| --- | --- | --- |
| `docker/agent-dev/Dockerfile` | Image extending `nousresearch/hermes-agent@sha256:31757ca295c4f050a47c2712bf9f2dcb5bc5d0ce3478c9709aa730d81388638b` with pinned Rust toolchains, CLI tools, dev venvs. | Build the image (`docker compose build`) or verify a published digest. |
| `docker/agent-dev/verify-tools.sh` | Verifies all 40 tool checks inside the container (currently `All 40 tool checks passed.`). | Post-start verification. |
| `docker/agent-dev/README.md` | Toolchain table and build/verify instructions. | Reference. |
| `docker/hermes/compose.yaml` | Bind mounts (`/opt/data`, `/workspace`, `/workspace/agent_tracker`), `HERMES_HOME`, `HERMES_WRITE_SAFE_ROOT`, loopback port `9120`, healthcheck, capability drops. | Run the gateway. |
| `docker/hermes/.env.example` | Compose variables: `PUID`, `PGID`, `HERMES_WEBAPP_PORT`, `HERMES_DATA_DIR`, `HERMES_WORKSPACE_DIR`, `HERMES_IMAGE`. | Copy to `.env` on the new host. |
| `docker/hermes/README.md` | Installation, release reproduction, configuration, move/recover, operations, runtime patches. | Operator runbook. |
| `docker/hermes/verify-release.sh` | Checks checkout HEAD == image revision label and clean tree. | Release preflight. |
| `docker/hermes/patches/000{1,2,3}-*.patch` | Usage-audit fallback patches applied to `/opt/hermes` at image build time. | Preserve fallback reporting after an image upgrade. |
| `docker/hermes/state/SOUL.md` | **Tracked copy** of `/opt/data/SOUL.md` (sha256 `54bebbf2…2217c8`). | Synced by `sync-state.sh`; no secrets. |
| `docker/hermes/state/memories/MEMORY.md` | **Tracked copy** of `/opt/data/memories/MEMORY.md` (sha256 `32a03544…dde1b8`). | Synced by `sync-state.sh`; contains Drive folder IDs and the `gh` account name (already in `docs/INDEX.md`), no credentials. |
| `docker/hermes/state/memories/USER.md` | **Tracked copy** of `/opt/data/memories/USER.md` (sha256 `01fc9826…1cbb30`). | Synced by `sync-state.sh`; preferences only, no secrets. |
| `docker/hermes/state/config.example.yaml` | Redacted template of `/opt/data/config.yaml` (dashboard auth blanked, all non-secret settings). | Reference for a fresh `config.yaml`; not auto-synced. |
| `docker/hermes/sync-state.sh` | One-direction repo → container sync (`--check`, `--dry-run`, `--data-dir`). | Prevent tracked state drift. |
| `docker/hermes/tests/sync-state.test.sh` | 9 offline tests for the sync script. | Reproducible verification. |
| `.pre-commit-config.yaml` | Offline hooks; the verbatim state mirrors are excluded from the trailing-whitespace/EOF hooks so they stay byte-identical to the live files. | Keeps the tracked copies sync-compatible. |
| `helpers/scripts/` | Canonical cron scripts (mounted at `/opt/data/scripts` via symlink). | Cron jobs resolve bare script names here. |
| `helpers/hooks/pre_llm_harness.py` | Pre-LLM harness hook configured in `config.yaml`. | Restores the `[harness]` block. |
| `helpers/config/schedules.md` | Snapshot of the 12 live cron jobs (id, name, schedule, script/skills, deliver, locks). | Reference to recreate cron jobs; not live config. |
| `helpers/connectors/connectors.json` | Connector inventory (`googledrive`, hosted OAuth via Nous Portal, scopes, operations). | Re-authorize connector. |
| `helpers/plugins/{plugins.json,inventory.md}` | Installed plugin inventory (no secrets). | Reinstall plugins. |
| `helpers/mcp/servers.json` | Empty MCP manifest (`mcpServers: {}`). | Nothing to restore. |
| `helpers/tools/wrappers.json` | Script wrapper manifests. | Helper tooling. |
| `helpers/templates/` | Task, report, preflight templates. | Agent workflow. |
| `docs/INDEX.md` | Master ecosystem index (paths, cron, Drive IDs, protocols). | Orientation. |
| `docs/portability/INVENTORY.md` | This inventory. | Audit. |
| `docs/portability/RESTORE.md` | Fresh-host restore runbook. | Restore. |
| `agent-control-plane/` | Control-plane scaffold and node specs. | Coordination plane. |

The Git checkout is always mounted at `/workspace/agent_tracker`; the product
repositories (`nixy-edge`, `labwired`, `centameta.com`) are separate clones in
`/workspace` from `https://github.com/Centameta/<repo>.git` and are not part of
the container image.

---

## 3. Not in Git (live `$HERMES_DATA_DIR` / `/opt/data`)

| Path | What it holds | In Git? | Rebuild handling |
| --- | --- | --- | --- |
| `SOUL.md` | System prompt / operating charter. | **Tracked copy** (`docker/hermes/state/SOUL.md`) | `sync-state.sh` restores it. |
| `memories/MEMORY.md` | Persistent agent memory. | **Tracked copy** (`docker/hermes/state/memories/MEMORY.md`) | `sync-state.sh` restores it. |
| `memories/USER.md` | User profile/preferences. | **Tracked copy** (`docker/hermes/state/memories/USER.md`) | `sync-state.sh` restores it. |
| `config.yaml` | Live Hermes config: model, providers, fallback chain, plugins, webapp, dashboard auth, kanban, approvals, memory limits, pre-LLM hook. | **No** (secrets inside; template in Git) | Copy `config.example.yaml`, fill non-secret settings, set dashboard auth with `hermes webapp password`, or restore backup. |
| `.env` (mode 600) | Provider API keys: `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY`, `OPENCODE_ZEN_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`, `KILOCODE_API_KEY`, `NVIDIA_API_KEY`, `DEEPSEEK_API_KEY`, `TOKENLAB_AMD_API_KEY`. | **No — Secret** | Re-provision from the operator secret store. |
| `auth.json` | Provider credential pool / active provider. | **No — Secret** | Created by `hermes setup` or restored from backup. |
| `.git-credentials` (mode 600) | GitHub HTTPS credential for `Centameta/*`. | **No — Secret** | Recreate with a PAT (contents read/write). |
| `.gitconfig` | Git identity (`Hermes Agent <hermes@local>`) and credential helper store. | **No** | Recreate (see RESTORE.md). |
| `.config/gh/hosts.yml` | `gh` CLI auth as `ilhangrn`. | **No — Secret** | `gh auth login --with-token` (PAT). |
| `credentials/` | Connector credential store (currently only `.google_accounts.json.lock`). | **No — Secret** | Re-authorized by connector login. |
| `vault/` | Secret vault directory (lock file only at audit time). | **No — Secret** | Re-provision if used. |
| `cloud_install_accounts.json`, `gateway-connections.json` | Hosted-account / gateway connection metadata. | **No — Secret** | Reconnect via setup/portal. |
| `cron/jobs.json` | Live cron definitions: **12 jobs, all enabled** (`updated_at` 2026-12-25T02:22Z), prompts and schedules. | **No** | Restore from backup or recreate from `helpers/config/schedules.md` with `hermes cron create` (never hand-edit). |
| `cron/executions.db`, `deliveries.db`, `usage_audit.jsonl`, `output/`, `admissions/`, `cancels/`, `notepad.db` | Cron history, delivery log, usage audit, per-run output. | **No** | Optional continuity backup; not needed to boot. |
| `kanban.db` (+ `-wal`/`-shm`) | Kanban board: tasks, links, runs, events, comments, attachments metadata. | **No** | Backup for continuity; a fresh board starts empty. |
| `state.db` | Hermes session store (sessions, messages, usage); ~254 MB at audit time. | **No** | Optional continuity backup; not needed to boot. |
| `kanban/` | Task workspaces, attachments, board logs/specs. | **No** | Backup only if attachments/workspaces must survive. |
| `skills/` | 48 `SKILL.md` skills (43 bundled + 5 custom: `drive-kanban-inbox`, `hermes-kanban-task-management`, `kanban-board-triage`, `kanban-reporting`, `pre-check`), plus skill scripts and curator state. Plain directory, not a Git repo. | **No** | Bundled skills ship with Hermes; back up the 5 custom skills (and any local edits) or reinstall them. |
| `plugins/` | Installed plugins: `google`, `hermes-mobile-app-connector`, `kanban-judge`, `memory-wiki`, `qqbot`, `weixin`. `kanban-judge` is a local custom plugin (7 KB, review-lane enforcement); the others are installed packages. | **No** | Reinstall upstream plugins; copy `kanban-judge` from backup (or re-create it) before enabling the review lane. |
| `desktop-plugins/memory-wiki/` | Desktop extension for the memory-wiki plugin. | **No** | Reinstall with the plugin. |
| `lsp/` | `bash-language-server` 5.8.1 + `yaml-language-server` 2.0.0 `node_modules`. | **No** | Reinstall if LSPs are needed. |
| `hermes_one/reference/` | Authoritative local `lessons.jsonl`, `decisions.jsonl`, `health.jsonl` + READMEs. | **No** | Back up; Drive `Hermes/reference/` is a daily backup (cron `f46459e995a7`). |
| `hermes_one/{drive,reports,logs,state,backups}/` | Drive mirror, reports, helper logs, run state, pre-change backups. | **No** (gitignored) | Rebuild by cron; optional backup. |
| `state/` | Connector ledger/quota, inbox/triage/preflight/status-board state, locks. | **No** | Recreated at runtime; do not restore locks. |
| `profile.yaml` | UI metadata for the `default` profile. | **No** | Optional; recreate via UI. |
| `system_audit_2026-12-21.md` | Historical container audit. | **No** | Optional backup. |
| `deploy/` | Older host-side copies of `Dockerfile`, `docker-compose.yml`, install script, audit notes. | **No** | Stale — `docker/` in Git is authoritative. |
| `.local/`, `.nix-portable/`, `.cache/`, `cache/` | Tool wrappers, nix-portable store, dependency caches, scratch. | **No** | Re-downloaded on first use; no backup needed. |
| `logs/`, `sessions/`, `attachments/`, `uploads/`, `downloads/`, `exports/`, `backups/`, `image_cache/`, `audio_cache/`, `assets/`, `bot_relay/`, `environments/`, `free_tier/`, `installs/`, `gateway*` | Runtime logs, session dumps, uploads, caches, gateway pid/socket/state. | **No** | Ephemeral; recreated at runtime. |
| `scripts` (symlink) | → `/workspace/agent_tracker/helpers/scripts` | **No** (created by host) | `ln -sfn /workspace/agent_tracker/helpers/scripts $HERMES_DATA_DIR/scripts`. |

---

## 4. Settings inventory (`config.yaml`)

| Setting | Live value (non-secret) | In Git? |
| --- | --- | --- |
| `model.default` / `model.provider` | `deepseek-v4.1-flash-value` / `custom` | Template (`config.example.yaml`) |
| `model.base_url` / `api_mode` / `key_env` | `https://inference.coralbricks.ai/v1` / `chat_completions` / `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY` | Template |
| `providers.coralbricks`, `providers.tokenlab-amd` | Endpoints, `key_env` names, chat_completions | Template |
| `fallback_providers` | 7 entries: tokenlab-amd, opencode-zen, openrouter (x2), nvidia, kilocode, gemini | Template |
| `agent.reasoning_effort` / `max_turns` / `reasoning_overrides` | `high` / `150` / `gemini-4-hydrogen: medium` | Template |
| `plugins.enabled` / `disabled` | 6 enabled (`google`, `hermes-mobile-app-connector`, `kanban-judge`, `memory-wiki`, `qqbot`, `weixin`) / none disabled | Template |
| `webapp.enabled` / `host` / `port` | `true` / `0.0.0.0` / `9120` (host compose maps loopback only) | Template |
| `dashboard.basic_auth.username` | `admin` | Template |
| `dashboard.basic_auth.password_hash`, `secret` | Set (not shown) | **No — Secret**; set with `hermes webapp password` |
| `kanban.max_in_progress` | `1` | Template |
| `approvals.mode` | `false` | Template |
| `approvals.cron_mode` / `single_query_mode` / `unattended_mode` | `approve` / `approve` / `approve` | Template |
| `approvals.deny` | 7 patterns: force-push (x2), `gh repo delete`, `gh release delete`, curl pipe sh, `hermes config set`, `hermes config unset` | Template |
| `memory.memory_char_limit` / `user_char_limit` | `4000` / `2000` | Template |
| `hooks.pre_llm_call` | `/workspace/agent_tracker/helpers/hooks/pre_llm_harness.py`, timeout 10 | Template + Git hook |
| `telemetry.shared_metrics.enabled` / `send` | `false` / `false` | Template |
| Internal keys (`_config_version`, `_default_plugins_installed`, `_left_core_installed`, `onboarding`, `models_discovered`) | Hermes-managed runtime state | Not tracked; recreated by Hermes |

---

## 5. External dependencies

| Dependency | Detail | In Git? |
| --- | --- | --- |
| Docker Engine / Compose v2 (Linux containers) | Host prerequisite; amd64 and arm64 image paths. | Documented in `docker/hermes/README.md` |
| Hermes base image | `nousresearch/hermes-agent@sha256:31757ca295c4f050a47c2712bf9f2dcb5bc5d0ce3478c9709aa730d81388638b` (pinned in `docker/agent-dev/Dockerfile` and `docker/hermes/compose.yaml`). | Yes (digest pinned) |
| Package/tool download sources | Debian/Ubuntu apt, npm (`ctx7` 0.13.6), GitHub releases (`nix-portable` v012, `gh`, `shfmt`, `yq`, `actionlint`, `betterleaks`, etc.), rustup, PyPI (dev-venv), Docker Hub. | Version pins in `Dockerfile`; network needed at build |
| Published image registry | Optional `HERMES_IMAGE=registry/repo@sha256:<digest>` for reproducible deploys. | Not in Git (operator registry) |
| GitHub | `https://github.com/Centameta/{agent_tracker,nixy-edge,labwired,centameta.com}.git`; `gh` auth as `ilhangrn` (PAT contents read/write). | Repo URLs in docs; token **No — Secret** |
| Model providers | Primary coralbricks plus fallbacks tokenlab-amd, opencode-zen, openrouter, nvidia, kilocode, gemini. | Endpoints in template; keys **No — Secret** (`/opt/data/.env`) |
| Google Drive connector | Hosted `googledrive` connector, OAuth2 via Nous Portal; Drive `Hermes/` folder id `1luuM3TG75ibDnQhHmGDrp_834IBmZELq`; 1,000 calls/day quota guard. | Inventory + IDs in Git; OAuth **No — Secret** |
| Nous Portal account | Hosts connector OAuth and hosted plugins; re-authorize after a move. | **No — Secret** |
| Hosted plugins | `google`, `hermes-mobile-app-connector` (push relay), `memory-wiki`, `qqbot`, `weixin`. | Inventory in Git; runtime auth **No** |
| Host loopback port | `127.0.0.1:9120` → container `9120`; keep loopback-only. | Compose + docs |
| Host paths / UID-GID | `$HERMES_DATA_DIR`, `$HERMES_WORKSPACE_DIR`, repo checkout, `PUID`/`PGID`; container runs unprivileged. | `.env.example` |
| Other work repositories | `nixy-edge`, `labwired`, `centameta.com` cloned into `/workspace`. | Separate Git remotes |

---

## 6. Gaps: what is still missing today for a full rebuild

1. **Secrets are not recoverable from Git by design.** A new host needs the 8
   provider keys, GitHub PAT, dashboard password, and Drive OAuth
   re-provisioned. The names and locations are documented; the values are not.
2. **`cron/jobs.json` has no tracked export.** `helpers/config/schedules.md`
   documents all 12 jobs (id, schedule, script/skills, deliver, locks), but the
   job prompts (e.g. triage, monthly checks, news watchlist) live only in
   `jobs.json` and must come from a private backup or be rewritten.
3. **Custom skills are not tracked.** The 5 non-bundled skills
   (`drive-kanban-inbox` incl. `inbox_state.py`, `hermes-kanban-task-management`,
   `kanban-board-triage`, `kanban-reporting`, `pre-check`) live only in
   `/opt/data/skills`. Back them up or track them separately.
4. **`kanban-judge` plugin is not tracked.** It enforces the review lane
   (`pre_tool_call` blocks `kanban_complete` in implementer runs); copy it from
   backup or re-create it on a new host.
5. **Historical state is backup-only.** `kanban.db`, `state.db`, cron
   databases, and `hermes_one/` history are not reconstructible from Git; the
   only backup is the host-side data directory plus Drive `Hermes/reference/`
   for the three JSONL logs.
6. **`SOUL.md`/memories drift is now detectable but not automatic.** Run
   `bash docker/hermes/sync-state.sh --check`; wiring it to a scheduled check
   would need a new cron job (out of scope here; no live cron changed).
7. **`docs/INDEX.md` still reports 11 cron jobs** (live count is 12 since
   `809a95ac3936` was added); refresh it in a docs pass.

---

## 7. Verification commands

```sh
# tracked state matches the running container (exit 0)
bash docker/hermes/sync-state.sh --check

# offline tests for the sync script (9 passed)
bash docker/hermes/tests/sync-state.test.sh

# no secrets in the tracked state directory
betterleaks dir --no-banner --redact --exit-code 1 docker/hermes/state

# container toolchain after a rebuild (All 40 tool checks passed.)
docker compose exec hermes bash /workspace/agent_tracker/docker/agent-dev/verify-tools.sh

# live inventory (tools, skills, plugins, cron, connectors)
docker compose exec hermes python3 /workspace/agent_tracker/helpers/scripts/hermes_health_scan.py --json
```
