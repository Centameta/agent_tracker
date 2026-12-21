# Active Schedules & Routines

Hermes cron jobs for profile `default` on this node, regenerated from live
`/opt/data/cron/jobs.json` on **2026-12-21 04:40 UTC** (7 jobs, `updated_at`
`2026-12-21T04:35:00Z`). All schedules are in **UTC** (every job carries
`timezone: UTC`; the scheduler timezone is `UTC`). PST = UTC-8, PDT = UTC-7.

## Job table

| Job ID | Name | UTC cron | UTC fires | PST / PDT | Mode | Script / skills | Deliver | Drive calls per run | Lock | On failure |
|---|---|---|---|---|---|---|---|---|---|---|
| `327779e2fa11` | Daily pre-flight check | `0 1 * * *` | daily 01:00 | 17:00 (prev day) / 18:00 | No-agent script | `script: publish_preflight.py` | `local` | ≤4 (`FIND_FILE` probe + folder lookup + `CREATE_FILE_FROM_TEXT` + readback `FIND_FILE`) | `/opt/data/state/preflight-publish.lock` (`RunLock`, non-blocking, 25 min stale steal) | non-zero exit recorded in `executions.db`; quota pre-check exits `SKIPPED_*` without connector calls; log `hermes_one/logs/preflight_publish.log` |
| `173533a81db1` | Drive pull (Hermes mirror) | `15 */2 * * *` | every 2 h at :15 | 17:15 (prev day) / 18:15 … | No-agent script | `script: pull_drive.py` | `local` | 1 (`LIST_CHANGES` idle tick); ~16-call folder refresh once per UTC day; +1 per new/changed file | `/opt/data/state/pull-drive.lock` (`RunLock`, non-blocking, 30 min stale steal) | exit 3 on connector error → `last_failure` + `cron_incidents`; 429/`DAILY_LIMIT_REACHED` → `SKIPPED_QUOTA`, no retry storm; log `hermes_one/logs/pull_drive.log` |
| `8d548e868aab` | Kanban inbox ingestion | `20,50 * * * *` | every 30 min at :20 and :50 | :20/:50 every hour | Agent + pre-run script | `script: inbox_precheck.py` (wake gate) + skill `drive-kanban-inbox` | `inbox` | 1 (`FIND_FILE` listing) when empty — agent skipped; 3–4 per pending `.md` file when it wakes | `/opt/data/state/inbox-precheck.lock` (pre-run `RunLock`) + per-run `inbox_state.py` lock `/opt/data/state/drive-inbox-state.json` | pre-run non-zero exit → tick recorded failed, agent not spawned; `[CRON_FAILURE]` first line on agent errors; 3-strike quarantine to `rejected/`; log `hermes_one/logs/inbox_precheck.log` + `drive_inbox.log` |
| `35318e83e806` | Kanban board triage | `5 */2 * * *` | every 2 h at :05 | 22:05 (prev day) / 23:05 … | Agent | skills `kanban-board-triage`, `hermes-kanban-task-management`, `github` | `inbox` | 0 (no Drive prompt; `gh`/git only) | Hermes per-job run guard (non-blocking: a second tick logs `Job '…' already running — skipping`) + fire claim in `jobs.json` | provider errors recorded in `cron/usage_audit.jsonl` + `executions.db`; `cron_incidents` on repeated failures |
| `bf06eea8ca08` | News for daystart | `0 8 * * 1-5` | weekdays 08:00 | 00:00 / 01:00 | Agent | none (prompt; web search watchlist) | `push,bot-chat:default` | 0 | Hermes per-job run guard | failure delivered to `deliver` target; `failure_streak`/`cron_incidents` |
| `151b2cce08f6` | Morning briefing | `45 8 * * *` — **PAUSED** 2026-12-21 04:35 UTC | would be daily 08:45 | 00:45 / 01:45 | Agent | none (prompt; calendar/weather/mail — connectors not connected) | `push,bot-chat:default` | 0 (paused; previously attempted unconnected calendar/mail connectors) | n/a while paused | paused (`enabled=false`, `state=paused`); resume with `hermes cron resume 151b2cce08f6` |
| `ea0aeb679760` | Daily task report | `0 9 * * *` | daily 09:00 | 01:00 / 02:00 | Agent | **no skill** (`weekly-review-planning` detached 2026-12-21); writes `/opt/data/hermes_one/reports/daily/<YYYY-MM-DD>-daily-task-report.md` | `push,bot-chat:default` | 0 (local-only; never touches Drive or the mirror) | Hermes per-job run guard | failure delivered to `deliver` target; cutoff/state in `/opt/data/hermes_one/state/daily-task-report.json` |

## Collision check (LLM jobs)

Minutes used by agent jobs: `:00` (news, 08:00 weekdays; daily report, 09:00),
`:20` and `:50` (inbox, hourly), `:05` (triage, every 2 h). The paused
briefing would have used `:45`. **No two LLM jobs share a minute**, so the
provider's `HTTP 429: subscription allows 1 request at a time` guard is not
provoked by simultaneous fires. Script jobs (`01:00`, `:15` even hours) use
no LLM requests; `01:00` is the only overlap with an agent slot and that slot
is empty. A job that overruns into the next slot is the only remaining
collision source — the per-job run guard prevents same-job stacking, and the
triage cadence (`*/2`) leaves 115 minutes between ticks.

## Notes

- **Source of truth:** `hermes cron list` / `$HERMES_HOME/cron/jobs.json`. This
  file is a snapshot; regenerate it whenever a job is added, removed, paused or
  rescheduled. Schedule changes go through the cron tool/CLI (which takes
  `cron/.jobs.lock`); never hand-edit `jobs.json`.
- **Script resolution (why `script:` stays a bare filename):** Hermes only runs
  cron scripts that resolve inside `$HERMES_HOME/scripts/` (`/opt/data/scripts/`
  on this node). Absolute paths, `~` paths, `..` traversal, and file-level
  symlinks pointing outside that directory are rejected
  (`cron/scheduler_script.py::_resolve_script_path`; `hermes cron add/edit`
  refuses absolute paths). The scripts live in the repo, so `/opt/data/scripts`
  is a **directory symlink**:

  ```
  /opt/data/scripts -> /workspace/agent_tracker/helpers/scripts
  ```

  Cron entries keep bare names (`script: pull_drive.py`,
  `script: publish_preflight.py`, `script: inbox_precheck.py`), which resolve to
  `/workspace/agent_tracker/helpers/scripts/<script>` (mode `0755`). Repoint or
  re-create with `ln -sfn /workspace/agent_tracker/helpers/scripts /opt/data/scripts`.
- **Quota guard:** every Drive-touching script goes through
  `helpers/scripts/quota_guard.py` (shared UTC ledger
  `/opt/data/state/connector_ledger.db` + circuit state
  `/opt/data/state/quota_circuit.json`, 1,000 calls/day, 00:00 UTC reset,
  70 % warn / 85 % soft-stop / 100 % or `429 DAILY_LIMIT_REACHED` trip).
- **Log rotation:** `helpers/scripts/rotate_logs.py` (2 MB × 5 gzip backups)
  rotates `/opt/data/hermes_one/logs/{pull_drive,preflight_publish,drive_inbox,inbox_precheck,quota_guard}.log`.
  Each log writer self-rotates through `drive_common.append_run_log`, and
  `publish_preflight.py` runs a full sweep at 01:00 UTC (no extra cron job).
- **Local report ownership:** cron `ea0aeb679760` owns
  `/opt/data/hermes_one/reports/daily/`. `/opt/data/hermes_one/drive/` is the
  `pull_drive.py` mirror — nothing else writes there, and Drive uploads are
  opt-in only (`helpers/config/schedules.md` + `kanban-reporting` skill
  "Ownership Boundary").
- **Operator checklist (not observable from inside this container):**
  - [ ] Host-side Compose maps the webapp to loopback only:
        `127.0.0.1:9120:9120` (the container binds `webapp.host: 0.0.0.0` +
        `port: 9120` in `config.yaml:15-18`; the loopback restriction must
        come from the host port mapping).
  - [ ] `dashboard.basic_auth` stays enabled (`config.yaml:88-92` holds
        `username`, `password_hash`, `secret`).
  - [ ] `approvals.cron_mode` matches the intended policy (live value:
        `approve`, set 2026-12-20 09:00 UTC so triage ticks can merge
        verified-green PRs; set `deny` with `hermes config set
        approvals.cron_mode deny` for the stricter default).
  - [ ] Non-container jobs (`daily_market`, `Agent Logs`, `gemini-prompt.md`)
        and other hosts sharing the Nous Portal quota are checked separately.
- **Config hot-reload:** `approvals.*`, `cron_mode` and other settings are
  read per call via `load_config_readonly()` (file-signature cache), so
  `config.yaml` edits apply to the next cron tick with **no gateway restart**.
  `webapp.host/port` changes DO require a restart — do not restart
  automatically.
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
