# Changelog

All notable changes to agent_tracker are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Director decision logging and daily owner summary: `decisions.jsonl` gains optional `timestamp` (ISO 8601 UTC, whose UTC day must equal `date`), `actor`, and `action` (`task_created`/`priority_changed`/`plan_changed`/`other`) fields — validator, `decisions_append.py` flags, README, offline tests; existing lines stay valid and unchanged. `helpers/scripts/director_log_decision.py` logs one Director decision in a single step (auto-fills timestamp, date, `actor: director`, action, status, source; validates through `decisions_append.append_decision`; exits 2 and writes nothing on any invalid input). `helpers/scripts/director_daily_summary.py` (cron `4d991337313c`, daily 08:30 UTC, no agent, delivers `push,bot-chat:default`) renders the previous UTC day's Director decisions (records with `actor: director`, or older lines whose `decision` starts with `Director:`) as a short plain-language digest for the owner, prints it and writes `hermes_one/reports/director/daily_decisions_<YYYY-MM-DD>.md`; exit 1 invalid log line (nothing written), 2 unreadable log or bad `--day`.
- [`docs/director-onboarding.md`](docs/director-onboarding.md): short system map and operating guide the Director reads at each wake-up (document priority, hard limits, board mechanics, decision logging, open owner questions).
- Container portability inventory and restore path: `docs/portability/INVENTORY.md` lists every file, setting, and external dependency needed to rebuild the Hermes container and marks what is in Git; `docs/portability/RESTORE.md` is the fresh-host runbook; `docker/hermes/state/` holds reviewed tracked copies of `SOUL.md` and `memories/{MEMORY,USER}.md` plus a redacted `config.example.yaml`; `docker/hermes/sync-state.sh` (9 offline tests) pushes the tracked state one-direction repo → container with `--check` drift detection.
- Idle-board backlog replenishment: `helpers/scripts/backlog_replenish.py` treats `ready == 0 and running == 0` as idle and runs one deterministic replenishment pass (active products, roadmap milestones from `Hermes/reference/roadmap.md`, recent `kanban-reports/`, open PRs/issues via `gh`, pending inbox), drops human-action items (pre-flight `FAIL`, missing credentials, human-only roadmap/issue items), dedupes against non-archived cards and `kanban-inbox/pending/*.md`, renders a strict `task-inbox.md` body and queues one `ready`/`default` card via `hermes_cli.kanban_db.create_task`; loop guards (min interval, cooldown, daily cap) live in `/opt/data/state/backlog-replenish.json`; `--dry-run`, `--show-body`, `--self-test` (18 assertions), `--no-github`; offline pytest coverage in `helpers/scripts/tests/test_backlog_replenish.py`; cron wiring documented in `docs/INDEX.md` and `helpers/config/schedules.md` (not yet live).
- Daily system report now embeds the Hermes health scan: `hermes_health_scan.py` exposes `CHECKS` + `collect_all()`, and `system_report_collect.py` adds `collect_health_scan()`/`summarize_health_scan()` with a **Health scan** report section, missing-binary/scan-error/script-syntax/install-drift findings and anomalies, `SYSTEM_REPORT_HEALTH_SCAN`/`SYSTEM_REPORT_HEALTH_SCAN_SCRIPT` overrides, and offline tests.
- Lessons-log workflow: `helpers/scripts/lessons_append.py` appends one validated JSONL lesson line and `helpers/scripts/lessons_validate.py` validates the whole log (also the `lessons-validate` pre-commit hook); task/report templates read the log at task start and record the `Lesson logged` line.
- Decisions-log workflow: `helpers/scripts/decisions_append.py` appends one validated decision line and `helpers/scripts/decisions_validate.py` validates the whole log (also the `decisions-validate` pre-commit hook); task/report templates read `decisions.jsonl` at task start, forbid reversing an `active` decision without a superseding line, and record the `Decision logged` line.
- Weekly health log: `helpers/scripts/health_weekly.py` computes one line per ISO week from `kanban-reports/` (tasks done, blocked, blocked by 429, reports with a real verification command; unmeasurable values are `null` with the reason in `notes`), `helpers/scripts/health_append.py` appends it, and `helpers/scripts/health_validate.py` validates the whole log (also the `health-validate` pre-commit hook); local `/opt/data/hermes_one/reference/health.jsonl` is the source of truth.
- Daily agent-records maintenance: `helpers/scripts/records_maintenance.py` (cron `809a95ac3936`, 22:40 UTC, before the 23:50 UTC backup) checks memory, `decisions.jsonl`, `lessons.jsonl`, `health.jsonl`, and reference docs for schema errors, duplicates, stale entries, and conflicting rules; clear conflicts mark older records `superseded`/`retired` or `[INACTIVE ...]` in place without deleting lines, and ambiguous findings go to `hermes_one/reports/maintenance/records_maintenance_<YYYY-MM-DD>.md` (offline pytest coverage in `helpers/scripts/tests/test_records_maintenance.py`).
- `helpers/scripts/lessons_push.py` now backs up the local `decisions.jsonl`, `health.jsonl`, and `decisions-and-health-README.md` alongside the lessons log and README (validates all three logs before any Drive call, pushes only changed md5s, keeps local backups, local always wins).
- Lessons-log storage moved to the local `/opt/data/hermes_one/reference/lessons.jsonl` (source of truth) with `helpers/scripts/lessons_push.py` backing it up to Drive `Hermes/reference/` hourly and after each task close (validates first, pushes only changed md5s, keeps the newest 20 timestamped backups, never overwrites the local file); append/validate helpers, pre-commit hook, and task/report templates now point at the local path.
- `helpers/scripts/install-agent-tools.sh` + `docker/agent-dev/Dockerfile`: pinned installs for ctx7 (Context7 CLI) and nix-portable so the Tier 2 agent tools survive container rebuilds, with offline pytest coverage.

### Changed

- `docker/hermes/state/memories/USER.md` synced byte-for-byte with the aligned live copy: the standing merge policy now matches `SOUL.md` (autonomous merges of verified, reviewed Centameta PRs including `helpers/scripts/` when local checks pass; approvals deny list unchanged).
- `helpers/scripts/backlog_replenish.py` PR merge gate aligned with `SOUL.md`: open PR candidates touching `helpers/scripts/`, `cron/` or `helpers/config/` are normal merge-eligible cards (merge only after local checks pass on `HEAD`; record exact commands, pass/fail counts and untested checks in the PR comment; never merge over a check that actually ran and failed; GitHub CI is not a merge gate); live-config drift baselines (`config.yaml`, `cron/jobs.json`, `SOUL.md`) are flagged for approval and never modified live.
- `status_board.py` now detects missed cron ticks from each job's scheduler-declared `next_run_at` (grace 900 s, no execution since the due time) instead of the median gap of its last six completed runs, which flagged healthy jobs as `MISSED` after a schedule change (e.g. `pull_drive.py` 2-hourly → daily); the median-gap heuristic stays as a fallback for jobs without `next_run_at`, and the detail line shows the due time and overdue minutes.
- `inbox_precheck.py` now imports `connect_closing` from `hermes_cli.kanban_db_connect` (with `Path` `KANBAN_DB`) and fails closed when the Kanban lookup fails so Drive files stay pending instead of being treated as new, with offline tests for dispatchable-card creation and lookup failure.
- Drive cadence reduced (quota budget 1,000 calls/day): cron `f46459e995a7` (`lessons_push.py`) now runs once a day at the end of the day (23:50 UTC) instead of hourly and workers no longer run it per task (the task template keeps lessons/decisions/health logs local until the daily backup); cron `173533a81db1` (`pull_drive.py`) runs daily at 06:15 instead of every 2 h and its folder-map refresh default is now weekly (`PULL_DRIVE_FOLDER_REFRESH_HOURS=168`; new folders are learned from `LIST_CHANGES`); cron `8d548e868aab` (`inbox_precheck.py`) polls the Drive inbox hourly at :20 instead of every 30 min.
- `docs/INDEX.md` aligned to `SOUL.md` as the source of truth: merge gate wording (green GitHub CI or recorded full local CI parity, never over red), human-operator/standing-approval wording, the `Hermes/` Drive boundary, and the decide-don't-stall escalation rule.

## [0.1.0] - 2026-12-22

### Added

- Versioned baseline for the platform repository: `VERSION` and this changelog.
- [`docs/RELEASE_PROTOCOL.md`](docs/RELEASE_PROTOCOL.md): SemVer rules, branch
  and tag naming, Keep a Changelog format, and the cross-repo dependency release
  order for `agent_tracker`, `nixy-edge`, `labwired`, and `centameta.com`.
- [`helpers/scripts/release.py`](helpers/scripts/release.py): dry-run-by-default
  version bump, changelog promotion, tag check, release-order, and workspace
  audit helper, with an offline pytest suite in
  `helpers/scripts/tests/test_release.py`.

[Unreleased]: https://github.com/Centameta/agent_tracker/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Centameta/agent_tracker/releases/tag/v0.1.0
