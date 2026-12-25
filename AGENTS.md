# AGENTS.md

## What this repo is

`agent_tracker` holds Centameta's internal coding-agent setup: reusable Hermes
helper scripts, the Git-backed multi-node control plane, architecture/roadmap
docs, and the agent-dev Docker image. Customer services deploy separately and
do not depend on this tracker at runtime. Start with `README.md` and
`docs/INDEX.md`.

## Setup, build, run

There is no build step. Scripts run with `python3` (stdlib only, except where
`helpers/scripts/README.md` names the Hermes venv). The live node symlinks
`$HERMES_HOME/scripts` to `helpers/scripts/`, so Hermes cron entries can use
bare script filenames.

Docker image (only if you change `docker/agent-dev/`):

```sh
docker build -f docker/agent-dev/Dockerfile -t centameta-agent-dev:local .
```

## Tests and linters

Run from the repository root:

```sh
/opt/dev-venv/bin/python -m pytest helpers/scripts/tests -q
python3 agent-control-plane/scripts/validate_repo.py --root agent-control-plane
pre-commit run --all-files
shellcheck -x helpers/scripts/*.sh
shfmt -d -i 4 helpers/scripts/*.sh
actionlint
bash docker/agent-dev/verify-tools.sh
```

`pre-commit` runs only offline `repo: local` hooks defined in
`.pre-commit-config.yaml` (shellcheck, shfmt, actionlint, py_compile, JSON
validity, log validators, whitespace/EOF, cargo fmt when `Cargo.toml` exists).
CI runs `agent-control-plane/scripts/validate_repo.py` on every push
(`.github/workflows/validate.yml`).

## Code style and conventions

- Shell scripts in `helpers/scripts/*.sh`: 4-space indent (`shfmt -i 4`),
  shellcheck-clean.
- Python: standard library only; tests under `helpers/scripts/tests/` and
  `agent-control-plane/scripts/test_*.py`.
- `helpers/` must not contain secrets, tokens, `.env` files, binaries, logs,
  downloaded Drive content, or runtime state (`helpers/README.md`).
- `agent-control-plane/` is append-only: never edit or delete historical JSONL
  lines in `state/` or `logs/`; workers publish only to their own
  `nodes/<node_id>` branch, never to `main`; read
  `agent-control-plane/AGENTS.txt` before working there.
- Versioning and changelog rules: `docs/RELEASE_PROTOCOL.md` (Keep a Changelog
  + SemVer, `VERSION` is the version source).
- Never commit directly to `main`; use a task branch and open a PR.

## Key files and folders

- `helpers/scripts/` — canonical helper/cron scripts (index in
  `helpers/scripts/README.md`); `helpers/scripts/tests/` — pytest suite
- `helpers/templates/`, `helpers/config/`, `helpers/tools/`,
  `helpers/connectors/`, `helpers/mcp/`, `helpers/plugins/` — inventories and
  templates (no secrets)
- `agent-control-plane/` — control plane: `AGENTS.txt`, `README.txt`,
  `scripts/` (`validate_repo.py`, `node_probe.py`, `index_state.py`,
  `sync_and_claim.sh`), `nodes/`, `projects/`, `guidelines/`, `skills/`,
  `notes/`, `state/`, `logs/`
- `docker/agent-dev/` — `Dockerfile`, `README.md`, `verify-tools.sh`
- `docker/hermes/` — portable gateway Compose deployment and runbook
- `docs/INDEX.md` — map of repos, container, Drive folders, workflows
- `docs/RELEASE_PROTOCOL.md`, `docs/runbooks/ubuntu-pilot.md`,
  `docs/architecture/platform-and-security.md`
- `reference/` — reference notes; `ROADMAP.md`, `CHANGELOG.md`, `VERSION`

## Do not touch

- Historical lines in `agent-control-plane/state/*.jsonl` and `logs/*.jsonl`
  (append only; concurrent edits are a merge hazard).
- `main` branch directly; `nodes/**` claims are reconciled by workflow, not
  hand-merged.
- Any secrets, credentials, `.env` files, logs, Drive downloads, or runtime
  state under `helpers/`.

## Engineering standards

Follow the Centameta engineering standards and agent best practices in the
Hermes reference folder (Google Drive `Hermes/reference/`):
`engineering-standards.md` and `agent-best-practices.md`.
