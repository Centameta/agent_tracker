# Active Schedules & Routines

Hermes cron jobs for profile `default` on this node, from
`hermes cron list` / `$HERMES_HOME/cron/jobs.json` on 2026-12-19. All schedules
are in **UTC** (scheduler timezone `UTC`).

| Job ID | Name | Cron | Interval | Mode | Script / skill | Delivery | Last run |
|---|---|---|---|---|---|---|---|
| `bf06eea8ca08` | News for daystart | `0 8 * * 1-5` | Weekdays 08:00 UTC | Agent | none (prompt; web search watchlist) | `push,bot-chat:default` | 2026-12-18 09:28 ok |
| `151b2cce08f6` | Morning briefing | `45 8 * * *` | Daily 08:45 UTC | Agent | none (prompt; calendar/weather/mail) | `push,bot-chat:default` | not yet run |
| `ea0aeb679760` | Daily task report | `0 9 * * *` | Daily 09:00 UTC | Agent | skill `weekly-review-planning` | `push,bot-chat:default` | not yet run |
| `327779e2fa11` | Daily pre-flight check | `0 1 * * *` | Daily 01:00 UTC | No-agent script | `script: publish_preflight.py` → `/workspace/agent_tracker/helpers/scripts/publish_preflight.py` | `local` | 2026-12-19 01:02 ok (agent mode; switched to no-agent) |
| `8d548e868aab` | Kanban inbox ingestion | `15 1-23/2 * * *` | Every 2 hours at :15 (01:15–23:15 UTC) | Agent | skill `drive-kanban-inbox` | `inbox` | 2026-12-19 01:15 error (HTTP 429) |
| `173533a81db1` | Drive pull (Hermes mirror) | `15,45 * * * *` | Every 30 minutes at :15 and :45 | No-agent script | `script: pull_drive.py` → `/workspace/agent_tracker/helpers/scripts/pull_drive.py` | `local` | 2026-12-19 02:15 ok |

## Notes

- **Source of truth:** `hermes cron list` (or `$HERMES_HOME/cron/jobs.json`).
  This file is a snapshot; update it whenever a job is added, removed, or
  rescheduled.
- **Script resolution (why `script:` stays a bare filename):** Hermes only
  runs cron scripts that resolve inside `$HERMES_HOME/scripts/`
  (`/opt/data/scripts/` on this node). Absolute paths, `~` paths, `..`
  traversal, and file-level symlinks pointing outside that directory are
  rejected (`cron/scheduler_script.py::_resolve_script_path`; `hermes cron
  add/edit` refuses absolute paths). The scripts live in the repo, so
  `/opt/data/scripts` is a **directory symlink**:

  ```
  /opt/data/scripts -> /workspace/agent_tracker/helpers/scripts
  ```

  Cron entries keep `script: preflight-check.sh` / `script: pull_drive.py`,
  which therefore resolve to
  `/workspace/agent_tracker/helpers/scripts/<script>` (mode `0755`).
  Repoint or re-create it with:
  `ln -sfn /workspace/agent_tracker/helpers/scripts /opt/data/scripts`.
  Do **not** replace it with per-file symlinks or absolute `script:` values —
  both are blocked at run time.
- **Prompt references:** the `327779e2fa11` prompt's read-only fallback now
  runs `bash /workspace/agent_tracker/helpers/scripts/preflight-check.sh`.
  The other agent jobs invoke no scripts; `173533a81db1` names the script
  without a path.
- **Timezones:** all jobs use `UTC`; `0 1 * * *` pre-flight runs at 01:00 UTC.
  No systemd timer or crontab is active in this container; the
  `agent-control-plane` poller is documented separately in
  `agent-control-plane/README.txt` and uses its own in-repo scripts.
- **Recreate on a new node:** clone `Centameta/agent_tracker` to
  `/workspace/agent_tracker`, link the scripts directory
  (`ln -sfn /workspace/agent_tracker/helpers/scripts "$HERMES_HOME/scripts"`),
  then `hermes cron add` with the same name, cron expression, prompt/skill,
  and `--script <script-name>` where applicable; verify with
  `hermes cron list` and `hermes cron doctor`.
