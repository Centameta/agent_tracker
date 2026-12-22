# <task_id>: <Title>
- **Status:** `done | blocked | failed`
- **Branch / Commit:** `<branch> @ <short-hash | uncommitted>`
- **PR:** `<link | none>`
- **Repo:** `/workspace/nixy-edge`
- **Date:** `<YYYY-MM-DD>`
- **Lesson logged:** `<date task_id — one-line lesson from /opt/data/hermes_one/reference/lessons.jsonl | none — reason>`
- **Decision logged:** `<date task_id — one-line decision from /opt/data/hermes_one/reference/decisions.jsonl | none — reason>`
- **Health log:** `<week line from /opt/data/hermes_one/reference/health.jsonl, with command output in Verified | none — reason>`

## Changed
- `<path/to/file>` — <1-line summary>

## Verify (before → after)
- **Before:** `<starting branch/HEAD, git status, and baseline check results>`
- **After:** `<the same checks re-run after the change, with results>`

## Verified
- **Command:** `<e.g., cargo test>`
- **Result:** `<X passed, Y failed, Z skipped>`

## Not Tested
- <what was skipped and why, or `none`>

## Self-review
- **Checked:** <full diff reviewed against the acceptance criteria, Out of Scope, and `reference/engineering-standards.md`>
- **Found:** <problems found, or `none`>
- **Fixed:** <what was fixed and re-reviewed, or `none`>

## Risks / Hotspots / Remaining
- <Uncommitted changes, shared hotspots like `apps/fleet-server/src/main.rs`, or follow-ups>

## Found, not fixed
- <Separate problem noticed but not fixed here, or `none`>

## Acceptance Criteria
- [x] <Criterion 1>
- [ ] <Criterion 2 — reason if unchecked>
