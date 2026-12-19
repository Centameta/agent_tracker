# Agent Helpers

Reusable Hermes agent assets for Centameta nodes, version-controlled in
`Centameta/agent_tracker`. Nothing here may contain secrets, tokens, `.env`
files, binaries, logs, downloaded Drive content, or runtime state.

## Index

| Path | What it does |
|---|---|
| `README.md` | This index: layout, env var names, and new-node reproduction steps. |
| `scripts/` | Reusable automation and utility scripts. |
| `scripts/README.md` | Purpose, runtime, and env vars for each script. |
| `scripts/pull_drive.py` | Mirrors the Google Drive `Hermes/` folder to a local directory via the existing Hermes Google Drive connector (list + download only; state-based skip). |
| `scripts/preflight-check.sh` | Daily read-only pre-flight fact sheet: provider pings (primary + fallback), fallback chain, gateway/cron status, and `/workspace/nixy-edge` git status. Redacts secrets. |
| `scripts/publish_preflight.py` | No-agent pre-flight report publisher: formats and uploads `preflight-check.md` to Drive, with readback verification. |
| `scripts/ci_local.sh` | Local CI parity runner for nixy-edge (no nix): mirrors the `.github/workflows/ci.yml` check block. |
| `scripts/board_query.py` | Read-only SQLite query helper for kanban/state/cron databases. |
| `scripts/task_commit.sh` | Task branch creation and checkpoint commit helper (refuses direct main pushes). |
| `scripts/agent_usage_report.py` | Per-session and per-model token usage report from `state.db`. |
| `templates/` | The 5 reference Markdown templates used by Kanban ingestion, pre-flight reports, and daily summaries. |
| `templates/README.md` | Purpose and placeholders for each template. |
| `templates/task-inbox.md` | Task file format for `Hermes/kanban-inbox/pending/` (validated by the inbox ingestion routine). |
| `templates/preflight-check.md` | Report format for `Hermes/kanban-reports/<date>/preflight-check.md`. |
| `templates/daily-summary.md` | Reviewer-facing daily summary format for `Hermes/kanban-reports/<date>/daily-summary.md`. |
| `templates/task-report.md` | Per-task detail report format stored under `tasks/<task_id>-<slug>.md`. |
| `templates/rejected-note.md` | Exact note appended to invalid inbox task files before moving them to `rejected/`. |
| `mcp/` | Sanitized MCP server config manifests (server names, commands/URLs, env var NAMES only). |
| `mcp/README.md` | Active MCP status, manifest schema, and how to add a server without committing secrets. |
| `mcp/servers.json` | Active MCP manifest. Currently empty: `hermes mcp list` reports no MCP servers configured. |
| `connectors/` | Connector definitions and required scopes/permissions (no tokens). |
| `connectors/README.md` | Active connector status, auth model, and verification commands. |
| `connectors/connectors.json` | Machine-readable connector definitions (currently the connected `googledrive` hosted connector). |
| `plugins/` | Inventory of active plugins/extensions with version and purpose. |
| `plugins/README.md` | Inventory notes and how to reinstall/enable plugins on a new node. |
| `plugins/inventory.md` | Human-readable inventory: installed official plugins and enabled bundled plugins. |
| `plugins/plugins.json` | Machine-readable export of enabled plugins (name, version, source, purpose). |
| `tools/` | Custom tool wrappers and schemas used by Hermes on this node. |
| `tools/README.md` | Toolset snapshot and how wrappers/schemas map to scripts and Kanban tools. |
| `tools/wrappers.json` | Manifests for the local script wrappers (`pull_drive.py`, `preflight-check.sh`). |
| `tools/kanban-tools.json` | Schema manifest for the `kanban_*` tools used by board workers. |
| `config/` | Node configuration documentation. |
| `config/schedules.md` | Active Hermes cron routines, schedules/intervals, delivery, and script/skill bindings. |

## Required env vars (names only)

Provider and runtime:

- `HERMES_HOME` — Hermes home directory (default `/opt/data`).
- `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY` — primary model provider key (`key_env` in `config.yaml`).
- `CORALBRICKS_API_KEY` — optional alias read first by `preflight-check.sh`.
- `OPENCODE_ZEN_API_KEY` — fallback model provider key (OpenCode Zen).

Optional overrides for `pull_drive.py`:

- `PULL_DRIVE_ROOT_ID`, `PULL_DRIVE_TARGET`, `PULL_DRIVE_STATE`, `PULL_DRIVE_LOG`.

Plugin/platform env vars (only if the corresponding plugin is enabled; see
`plugins/inventory.md`):

- `GOOGLE_API_KEY` or `GEMINI_API_KEY` (`google`)
- `HERMES_MOBILE_PUSH_RELAY_URL`, `HERMES_MOBILE_PUSH_INSTALL_KEY` (`hermes-mobile-app-connector`)
- `QQ_APP_ID`, `QQ_CLIENT_SECRET`, `QQ_STT_API_KEY` (`qqbot`)
- `WEIXIN_ACCOUNT_ID`, `WEIXIN_TOKEN` (`weixin`)

Connector credentials (Google Drive) are OAuth tokens managed by Nous Portal
via `hermes connectors`; they are never stored in this repository.

## Reproduce the setup on a new node

1. **Install Hermes Agent** in the container (matching `v1.0.7`, upstream
   `364f6582`, Python 3.14.9, install dir `/opt/hermes`), or a compatible
   version. Confirm with `hermes --version`.
2. **Clone this repository** and keep the `helpers/` tree available at a stable
   path — the live node uses `/workspace/agent_tracker/helpers`. Make the
   scripts executable: `chmod +x helpers/scripts/preflight-check.sh helpers/scripts/pull_drive.py helpers/scripts/publish_preflight.py helpers/scripts/ci_local.sh helpers/scripts/board_query.py helpers/scripts/task_commit.sh helpers/scripts/agent_usage_report.py`.
3. **Configure secrets out of band**: put provider keys in `$HERMES_HOME/.env`
   (mode `0600`) or the secret store. Never commit them. Verify names only,
   e.g. `cut -d= -f1 "$HERMES_HOME/.env"`.
4. **Install and enable plugins** listed in `plugins/inventory.md`:
   `hermes plugins install <name>` then `hermes plugins enable <name>`, and
   verify with `hermes plugins list --enabled`.
5. **Connect hosted apps**: `hermes connectors connect googledrive`, then
   confirm `googledrive` shows `connected` in `hermes connectors list`.
6. **MCP**: `hermes mcp list` should show no servers unless a manifest in
   `mcp/` is intentionally populated. Add servers with `hermes mcp add` and
   record only names/commands/URLs/env var names in `mcp/servers.json`.
7. **Link the scripts directory**: Hermes cron only accepts `script:` filenames
   that resolve inside `$HERMES_HOME/scripts/` (absolute paths, `..` traversal,
   and per-file symlinks pointing outside are rejected). On the live node
   `/opt/data/scripts` is a directory symlink to this repo:
   `ln -sfn /workspace/agent_tracker/helpers/scripts "$HERMES_HOME/scripts"`.
8. **Recreate schedules** from `config/schedules.md` with `hermes cron add`
   (or restore the cron store) and pass the bare filename for `--script`
   (e.g. `--script preflight-check.sh`, `--script pull_drive.py`). Verify with
   `hermes cron list` and `hermes cron doctor` (no script-path issues).
9. **Verify**:
   - `bash helpers/scripts/preflight-check.sh` (read-only fact sheet)
   - `/opt/hermes/.venv/bin/python helpers/scripts/pull_drive.py` (Drive mirror)
   - `hermes plugins list --enabled`, `hermes connectors list`, `hermes mcp list`, `hermes cron list`
10. **Hygiene**: ensure `.gitignore` excludes `.env`, `*.env`, credentials,
    logs, downloaded Drive content, and other runtime output before committing.
