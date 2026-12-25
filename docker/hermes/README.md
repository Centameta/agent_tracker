# Hermes Docker deployment

This is the portable Compose deployment. It builds the
[agent-dev image](../agent-dev/README.md), mounts this checkout at
`/workspace/agent_tracker`, and stores Hermes configuration and state outside
Git. The UI is published on host loopback only. Use Docker Engine or Docker
Desktop with Compose v2 and Linux containers. The image build has amd64 and
arm64 paths. Compose configuration and build-context checks passed on Linux
amd64; a full fresh-install smoke test remains to be run.

## New installation

From `docker/hermes/` in your checkout, prepare the defaults below. Use an
unprivileged Docker host account. If you choose custom paths in `.env`, create
those directories and the scripts link there instead.

```sh
cp -n .env.example .env
# Set PUID and PGID in .env to the output of id -u and id -g on Linux.
umask 077
mkdir -p runtime/data/cache/scratch runtime/workspace
ln -s /workspace/agent_tracker/helpers/scripts runtime/data/scripts
docker compose config --quiet
docker compose build
docker compose run --rm --no-deps hermes hermes webapp password
docker compose up -d --wait --wait-timeout 180
docker compose ps
curl -fsS http://127.0.0.1:9120/api/health
```

Run the `ln` command only for a new data directory. On an existing data
directory, check that `scripts` points at the canonical scripts or reconcile
the files it contains before changing it. The data and workspace need to be
writable by the container UID/GID. Host port `9120` can be overridden with
`HERMES_WEBAPP_PORT` (the container always listens on `9120`).
Set the dashboard password before first startup. Hermes requires authentication
for the container's non-loopback listener even though Docker publishes it only
to host loopback. A restored installation with dashboard authentication already
configured does not need a new password.

## Reproduce a release on another server

Deploy the same Git commit and image digest. The image contains Hermes and the
toolchain; the checkout supplies bind-mounted scripts. Neither contains the live
Hermes data directory.

On the build host, start from a clean checkout of the Git revision you intend
to release. From the repository root, set `REGISTRY_REPO` to a registry image
repository you control, then run:

```sh
set -eu
: "${REGISTRY_REPO:?Set REGISTRY_REPO to the registry image repository}"
test -z "$(git status --porcelain)" || { echo "Release checkout must be clean" >&2; exit 1; }
revision=$(git rev-parse --verify HEAD)
docker build -f docker/agent-dev/Dockerfile \
  --label "org.opencontainers.image.revision=$revision" \
  -t "$REGISTRY_REPO:$revision" .
docker push "$REGISTRY_REPO:$revision"
```

Record the Git commit, the `sha256` digest printed by the push, and the platform
of the built image. A single-platform image must match the new server's
platform. Record the previous working revision and digest for rollback.

On the new server:

1. Check out the recorded commit. Prepare a separate data directory and
   workspace with the permissions and scripts link described in
   [New installation](#new-installation). In `docker/hermes/.env`, set
   `HERMES_IMAGE` to `registry/repository@sha256:<recorded-digest>` and set the
   host UID/GID and port. Do **not** run the local `docker compose build` step.
2. Authenticate to the registry if needed. From `docker/hermes/`, pull and
   check the pair before starting:

   ```sh
   docker compose pull hermes
   bash verify-release.sh
   ```

3. Configure or restore Hermes state. On a fresh state directory, run
   `docker compose run --rm --no-deps --pull never hermes hermes webapp password`
   to set the dashboard password. Start without a build or tag resolution:

   ```sh
   docker compose up -d --no-build --pull never --wait --wait-timeout 180
   docker compose ps
   docker compose exec hermes bash /workspace/agent_tracker/docker/agent-dev/verify-tools.sh
   ```

   Verify the configured provider and model, connectors, skills and schedules,
   then run an isolated Kanban task before enabling unattended work. Nix may
   need network access and a writable cache on first use. Matching the image
   does not pin hosted model behavior or reproduce private state.

The preflight checks the checkout and image pair, not registry trust or the
contents of a backup. Use a trusted registry and do not put credentials in the
image, Git, or release metadata.

## Configure the agent

The Compose `.env` controls host paths, UID/GID and ports. Hermes itself
reads `/opt/data/config.yaml` and `/opt/data/.env`. Use the setup UI at
`http://127.0.0.1:9120`, or run `docker compose exec hermes hermes setup`
and restart the service after setup. Put provider keys only in the Hermes
data directory or your secret backend. Do not copy production credentials
into the checkout, build arguments, or the Compose `.env`.

- Authenticate GitHub and external connectors for this installation if
  needed. Do not copy tokens or assume a cached connector catalog proves
  access. See the [connector inventory](../../helpers/connectors/).
- Review the [skills, plugins, and MCP inventories](../../helpers/) before
  enabling integrations. Host-specific MCP paths, connector credentials,
  separately installed skills/plugins, and checkout repositories must be
  provisioned or restored separately.
- Use the [schedule inventory](../../helpers/config/schedules.md) when
  configuring cron. No production schedules are automatically imported into
  a fresh installation.
- Clone additional work repositories into the workspace directory. The
  current `agent_tracker` checkout is always mounted at the canonical path.

Keep the loopback binding. If administering a remote host, use an SSH tunnel
or an appropriately authenticated private access layer rather than publishing
the dashboard to the internet.

## Tracked agent state and sync

`SOUL.md` and the memory files define agent behavior but live in the data
directory. Tracked copies are kept in [`state/`](state/README.md) and pushed
one-direction (repo → container) so the two cannot drift apart:

```sh
bash docker/hermes/sync-state.sh --check   # exit 1 when the container differs
bash docker/hermes/sync-state.sh --dry-run # show what would change
bash docker/hermes/sync-state.sh           # copy tracked files into $HERMES_HOME
```

`state/config.example.yaml` is a redacted template of `config.yaml` (dashboard
auth blanked); it is not synced automatically. The full file/setting/dependency
inventory and fresh-host steps are in
[`docs/portability/INVENTORY.md`](../../docs/portability/INVENTORY.md) and
[`docs/portability/RESTORE.md`](../../docs/portability/RESTORE.md).

## Move or recover an existing installation

1. Stop the old gateway for a consistent backup. Back up the entire Hermes
   data directory privately and preserve permissions and symlinks. It holds
   configuration, cron/jobs, databases, memory, skills, credentials, and
   dependency state. Do not add the backup to Git.
2. Restore the backup on the new host, or point `HERMES_DATA_DIR` at the
   existing data directory if moving Compose on the same host. Set the
   workspace and UID/GID in the new Compose `.env`. Verify `/opt/data/scripts`
   still maps to `/workspace/agent_tracker/helpers/scripts`.
3. Re-provision host-specific mounts or credentials, using a local override
   outside Git if needed. Start only one gateway per data directory to avoid
   double cron runs and concurrent state writes. Confirm health, connector
   authorization, and expected schedules before resuming unattended work.

The repository is enough to build and boot a fresh gateway, but not to
recover private settings or historical runtime data without a backup.

## Operations

Run from `docker/hermes/`:

```sh
docker compose logs -f hermes
docker compose exec hermes bash /workspace/agent_tracker/docker/agent-dev/verify-tools.sh
docker compose exec hermes python3 /workspace/agent_tracker/helpers/scripts/hermes_health_scan.py --json
docker compose stop hermes
```

The full health scan expects an initialized profile with cron state and a
connector ledger. A fresh profile can report those sections missing.
Startup refreshes the selected dependency environment for the image's lock
file. If it reports `fallback` or drift persists, check the startup log and
run the health scan; don't edit `/opt/hermes/.venv` or delete persisted
dependency state manually.

The default Hermes base is pinned by digest. To upgrade, set
`HERMES_BASE_IMAGE` to the new digest, back up live data, and test the build and
gateway on a separate project, port, and data directory before rollout.
Keep the prior image tag and data backup for rollback.

## Runtime patches (usage-audit fallback fields)

The daily system report counts model fallbacks from `cron/usage_audit.jsonl`. The
scheduler records the primary model only, so the collector reads optional
`fallbacks` (count) and `fallback_model` fields from each row and falls back to
its old model-mix heuristic when they are absent. `/opt/hermes` is read-only in
the container, so the scheduler/agent side is kept as patch files applied at
image build time:

```sh
cd /opt/hermes
patch -p1 < /workspace/agent_tracker/docker/hermes/patches/0001-fallback-counter.patch
patch -p1 < /workspace/agent_tracker/docker/hermes/patches/0002-usage-audit-fallbacks.patch
patch -p1 < /workspace/agent_tracker/docker/hermes/patches/0003-wire-agent-into-audit.patch
```

The patches add a per-fire `_provider_fallback_count` on the agent, write
`fallbacks` and `fallback_model` into each `usage_audit.jsonl` row, and pass the
agent into `_FireAudit`. Re-verify against the new base digest when upgrading.
