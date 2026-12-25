User manages the host-side Docker container (rebuilds/redeploys) and expects Hermes to prepare Dockerfile/compose files for changes it needs.
§
User expects follow-up work after a task chain to be created as a Kanban card chained on its dependency, not a cron job.
§
User expects Hermes to be able to stop any running task on demand (reclaim is acceptable).
§
User prefers Kanban tasks kept small and chained (several ~20-30 min cards linked with --parent, design/steps carried in a repo file + checkpoint commits) over one long-running card; raising max_runtime to 5400 is only a stopgap after verifying progress.
§
Standing merge policy: SOUL.md is the source of truth — Hermes may autonomously merge verified, reviewed PRs in Centameta repos, including changes to helpers/scripts/, once local checks pass (green GitHub CI or recorded full local CI parity; never over red). The approvals deny list (force-push, gh repo/release delete, curl|sh, hermes config set/unset) stays in place; flag drift-baseline changes instead of modifying live config.
§
User expects empty/no-op Kanban cards (e.g. a card titled 'Hi' with no body, or test/accidental cards) to be ignored or closed as no-op — not marked blocked/needs_input, not turned into 'clarify intent' blockers, and not re-reported each tick.