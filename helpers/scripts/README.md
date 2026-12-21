# helpers/scripts

Reusable automation for the Hermes node. These are the canonical copies:
`/opt/data/scripts` is a **directory symlink** to this folder
(`/opt/data/scripts -> /workspace/agent_tracker/helpers/scripts`), so the
Hermes cron entries that store the bare filenames (`pull_drive.py`,
`preflight-check.sh`) resolve here. Hermes only runs cron scripts that
resolve inside `$HERMES_HOME/scripts/`; absolute paths, `..` traversal, and
per-file symlinks pointing outside that directory are rejected at run time.

|| File | Purpose | Runtime | Env vars (names only) ||
||---|---|---|---|
|| `quota_guard.py` | Shared UTC connector-call ledger + quota circuit breaker: SQLite ledger `/opt/data/state/connector_ledger.db` (schema: `ts_utc`, `utc_day`, `caller_job_id`, `caller_type`, `connector`, `op`, `status`, `error_code`, `request_id`, `latency_ms`, `retry_count`, `dry_run`, `warn`, `source_key`), circuit state `/opt/data/state/quota_circuit.json`. Thresholds: 70% WARN (once/UTC day), 85% soft-stop blocks low-priority sync (`pull_drive`), 100% or any `429 DAILY_LIMIT_REACHED` trips the circuit until next 00:02 UTC (one alert/UTC day, auto-reset). Subcommands: `status`, `summary --day`, `trip --reason`, `reset`, `reconcile-agent-calls --day`, `purge --days`. | `python3` (stdlib) | `QUOTA_LEDGER_DB`, `QUOTA_STATE_PATH`, `QUOTA_CONFIG_PATH`, `QUOTA_LOCK_PATH`, `QUOTA_EVENT_LOG`, `QUOTA_DAILY_LIMIT`, `QUOTA_WARN_PCT`, `QUOTA_SOFT_STOP_PCT`, `QUOTA_HARD_STOP_PCT`, `QUOTA_JITTER_SECONDS`, `QUOTA_RETENTION_DAYS`, `QUOTA_MAX_5XX_RETRIES` |
|| `pull_drive.py` | Mirrors the Google Drive `Hermes/` folder to a local directory using the existing Hermes Google Drive connector (read-only against Drive: list + download). Skips unchanged files via a JSON state file. | `/opt/hermes/.venv/bin/python` (Hermes venv, stdlib + Hermes connector dispatch) | `HERMES_HOME`, `PULL_DRIVE_ROOT_ID`, `PULL_DRIVE_TARGET`, `PULL_DRIVE_STATE`, `PULL_DRIVE_LOG` |
| `drive_inbox.py` | No-agent Kanban inbox ingestion: lists `Hermes/kanban-inbox/pending/` via the Google Drive connector, downloads new `.md` files, validates Title / Description / Acceptance Criteria, creates one ready Kanban task per valid file (assignee `default`, idempotency key from filename), and records processed file ids + modifiedTime in a JSON state file so reruns are idempotent and silent. Malformed files are reported to stderr and recorded as rejected without creating cards. Read-only against Drive. Supports `--dry-run`, `--folder-id`, `--state`, `--json`. | `/opt/hermes/.venv/bin/python` (Hermes venv, stdlib + Hermes connector dispatch + `kanban_db`) | `HERMES_HOME`, `DRIVE_INBOX_FOLDER_ID`, `DRIVE_INBOX_STATE`, `DRIVE_INBOX_LOG`, `DRIVE_INBOX_KANBAN_DB` (optional DB override) |
|| `preflight-check.sh` | Daily read-only pre-flight fact sheet: UTC time, 1-token chat + `/models` pings for primary (CoralBricks) and fallback (OpenCode Zen) providers, `hermes fallback list`, gateway/cron status, and `/workspace/nixy-edge` git status. Never prints secret values. Uses a unique body file per probe so a failed curl cannot show a stale prior response. | `bash` + `curl` + `python3` | `HERMES_HOME`, `CORALBRICKS_API_KEY` (or `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY`), `OPENCODE_ZEN_API_KEY` |
|| `publish_preflight.py` | No-agent pre-flight publisher: runs `preflight-check.sh`, formats the `preflight-check.md` template, ensures `Hermes/kanban-reports/<date>/` exists, uploads the report through the Google Drive connector, and verifies it with a readback `FIND_FILE`. Exit 0 ok, 2 auth/connector, 3 other, 75 rate-limited. | `/opt/hermes/.venv/bin/python` | `HERMES_HOME`, `PREFLIGHT_REPORTS_FOLDER_ID`, `PREFLIGHT_PUBLISH_LOG` |
|| `ci_local.sh` | Local CI parity runner for `/workspace/nixy-edge`: mirrors the `.github/workflows/ci.yml` command block (fmt, clippy, tests, cross-target checks, trunk build, bench checks) without nix. Supports `--list`, `--only REGEX`, `--skip-bench`, `--keep-going`, `--repo PATH`. | `bash` + `cargo` + `trunk` | `NIXY_EDGE_REPO` (optional) |
|| `board_query.py` | Read-only SQLite query helper for `kanban.db`, `state.db`, and cron DBs: `stats`, `tasks`, `task <id>`, `runs <id>`, `tables <db>`, `query <db> "<SELECT>"`. Opens every DB with `mode=ro` and rejects write/DDL SQL. | `python3` (stdlib) | `HERMES_HOME` (optional) |
|| `task_commit.sh` | Task branch + checkpoint helper: `start <repo> <task-id> <slug>` creates/switches `task/<id>-<slug>`, `checkpoint <repo> "<msg>"` commits all changes, `status <repo>`, `push <repo>` (refuses main/master). | `bash` + `git` | none |
|| `agent_usage_report.py` | Token/usage summary from `state.db` (`session_model_usage` + `sessions`): totals, top sessions by input tokens, per-model breakdown. Supports `--days N`, `--top N`, `--json`. | `python3` (stdlib) | `HERMES_HOME` (optional) |
|| `check_drive_access.py` | Fast read-only Google Drive connector health check: minimal FIND_FILE call against configured folder. Exit 0 OK (prints latency), 2 auth/scope failure, 75 rate limit (429). Never prints secrets. Supports `--folder-id`, `--json`. | `/opt/hermes/.venv/bin/python` (Hermes venv) | `HERMES_HOME`, `CHECK_DRIVE_FOLDER_ID` (or `PULL_DRIVE_ROOT_ID`) |
|| `install_hooks.sh` | Installs the offline pre-commit hook in a target repo: runs `pre-commit install --allow-missing-config` so `.git/hooks/pre-commit` runs the repo's `repo: local` hooks. Idempotent; refuses paths without `.git` or `.pre-commit-config.yaml`. | `bash` + `pre-commit` | none |

## Notes

- Cron wiring lives in `../config/schedules.md`: jobs `327779e2fa11`
  (pre-flight, `script: publish_preflight.py`), `173533a81db1` (Drive pull,
  `script: pull_drive.py`). Keep `/opt/data/scripts` as a directory symlink to
  this folder; do not replace it with per-file symlinks or absolute `script:`
  values — Hermes blocks both.
- `pull_drive.py` defaults: root folder `1luuM3TG75ibDnQhHmGDrp_834IBmZELq`,
  target `/opt/data/hermes_one/drive`, state
  `/opt/data/hermes_one/state/pull_drive_state.json`, log
  `/opt/data/hermes_one/logs/pull_drive.log`.
- Quota ledger + circuit breaker: every script-side `googledrive` call is gated by `quota_guard.check()` before dispatch and recorded with `quota_guard.record()` after (including retries and failures) by `pull_drive.py` (priority `low`), `inbox_precheck.py` and `publish_preflight.py` (priority `high`). Agent-side connector calls are backfilled from `/opt/data/state.db` with `quota_guard.py reconcile-agent-calls --day YYYY-MM-DD` (idempotent `source_key = agent:<message_id>:<call_id>:<index>`). When the circuit is open or the caller is soft-stopped, scripts make zero outbound calls, log `status=SKIPPED_QUOTA_CIRCUIT_OPEN` / `SKIPPED_SOFT_STOP`, and exit 0 so cron does not storm `[CRON_FAILURE]`.
- 5xx retry collision: the Hermes gateway client (`/opt/hermes/tools/connectors/gateway/client.py`, `_MAX_RETRIES = 1`, `_RETRY_ONCE_STATUSES = {502, 503, 504}`) already retries once. Wrapper scripts retry once more by default (`QUOTA_MAX_5XX_RETRIES=1`) with bounded backoff + jitter, so the worst case is 2 wrapper attempts × 2 client attempts = 4 HTTP attempts for one logical call. Set `QUOTA_MAX_5XX_RETRIES=0` to rely on the client retry alone; every wrapper attempt is a ledger row with `retry_count` 0, 1, ….
- `preflight-check.sh` is read-only for repos and Kanban state. It loads
  `$HERMES_HOME/.env` without echoing values and redacts key-shaped strings
  from CLI output.
- Do not add `.env` files, logs, downloaded Drive content, or state files here.
