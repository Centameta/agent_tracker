User manages the host-side Docker container (rebuilds/redeploys) and expects Hermes to prepare Dockerfile/compose files for changes it needs.
§
User expects follow-up work after a task chain to be created as a Kanban card chained on its dependency, not a cron job.
§
User expects Hermes to be able to stop any running task on demand (reclaim is acceptable).
§
User prefers Kanban tasks kept small and chained (several ~20-30 min cards linked with --parent, design/steps carried in a repo file + checkpoint commits) over one long-running card; raising max_runtime to 5400 is only a stopgap after verifying progress.
§
Standing merge policy: Hermes may autonomously merge green-CI PRs for docs/tests in Centameta repos, but must wait for the user's approval before merging PRs that touch helpers/scripts/ (live cron tree via /opt/data/scripts symlink) and must flag drift-baseline changes instead of modifying live config.
§
User expects empty/no-op Kanban cards (e.g. a card titled 'Hi' with no body, or test/accidental cards) to be ignored or closed as no-op — not marked blocked/needs_input, not turned into 'clarify intent' blockers, and not re-reported each tick.