# helpers/templates

The 5 reference Markdown templates used by the Drive Kanban inbox, the daily
pre-flight check, and Kanban reporting. Copied verbatim from the Google Drive
`Hermes/templates/` folder on 2026-12-19 (no content changes).

| File | Used by | Placeholders |
|---|---|---|
| `task-inbox.md` | Task files dropped in `Hermes/kanban-inbox/pending/`; validated by the `drive-kanban-inbox` routine. | `<Short imperative title>`, repo path, priority, branch/base, hotspots, dependency, standards paths, description, acceptance criteria, verify-act-re-verify workflow, lessons/decisions in and out, health log |
| `preflight-check.md` | `Hermes/kanban-reports/<YYYY-MM-DD>/preflight-check.md` written by the daily pre-flight routine. | date, timestamp, status values, latency/details, actions |
| `daily-summary.md` | `Hermes/kanban-reports/<YYYY-MM-DD>/daily-summary.md` (reviewer-facing index). | repo/branch/HEAD, board counts, task rows, artifact links |
| `task-report.md` | Per-task detail file `tasks/<task_id>-<slug>.md` linked from `daily-summary.md`. | task id/title, status, branch/commit, PR link, lesson logged, decision logged, health log, changed files, verify before/after, verification, not tested, self-review, risks, found-not-fixed |
| `rejected-note.md` | Appended to invalid inbox task files before they are moved to `rejected/`. | rejection date and missing required field names |

The templates use `/workspace/nixy-edge` as the example repo path; substitute
the target repository when applying them. Do not modify the copies in Drive
from an ingestion run. Every task worker reads `reference/engineering-standards.md`,
`reference/agent-best-practices.md`, the local lessons log
`/opt/data/hermes_one/reference/lessons.jsonl`, and the local decisions log
`/opt/data/hermes_one/reference/decisions.jsonl` (source of truth; Drive
`Hermes/reference/` is a scheduled backup pushed by
`helpers/scripts/lessons_push.py`) before starting; it must not reverse an
`active` decision without a new superseding line. Workers append at least one
lesson line with `helpers/scripts/lessons_append.py`, append a decision line
with `helpers/scripts/decisions_append.py` when they make a real choice, and
record the weekly line from `/opt/data/hermes_one/reference/health.jsonl`
(`helpers/scripts/health_weekly.py`). Logs are local-only during a task; cron
`f46459e995a7` backs them up to Drive `Hermes/reference/` once a day at the end
of the day (23:50 UTC), so workers do not run `lessons_push.py`.
