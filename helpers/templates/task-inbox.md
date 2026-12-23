# Task: <Short imperative title>
- **Repo:** `/workspace/nixy-edge`
- **Priority:** `high | medium | low`
- **Branch/Base:** `main` (base branch; the worker names the branch `task/<task_id>-<short-slug>`)
- **Hotspots:** `<comma-separated files or none>`
- **Depends On:** `<task_id or none>`
- **Standards:** `reference/engineering-standards.md`, `reference/agent-best-practices.md`, `/opt/data/hermes_one/reference/lessons.jsonl`, `/opt/data/hermes_one/reference/decisions.jsonl`, `/opt/data/hermes_one/reference/health.jsonl`

## Description
<1-3 sentences on what needs to change and why.>

## Acceptance Criteria
- [ ] <Measurable check or test command>
- [ ] <Expected behavior>
- [ ] Branch committed cleanly; no unrelated files touched

## Workflow
- **Verify first:** record the starting branch/HEAD, `git status --porcelain`, and the baseline check results before editing.
- **Act:** make the smallest change that meets the acceptance criteria.
- **Re-verify:** re-run the same checks and record both results under `Verify (before → after)` in the report.
- **Self-review:** review the full diff against the acceptance criteria, Out of Scope, and `reference/engineering-standards.md`; write the result under `Self-review` in the report before closing.
- **Lessons in:** read the local `/opt/data/hermes_one/reference/lessons.jsonl` (source of truth; Drive `Hermes/reference/` is a scheduled backup) before starting and apply every line with status `new` or `adopted`.
- **Decisions in:** read the local `/opt/data/hermes_one/reference/decisions.jsonl` (source of truth; Drive `Hermes/reference/` is a scheduled backup) before starting; do not reverse an `active` decision without appending a new superseding line with `helpers/scripts/decisions_append.py`.
- **Decision out:** when this task makes a real choice (library, tool, branch strategy, file layout, provider order, or a choice against a documented rule), append one line to `/opt/data/hermes_one/reference/decisions.jsonl` with `helpers/scripts/decisions_append.py`, run `helpers/scripts/decisions_validate.py` until it exits 0, and record it under `Decision logged` in the report.
- **Health log:** `/opt/data/hermes_one/reference/health.jsonl` holds one measured line per week; compute it with `helpers/scripts/health_weekly.py` from `kanban-reports/` and never guess a value (unmeasurable values are `null` with the reason in `notes`). Run it manually for the current week and record the output under `Health log` in the report.
- **Lesson out:** before closing, append at least one evidence-backed line to `/opt/data/hermes_one/reference/lessons.jsonl` with `helpers/scripts/lessons_append.py`, run `helpers/scripts/lessons_validate.py` until it exits 0, and record the line under `Lesson logged` in the report. Do not push the logs to Drive per task: cron `f46459e995a7` backs up `lessons.jsonl`, `decisions.jsonl`, and `health.jsonl` to Drive `Hermes/reference/` once a day at the end of the day (23:50 UTC).

## Out of Scope / Constraints
- <e.g., Do not change public API, no new dependencies>
