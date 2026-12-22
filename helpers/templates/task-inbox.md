# Task: <Short imperative title>
- **Repo:** `/workspace/nixy-edge`
- **Priority:** `high | medium | low`
- **Branch/Base:** `main` (base branch; the worker names the branch `task/<task_id>-<short-slug>`)
- **Hotspots:** `<comma-separated files or none>`
- **Depends On:** `<task_id or none>`
- **Standards:** `reference/engineering-standards.md`, `reference/agent-best-practices.md`, `reference/lessons.jsonl`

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
- **Lessons in:** read `reference/lessons.jsonl` (Drive `Hermes/reference/`, local mirror `/opt/data/hermes_one/drive/reference/lessons.jsonl`) before starting and apply every line with status `new` or `adopted`.
- **Lesson out:** before closing, append at least one evidence-backed line with `helpers/scripts/lessons_append.py`, run `helpers/scripts/lessons_validate.py` until it exits 0, and record the line under `Lesson logged` in the report.

## Out of Scope / Constraints
- <e.g., Do not change public API, no new dependencies>
