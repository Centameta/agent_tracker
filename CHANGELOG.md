# Changelog

All notable changes to agent_tracker are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Lessons-log workflow: `helpers/scripts/lessons_append.py` appends one validated JSONL lesson line and `helpers/scripts/lessons_validate.py` validates the whole log (also the `lessons-validate` pre-commit hook); task/report templates read the log at task start and record the `Lesson logged` line.
- Decisions-log workflow: `helpers/scripts/decisions_append.py` appends one validated decision line and `helpers/scripts/decisions_validate.py` validates the whole log (also the `decisions-validate` pre-commit hook); task/report templates read `decisions.jsonl` at task start, forbid reversing an `active` decision without a superseding line, and record the `Decision logged` line.
- Weekly health log: `helpers/scripts/health_weekly.py` computes one line per ISO week from `kanban-reports/` (tasks done, blocked, blocked by 429, reports with a real verification command; unmeasurable values are `null` with the reason in `notes`), `helpers/scripts/health_append.py` appends it, and `helpers/scripts/health_validate.py` validates the whole log (also the `health-validate` pre-commit hook); local `/opt/data/hermes_one/reference/health.jsonl` is the source of truth.
- `helpers/scripts/lessons_push.py` now backs up the local `decisions.jsonl`, `health.jsonl`, and `decisions-and-health-README.md` alongside the lessons log and README (validates all three logs before any Drive call, pushes only changed md5s, keeps local backups, local always wins).
- Lessons-log storage moved to the local `/opt/data/hermes_one/reference/lessons.jsonl` (source of truth) with `helpers/scripts/lessons_push.py` backing it up to Drive `Hermes/reference/` hourly and after each task close (validates first, pushes only changed md5s, keeps the newest 20 timestamped backups, never overwrites the local file); append/validate helpers, pre-commit hook, and task/report templates now point at the local path.
- `helpers/scripts/install-agent-tools.sh` + `docker/agent-dev/Dockerfile`: pinned installs for ctx7 (Context7 CLI) and nix-portable so the Tier 2 agent tools survive container rebuilds, with offline pytest coverage.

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
