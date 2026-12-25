# Hermes container restore runbook (fresh host)

**Scope:** bring the Hermes gateway up on a new Docker host from
`agent_tracker` plus documented secrets. Two paths:

- **Fresh install** — new data directory, new board/sessions, re-provisioned
  secrets. Everything below except §7.
- **Continuity restore** — also restore a private backup of the old
  `$HERMES_DATA_DIR` so board history, sessions, cron jobs, skills, plugins and
  logs survive. Do §1–§7.

See [INVENTORY.md](INVENTORY.md) for what each file is and whether it is in Git.
Never put a secret in the checkout, Compose `.env`, build args, or Git.

---

## 1. Prerequisites (new host)

- Linux host with Docker Engine or Docker Desktop and **Compose v2**, Linux
  containers, amd64 or arm64.
- Unprivileged host account; record `id -u` and `id -g` for `PUID`/`PGID`.
- Outbound HTTPS for GitHub, the image registry, apt/npm/rustup/PyPI at build
  time, model providers, and the Drive connector.
- Host loopback port `9120` free (or set `HERMES_WEBAPP_PORT`).
- Disk for the data directory (allow several GB; `state.db` was ~254 MB on the
  old host) and the workspace.
- `git`, `curl`, `gh` (GitHub CLI) on the host for provisioning.

## 2. Get the code

```sh
mkdir -p ~/hermes_one
git clone https://github.com/Centameta/agent_tracker.git ~/hermes_one/agent_tracker
cd ~/hermes_one/agent_tracker
git rev-parse HEAD        # record this commit; pin it on the new host
```

Clone the other product repositories into the workspace directory if tasks
need them (`nixy-edge`, `labwired`, `centameta.com`):

```sh
mkdir -p ~/hermes_workspace
for r in nixy-edge labwired centameta.com; do
  git clone "https://github.com/Centameta/$r.git" "$HOME/hermes_workspace/$r"
done
```

For a reproducible release, deploy the same commit and image digest per
[`docker/hermes/README.md`](../../docker/hermes/README.md) ("Reproduce a release
on another server"); `docker/hermes/verify-release.sh` checks the pair.

## 3. Prepare directories and Compose `.env`

```sh
cd ~/hermes_one/agent_tracker/docker/hermes
cp -n .env.example .env
# Edit .env:
#   PUID=<id -u>  PGID=<id -g>
#   HERMES_DATA_DIR=/home/<user>/hermes_docker/data
#   HERMES_WORKSPACE_DIR=/home/<user>/hermes_workspace
#   HERMES_WEBAPP_PORT=9120
#   HERMES_IMAGE=registry/repository@sha256:<digest>   # only for a published release
umask 077
mkdir -p "$HERMES_DATA_DIR/cache/scratch" "$HERMES_WORKSPACE_DIR"
ln -sfn /workspace/agent_tracker/helpers/scripts "$HERMES_DATA_DIR/scripts"
docker compose config --quiet
```

`$HERMES_DATA_DIR` and `$HERMES_WORKSPACE_DIR` must be writable by the container
UID/GID. The `scripts` symlink target is the **container** path
(`/workspace/agent_tracker/helpers/scripts`); it resolves inside the container
because Compose bind-mounts the checkout there.

## 4. Provision secrets (never commit)

Create these in the data directory (mode `600`) or through the CLI:

| Secret | Location | How to provision |
| --- | --- | --- |
| 8 model-provider keys | `$HERMES_DATA_DIR/.env` | Copy the key names from `docker/hermes/state/config.example.yaml` (`key_env`) and set values from the operator secret store: `HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY`, `OPENCODE_ZEN_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`, `KILOCODE_API_KEY`, `NVIDIA_API_KEY`, `DEEPSEEK_API_KEY`, `TOKENLAB_AMD_API_KEY`. |
| Provider credential pool | `$HERMES_DATA_DIR/auth.json` | Run `hermes setup`, or restore the file from backup. |
| Dashboard password | `$HERMES_DATA_DIR/config.yaml` (`dashboard.basic_auth.password_hash`, `secret`) | Set `config.yaml` from `docker/hermes/state/config.example.yaml` first, then `docker compose run --rm --no-deps hermes hermes webapp password`. Do not hand-write the hash. |
| GitHub PAT | `$HERMES_DATA_DIR/.git-credentials`, `$HERMES_DATA_DIR/.config/gh/hosts.yml` | `gh auth login --hostname github.com --with-token` (PAT with contents read/write on the four Centameta repos), or restore both files. Also write `$HERMES_DATA_DIR/.gitconfig` with the `Hermes Agent <hermes@local>` identity and `helper = store --file=/opt/data/.git-credentials`. |
| Google Drive / hosted connectors | Nous Portal OAuth | Re-authorize the `googledrive` connector and any hosted plugins (`google`, `hermes-mobile-app-connector`, `memory-wiki`, `qqbot`, `weixin`) through the setup UI / portal. Tokens never live in Git. |

A fresh `config.yaml` can be copied from the template before first start:

```sh
install -m 600 docker/hermes/state/config.example.yaml "$HERMES_DATA_DIR/config.yaml"
```

## 5. Sync tracked agent state (repo → container)

```sh
bash docker/hermes/sync-state.sh --check   # expect missing files on a fresh data dir
bash docker/hermes/sync-state.sh           # writes SOUL.md + memories/*.md into $HERMES_DATA_DIR
bash docker/hermes/sync-state.sh --check   # expect: state in sync (3 files)
```

Default target is `$HERMES_HOME` (`/opt/data` inside the container); from the
host pass `--data-dir "$HERMES_DATA_DIR"`. The repo copy is authoritative for
`SOUL.md` and the two memory files; never edit the container copy directly.

## 6. Build or pull, then start

Fresh install (build locally):

```sh
cd ~/hermes_one/agent_tracker/docker/hermes
docker compose build
docker compose run --rm --no-deps hermes hermes webapp password
docker compose up -d --wait --wait-timeout 180
docker compose ps
curl -fsS http://127.0.0.1:9120/api/health
```

Published release (digest-pinned, no build):

```sh
docker compose pull hermes
bash verify-release.sh
docker compose run --rm --no-deps --pull never hermes hermes webapp password
docker compose up -d --no-build --pull never --wait --wait-timeout 180
docker compose ps
```

## 7. Restore continuity data (only for a move/recovery)

Only one gateway may use a data directory at a time.

1. **On the old host**, stop the gateway for a consistent backup:
   `docker compose stop hermes`. Back up the whole `$HERMES_DATA_DIR`
   privately, preserving permissions and symlinks (`tar --numeric-owner -cpf`
   or `rsync -a`); it holds config, cron, databases, memory, skills, plugins,
   credentials, and dependency state. Do not add the backup to Git.
2. **On the new host**, extract the backup into the new `$HERMES_DATA_DIR`
   before starting the gateway. Keep mode `600` on `.env`, `auth.json`,
   `config.yaml`, and `.git-credentials`.
3. Confirm the scripts link still maps to the canonical checkout:
   `readlink -f "$HERMES_DATA_DIR/scripts"` → `/workspace/agent_tracker/helpers/scripts`
   (the container path). If it is missing or wrong, re-run the `ln -sfn` from §3.
4. Re-apply tracked state so the repo wins over any older backup copy:
   `bash docker/hermes/sync-state.sh --data-dir "$HERMES_DATA_DIR"`.
5. Re-provision any host-specific mounts, credentials, or plugin auth that do
   not travel with the backup; keep local overrides outside Git.

Cron jobs come back with `cron/jobs.json` in the backup. Without a backup,
recreate them from `helpers/config/schedules.md` with `hermes cron create`
(never hand-edit `jobs.json`); note that the prompts are not in Git.

## 8. Verify before enabling unattended work

```sh
# from docker/hermes/
docker compose exec hermes bash /workspace/agent_tracker/docker/agent-dev/verify-tools.sh
docker compose exec hermes python3 /workspace/agent_tracker/helpers/scripts/hermes_health_scan.py --json
docker compose exec hermes hermes cron list
docker compose exec hermes hermes plugins list
gh auth status
```

Checklist:

- [ ] `http://127.0.0.1:9120/api/health` returns OK; dashboard login works.
- [ ] `verify-tools.sh` → `All 40 tool checks passed.`
- [ ] `hermes_health_scan.py --json` exits 0 (a fresh profile may report missing
      cron/connector sections until they are configured).
- [ ] `sync-state.sh --check` → `state in sync (3 files)`.
- [ ] Provider/model and fallback chain match `config.yaml` (7 fallbacks).
- [ ] Cron: 12 jobs expected on a restored installation; none on a fresh one
      until recreated. Confirm expected schedules and next run times.
- [ ] Connectors: Drive probe succeeds (`FIND_FILE` on `Hermes/`), `gh`
      authenticated, plugins enabled as intended.
- [ ] Run one isolated Kanban task end-to-end before enabling unattended cron
      and before letting triage merge PRs.
- [ ] Keep the dashboard bound to host loopback; use SSH tunnel or a private
      authenticated layer for remote access.

## 9. Rollback

- Keep the previous working Git commit, image digest, and a data-directory
  backup. To roll back, check out the previous commit, set `HERMES_IMAGE` to the
  previous digest, stop the gateway, restore the previous data backup, and
  start with `docker compose up -d --no-build --pull never`.
- For a bad tracked-state edit, revert the commit in Git and re-run
  `sync-state.sh`.

## 10. Known limitations

- Matching the image does not pin hosted model behavior, provider availability,
  or Drive/connector state.
- Secrets, dashboard auth, GitHub PAT, and Drive OAuth must be re-provisioned;
  they are intentionally not in Git.
- Historical board/session/cron history is only as current as the private data
  backup; Drive `Hermes/reference/` only backs up `lessons.jsonl`,
  `decisions.jsonl`, and `health.jsonl` (daily at 23:50 UTC).
- `nix` (nix-portable) may need network access and a writable cache on first
  use; `/tmp` is `noexec`, so keep `PROOT_TMP_DIR` under `$HOME/.cache`.
