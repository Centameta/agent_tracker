# Active Schedules & Routines

Hermes cron jobs for profile `default` on this node, regenerated from live
`/opt/data/cron/jobs.json` on **2026-12-26 15:01 UTC** (14 jobs, `updated_at`
`2026-12-26T15:00:51Z`). All schedules are in **UTC** (every job carries
`timezone: UTC`; the scheduler timezone is `UTC`). PST = UTC-8, PDT = UTC-7.

## Job table

| Job ID | Name | UTC cron | UTC fires | PST / PDT | Mode | Script / skills | Deliver | Drive calls per run | Lock | On failure |
|---|---|---|---|---|---|---|---|---|---|---|
| `327779e2fa11` | Daily pre-flight check | `0 1 * * *` | daily 01:00 | 17:00 (prev day) / 18:00 | No-agent script | `script: publish_preflight.py` | `local` | ≤4 (`FIND_FILE` probe + folder lookup + `CREATE_FILE_FROM_TEXT` + readback `FIND_FILE`) | `/opt/data/state/preflight-publish.lock` (`RunLock`, non-blocking, 25 min stale steal) | non-zero exit recorded in `executions.db`; quota pre-check exits `SKIPPED_*` without connector calls; log `hermes_one/logs/preflight_publish.log` |
| `173533a81db1` | Drive pull (Hermes mirror) | `15 6 * * *` | daily 06:15 | 22:15 (prev day) / 23:15 | No-agent script | `script: pull_drive.py` | `local` | 1 (`LIST_CHANGES` idle tick); ~24-call folder refresh once per week (`PULL_DRIVE_FOLDER_REFRESH_HOURS=168`); +1 per new/changed file | `/opt/data/state/pull-drive.lock` (`RunLock`, non-blocking, 30 min stale steal) | exit 3 on connector error → `last_failure` + `cron_incidents`; 429/`DAILY_LIMIT_REACHED` → `SKIPPED_QUOTA`, no retry storm; log `hermes_one/logs/pull_drive.log` |
| `f46459e995a7` | Lessons/decisions log Drive backup (end of day) | `50 23 * * *` | daily 23:50 | 15:50 / 16:50 | **No-agent script** | `script: lessons_push.py` (covers `lessons.jsonl`, `decisions.jsonl`, `health.jsonl` + both READMEs) | `local` | 1 folder `FIND_FILE` listing when unchanged (skip); +1 `EDIT_FILE`/`CREATE_FILE_FROM_TEXT` + 1 readback `FIND_FILE` per changed file; retries an empty listing | `/opt/data/state/lessons-push.lock` (`RunLock`, non-blocking, 25 min stale steal) | exit 1 refused (invalid lessons/decisions/health log, no Drive call), 2 local log missing, 3 Drive error, 75 rate limited; quota pre-check exits 0 with `SKIPPED_*`; log `hermes_one/logs/lessons_push.log`; backups `hermes_one/backups/lessons/` (newest 20 per file) |
| `809a95ac3936` | Daily agent records maintenance | `40 22 * * *` | daily 22:40 | 14:40 / 15:40 | **No-agent script** | `script: records_maintenance.py` (memory, `decisions.jsonl`, `lessons.jsonl`, `health.jsonl`, reference docs) | `local` | 0 (local files only; the 23:50 UTC backup cron pushes afterward) | pre-change backups in `hermes_one/backups/records-maintenance/`; atomic writes preserve line order | exit 0 run complete and logs valid, 1 a JSONL log still invalid (schema error left untouched), 2 usage/I/O; report `hermes_one/reports/maintenance/records_maintenance_<YYYY-MM-DD>.md`; `--dry-run` for manual checks |
| `4d991337313c` | Director daily decision summary | `30 8 * * *` | daily 08:30 | 00:30 / 01:30 | **No-agent script** | `script: director_daily_summary.py` (reads `decisions.jsonl` for the last complete UTC day) | `push,bot-chat:default` | 0 (local file only) | Hermes per-job run guard + direct digest write | exit 1 invalid log line (nothing written), 2 unreadable log or bad `--day` → `cron_incidents`; stdout = the digest; output `hermes_one/reports/director/daily_decisions_<day>.md`; `--day`, `--no-write`, `--json` for manual checks |
| `0056d53bceea` | Director wake gate | `*/10 * * * *` | every 10 min | :00, :10, :20, :30, :40, :50 | **No-agent script** | `script: director_wake.py` + `helpers/config/director_wake.json` (plain-script trigger check, 0 LLM tokens on quiet ticks; on a trigger runs one bounded `hermes -p director chat --oneshot -Q --format text --max-turns 60 --run-budget 1500`; on a Director rate/usage-limit failure switches to covering mode: default agent covers in light mode via `hermes -p default chat` and the Director is retried every 10 min) | `local` | 0 (read-only `kanban.db`, local git index, `gh pr list` only) | `/opt/data/state/director-wake.lock` (non-blocking, overlapping ticks skipped) + Hermes per-job run guard | quiet tick exits 0 with empty stdout + one log line `check result=quiet active=N triggers=none …`; wake failures recorded in `/opt/data/state/director-wake.json` (`last_wake_result`, `last_wake_rc`, `last_error_kind`) and retried next tick until `daily_cap` (6 provisional); covering mode logs `handover to=default reason=director_rate_limit …` / `handover to=director reason=director_recovered …` and refuses priority/plan changes; cap reached logs `suppressed reason=daily_cap`; log `hermes_one/logs/director_wake.log` |
| `8d548e868aab` | Kanban inbox ingestion | `20 * * * *` | hourly at :20 | :20 every hour | Agent + pre-run script | `script: inbox_precheck.py` (wake gate) + skill `drive-kanban-inbox` | `inbox` | 1 (`FIND_FILE` listing) when empty — agent skipped; 3–4 per pending `.md` file when it wakes | `/opt/data/state/inbox-precheck.lock` (pre-run `RunLock`) + per-run `inbox_state.py` lock `/opt/data/state/drive-inbox-state.json` | pre-run non-zero exit → tick recorded failed, agent not spawned; `[CRON_FAILURE]` first line on agent errors; 3-strike quarantine to `rejected/`; log `hermes_one/logs/inbox_precheck.log` + `drive_inbox.log` |
| `35318e83e806` | Kanban board triage | `5 */2 * * *` | every 2 h at :05 | 22:05 (prev day) / 23:05 … | Agent | skills `kanban-board-triage`, `hermes-kanban-task-management`, `github` | `inbox` | 0 (no Drive prompt; `gh`/git only) | Hermes per-job run guard (non-blocking: a second tick logs `Job '…' already running — skipping`) + fire claim in `jobs.json` | provider errors recorded in `cron/usage_audit.jsonl` + `executions.db`; `cron_incidents` on repeated failures |
| `bf06eea8ca08` | News for daystart | `0 8 * * 1-5` | weekdays 08:00 | 00:00 / 01:00 | Agent | none (prompt; web search watchlist) | `push,bot-chat:default` | 0 | Hermes per-job run guard | failure delivered to `deliver` target; `failure_streak`/`cron_incidents` |
| `151b2cce08f6` | Morning briefing | `45 8 * * *` — active again (was paused 2026-12-21, live `state: scheduled`, last run 2026-12-26 08:47 ok) | daily 08:45 | 00:45 / 01:45 | Agent | none (prompt; calendar/weather/mail — connectors not connected) | `push,bot-chat:default` | 0 | Hermes per-job run guard | failure delivered to `deliver` target; `failure_streak`/`cron_incidents`; pause/resume with `hermes cron pause\|resume 151b2cce08f6` |
| `ea0aeb679760` | Daily system report | `0 9 * * *` | daily 09:00 | 01:00 / 02:00 | **No-agent script** | `script: system_report_collect.py` (`--mode daily`, last complete UTC day) | `push,bot-chat:default` | **0** (reporting never imports the Drive connector; local ledger/DBs only) | Hermes per-job run guard + atomic snapshot/report writes | non-zero exit → `cron_incidents`; script stdout = the ≤1-screen report; outputs `hermes_one/reports/{snapshots,daily}/…` + `issue_state.json` + `state/system_report_heartbeat.json` |
| `e314bc598be1` | system-report-weekly | `0 10 * * 1` | Mondays 10:00 | 02:00 / 03:00 | Agent + pre-run script | `script: system_report_weekly_diff.py` (prints `weekly_diff_<day>.json`) → lean turn writes `reports/weekly/system_report_<day>.md` | `push,bot-chat:default` | **0** (reads the local diff JSON + `known_issues.txt` only) | Hermes per-job run guard | pre-run non-zero exit → tick failed, agent not spawned; agent reads only the diff JSON |
| `3d13d38bb144` | Monthly system needs check | `0 11 1 * *` | monthly, 1st 11:00 | 03:00 / 04:00 | Agent | skill `hermes-kanban-task-management` | `inbox` | 0 | Hermes per-job run guard | failure delivered to `inbox`; idempotency key `system-needs-check-MONTH` prevents duplicate cards |
| `f91ea5e7d9fa` | Monthly agent stack inventory | `30 11 1 * *` | monthly, 1st 11:30 | 03:30 / 04:30 | Agent | none (prompt; read-only local inventory) | `inbox` | 0 | Hermes per-job run guard | failure delivered to `inbox`; read-only report only |

## Collision check (LLM jobs)

Minutes used by agent jobs: `:00` (news, 08:00 weekdays; weekly system report,
Mondays 10:00 — 2 h apart), `:20` (inbox, hourly), `:05` (triage,
every 2 h), `:00` and `:30` (monthly jobs, 1st of month 11:00/11:30). The
paused briefing would have used `:45`. **No two LLM jobs share
an (hour, minute) slot**, so the provider's `HTTP 429: subscription allows 1
request at a time` guard is not provoked by simultaneous fires. Script jobs
(`01:00` pre-flight, `09:00` daily system report, `06:15` daily Drive pull,
`08:30` Director daily decision summary, `22:40` daily records maintenance,
`23:50` daily lessons-log backup) use no LLM requests. The Director wake gate
(`*/10`) is also a no-agent script: quiet ticks make 0 LLM requests; only a
trigger fires one bounded Director run (deduped 24 h per trigger signature,
`daily_cap` 6 provisional), so it does not collide with the agent slots. A
job that overruns into the next slot is the only remaining collision source — the per-job run guard
prevents same-job stacking, and the triage cadence (`*/2`) leaves 115 minutes
between ticks.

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
  `script: publish_preflight.py`, `script: inbox_precheck.py`,
  `script: lessons_push.py`), which resolve to
  `/workspace/agent_tracker/helpers/scripts/<script>` (mode `0755`). Repoint or
  re-create with `ln -sfn /workspace/agent_tracker/helpers/scripts /opt/data/scripts`.
- **Quota guard:** every Drive-touching script goes through
  `helpers/scripts/quota_guard.py` (shared UTC ledger
  `/opt/data/state/connector_ledger.db` + circuit state
  `/opt/data/state/quota_circuit.json`, 1,000 calls/day, 00:00 UTC reset,
  70 % warn / 85 % soft-stop / 100 % or `429 DAILY_LIMIT_REACHED` trip).
- **Log rotation:** `helpers/scripts/rotate_logs.py` (2 MB × 5 gzip backups)
  rotates `/opt/data/hermes_one/logs/{pull_drive,preflight_publish,drive_inbox,inbox_precheck,quota_guard,lessons_push}.log`.
  Each log writer self-rotates through `drive_common.append_run_log`, and
  `publish_preflight.py` runs a full sweep at 01:00 UTC (no extra cron job).
- **Logs (lessons, decisions, health):** `/opt/data/hermes_one/reference/lessons.jsonl`,
  `/opt/data/hermes_one/reference/lessons-README.md`,
  `/opt/data/hermes_one/reference/decisions.jsonl`,
  `/opt/data/hermes_one/reference/health.jsonl`, and
  `/opt/data/hermes_one/reference/decisions-and-health-README.md` are the local
  source of truth (outside the `pull_drive.py` mirror). Cron `f46459e995a7`
  (`lessons_push.py`) pushes them to Drive `Hermes/reference/` once a day at the
  end of the day (23:50 UTC); workers do not push per task (the task template
  keeps logs local until then). It validates all three logs first, pushes only
  changed md5s, keeps the newest 20 timestamped backups in
  `hermes_one/backups/lessons/`, and never pulls Drive over local (local wins;
  the difference is printed as a `NOTE:`). The weekly
  health line (`health_weekly.py`) is run manually until the human reviews the
  numbers once; no cron job is scheduled for it yet.
- **Records maintenance:** cron `809a95ac3936` (`records_maintenance.py`,
  daily 22:40 UTC, no agent, `deliver: local`) runs before the 23:50 UTC backup
  and checks `/opt/data/hermes_one/reference/{decisions,lessons,health}.jsonl`,
  `/opt/data/memories/{MEMORY,USER}.md`, and the markdown reference docs for
  schema errors, duplicates, stale entries, and conflicting rules. Clear
  conflicts are resolved in favor of the newest valid record by updating only
  the `status` field in place (`superseded` / `retired`) or prefixing duplicate
  memory entries `[INACTIVE <date>: ...]`; lines are never deleted or reordered.
  Ambiguous findings are left untouched in
  `hermes_one/reports/maintenance/records_maintenance_<YYYY-MM-DD>.md`.
- **Director decision logging and daily owner summary:** the Director logs
  every decision (task created, priority changed, plan changed, other) with
  `helpers/scripts/director_log_decision.py`, which appends to
  `/opt/data/hermes_one/reference/decisions.jsonl` with `timestamp` (ISO 8601
  UTC), `actor` (`director`), `action`, and its `why`; those are optional log
  fields, so older lines stay valid and unchanged (legacy Director lines start
  with `Director:` and still count). Cron `4d991337313c`
  (`director_daily_summary.py`, daily 08:30 UTC, no agent,
  `deliver: push,bot-chat:default`) renders the previous UTC day's Director
  decisions in plain language for the owner, writes
  `hermes_one/reports/director/daily_decisions_<YYYY-MM-DD>.md`, and exits 1
  without writing when the log has an invalid line. The 23:50 UTC backup pushes
  the updated log and `decisions-and-health-README.md` to Drive
  `Hermes/reference/`.
- **Director wake gate (cron `0056d53bceea`, live since 2026-12-26 14:40 UTC):**
  `helpers/scripts/director_wake.py` + config `helpers/config/director_wake.json`
  runs every 10 minutes as a no-agent script (deliver `local`). Decides with
  plain scripts only (0 LLM tokens): read-only `kanban.db`, local git unmerged
  paths, open PRs via `gh pr list`. Quiet tick: exit 0, no stdout, one log line
  `check result=quiet active=N triggers=none …`.
  - Wakes the Director (one bounded `hermes -p director chat --query-file …
    --oneshot -Q --format text --in /workspace/agent_tracker --max-turns 60
    --run-budget 1500`) only on a trigger: `board_empty` (nothing in
    triage/todo/ready/running/blocked/review), `card_stuck` (running heartbeat
    older than `stale_running_seconds` = 1800 s), `card_failing`
    (`consecutive_failures > 0` or `last_failure_error`), `repo_conflict`
    (unmerged index paths or an open PR `CONFLICTING`), `repo_checks_failing`
    (open PR with a failing check), `review_batch` (`review_batch_min` = 3
    done cards since the last wake, or one older than
    `review_max_age_seconds` = 6 h), `decision_needed` (blocked card). The
    wake prompt tells the Director to read `docs/director-operating-rules.md`
    first, then `docs/director-onboarding.md`, then the trigger evidence.
  - Spending guard: `daily_cap` = **6 provisional** wakes per UTC day (owner
    decision `t_4b33f188` sets the final value; `0` suppresses every wake),
    persisted in `/opt/data/state/director-wake.json` and incremented before
    the paid call; exceeding it suppresses the wake and logs
    `suppressed reason=daily_cap`. Unchanged event triggers are deduped per
    signature for `seen_ttl_seconds` (24 h). A failed Director call is recorded
    (`last_wake_result`, `last_wake_rc`, `last_error_kind`) and retried on the
    next tick; a non-blocking lock (`/opt/data/state/director-wake.lock`) skips
    overlapping ticks. Log `/opt/data/hermes_one/logs/director_wake.log`
    (rotated by `rotate_logs.py`).
  - Covering mode (Director unavailable): a Director call that fails with a
    usage or rate-limit error (`cover_error_kinds` = `rate_limit`) sets
    `cover_active` in the state file, logs
    `handover to=default reason=director_rate_limit …` and invokes the default
    agent in light mode only (`hermes -p default chat`, max-turns 25,
    run-budget 600, prompt `docs/director-covering-mode.md` first). The cover
    agent keeps the board moving with small safe tasks; priority and plan
    changes are refused (`director_log_decision.py` exits 2 on
    `priority_changed`/`plan_changed` while covering) and strategy triggers in
    `cover_refused_triggers` (`review_batch`) are deferred
    (`cover refused reason=covering_mode_limits`). While covering, the script
    retries the Director every `cover_retry_seconds` (600); a failed
    rate-limit retry does not consume `daily_cap`, a successful retry logs
    `handover to=director reason=director_recovered …`, counts as a wake and
    restores normal operation; the cap still guards paid retries
    (`cover retry suppressed reason=daily_cap`).
  - Manual checks: `python3 /opt/data/scripts/director_wake.py --dry-run`
    (read-only trigger preview) and `--self-test` (offline fixtures).
  - Live check 2026-12-26: first tick 14:40 UTC woke the Director once on
    `decision_needed` (blocked `t_4b33f188`, rc=0, 658.8 s, `wakes_today=1`);
    the 15:00 UTC tick was quiet after the 24 h trigger dedupe
    (`check result=quiet active=5 triggers=none`, empty stdout).
- **Local report ownership:** cron `ea0aeb679760` owns
  `/opt/data/hermes_one/reports/daily/` (`daily_system_<YYYY-MM-DD>.md` +
  `reports/snapshots/<YYYY-MM-DD>.json`); cron `e314bc598be1` owns
  `/opt/data/hermes_one/reports/weekly/` and `reports/snapshots/weekly_diff_<YYYY-MM-DD>.json`.
  `/opt/data/hermes_one/drive/` is the `pull_drive.py` mirror — nothing else
  writes there, and Drive uploads are opt-in only (`helpers/config/schedules.md`
  + `kanban-reporting` skill "Ownership Boundary").
- **System report pipeline (step 5):** collection is deterministic
  (`helpers/scripts/system_report_collect.py`, 0 LLM tokens, 0 Drive calls),
  synthesis is one lean weekly turn. Suppress known-benign findings by adding
  `<issue_key>  # <reason>` lines to
  `/opt/data/hermes_one/reports/known_issues.txt`; open issues age in
  `issue_state.json` (`NEW` / `OPEN (Nw)` / `REGRESSED` / `RESOLVED` /
  `SUPPRESSED`). The dead-man heartbeat is
  `/opt/data/state/system_report_heartbeat.json`.
- **Operator checklist (not observable from inside this container):**
  - [ ] Host-side Compose maps the webapp to loopback only:
        `127.0.0.1:9120:9120` (the container binds `webapp.host: 0.0.0.0` +
        `port: 9120` in `config.yaml:15-18`; the loopback restriction must
        come from the host port mapping).
  - [ ] `dashboard.basic_auth` stays enabled (`config.yaml:88-92` holds
        `username`, `password_hash`, `secret`).
  - [ ] `approvals.cron_mode` matches the intended policy (live value:
        `approve`, set 2026-12-20 09:00 UTC so triage ticks can merge
        locally verified PRs — passing local checks on `HEAD`; GitHub CI is
        not a merge gate; set `deny` with `hermes config set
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


## Pending wiring (not live yet)

- **Idle backlog replenishment** — `helpers/scripts/backlog_replenish.py`
  (not yet in the live cron table above; the script must be merged to `main`
  first because cron resolves bare script names through `/opt/data/scripts` →
  the live checkout, and adding a job changes live `cron/jobs.json`):
  - **Superseded for idle-board feeding by the Director wake gate — do not
    schedule both.** `backlog_replenish.py` queues a templated card without
    goal judgment; the Director wake gate wakes the Director on an empty board
    (and on finished/stuck/blocked work) so planning and priorities stay with
    the Director. Keep `backlog_replenish.py` unscheduled; retiring/archiving
    it is a separate follow-up card.
  - Runs only when the board is idle (`ready == 0` and `running == 0`), then
    selects one highest-priority unblocked task from roadmap milestones,
    recent `kanban-reports/`, open PRs/issues and the active products, renders
    a strict `helpers/templates/task-inbox.md` card, dedupes against
    non-archived cards and `kanban-inbox/pending/`, stops on pre-flight `FAIL`
    or missing-credential blockers, and queues one `ready`/`default` card.
  - State `/opt/data/state/backlog-replenish.json` (min interval 300 s,
    inter-queue cooldown 1800 s, daily cap 8); log
    `/opt/data/hermes_one/logs/backlog_replenish.log`; no LLM/Drive calls
    (only `gh pr list` / `gh issue list` while idle, skipped with
    `--no-github`).
  - Open PR candidates (including diffs under `helpers/scripts/`, `cron/` and
    `helpers/config/`) are normal merge-eligible cards: merge only after local
    checks pass on HEAD; record exact commands, pass/fail counts and untested
    checks in the PR comment; never merge over a check that actually ran and
    failed; GitHub CI is not a merge gate. Live-config drift baselines
    (`config.yaml`, `cron/jobs.json`, `SOUL.md`) are flagged for approval and
    never modified live.
  - Wire with:
    `hermes cron create "* * * * *" --name "Kanban idle replenish" --script backlog_replenish.py --deliver local --timezone UTC`
    (the default run queues; `--dry-run --show-body` previews, `--self-test`
    runs the offline fixture).
