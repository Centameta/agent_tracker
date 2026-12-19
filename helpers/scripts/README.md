# helpers/scripts

Reusable automation for the Hermes node. These are the canonical copies:
`/opt/data/scripts` is a **directory symlink** to this folder
(`/opt/data/scripts -> /workspace/agent_tracker/helpers/scripts`), so the
Hermes cron entries that store the bare filenames (`pull_drive.py`,
`preflight-check.sh`) resolve here. Hermes only runs cron scripts that
resolve inside `$HERMES_HOME/scripts/`; absolute paths, `..` traversal, and
per-file symlinks pointing outside that directory are rejected at run time.

| File | Purpose | Runtime | Env vars (names only) |
|---|---|---|---|
| `pull_drive.py` | Mirrors the Google Drive `Hermes/` folder to a local directory using the existing Hermes Google Drive connector (read-only against Drive: list + download). Skips unchanged files via a JSON state file. | `/opt/hermes/.venv/bin/python` (Hermes venv, stdlib + Hermes connector dispatch) | `HERMES_HOME`, `PULL_DRIVE_ROOT_ID`, `PULL_DRIVE_TARGET`, `PULL_DRIVE_STATE`, `PULL_DRIVE_LOG` |
| `preflight-check.sh` | Daily read-only pre-flight fact sheet: UTC time, 1-token chat + `/models` pings for primary (CoralBricks) and fallback (OpenCode Zen) providers, `hermes fallback list`, gateway/cron status, and `/workspace/nixy-edge` git status. Never prints secret values. | `bash` + `curl` + `python3` | `HERMES_HOME`, `CORALBRICKS_API_KEY` (or `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY`), `OPENCODE_ZEN_API_KEY` |

## Notes

- Cron wiring lives in `../config/schedules.md`: jobs `327779e2fa11`
  (pre-flight, `script: preflight-check.sh`) and `173533a81db1` (Drive pull,
  `script: pull_drive.py`). Keep `/opt/data/scripts` as a directory symlink to
  this folder; do not replace it with per-file symlinks or absolute `script:`
  values — Hermes blocks both.
- `pull_drive.py` defaults: root folder `1luuM3TG75ibDnQhHmGDrp_834IBmZELq`,
  target `/opt/data/hermes_one/drive`, state
  `/opt/data/hermes_one/state/pull_drive_state.json`, log
  `/opt/data/hermes_one/logs/pull_drive.log`.
- `preflight-check.sh` is read-only for repos and Kanban state. It loads
  `$HERMES_HOME/.env` without echoing values and redacts key-shaped strings
  from CLI output.
- Do not add `.env` files, logs, downloaded Drive content, or state files here.
