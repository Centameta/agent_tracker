# Tracked Hermes agent state

The live Hermes data directory (`$HERMES_HOME`, `/opt/data` inside the
container) is bind-mounted from the host and is not in Git. The files in this
directory are the parts that define agent behavior and are safe to track:
they are copied from `/opt/data`, reviewed for private content, and kept here
as the source of truth.

| Tracked file | Live path | Notes |
| --- | --- | --- |
| `SOUL.md` | `/opt/data/SOUL.md` | System prompt / operating charter. No secrets. |
| `memories/MEMORY.md` | `/opt/data/memories/MEMORY.md` | Persistent agent notes. Contains Drive folder IDs and the `gh` account name, both already documented in `docs/INDEX.md`; no credentials. |
| `memories/USER.md` | `/opt/data/memories/USER.md` | User preferences. No secrets. |
| `config.example.yaml` | — | Redacted template of `/opt/data/config.yaml` (dashboard `password_hash`/`secret` blanked). Not synced; live config is owner-managed. |

## One-direction sync (repo to container)

Edit the tracked copy here, then push it into the running container's data
directory:

```sh
bash docker/hermes/sync-state.sh --dry-run   # show what would change
bash docker/hermes/sync-state.sh             # copy tracked files into $HERMES_HOME
bash docker/hermes/sync-state.sh --check     # exit 1 on drift, 0 when in sync
```

Default target is `$HERMES_HOME` (or `/opt/data`); pass `--data-dir DIR` to
point elsewhere. Only `SOUL.md` and the two memory files are managed; the
script never touches `config.yaml`, `.env`, `auth.json`, `cron/`, `skills/`,
`plugins/`, or databases.

The repo copy wins: `--check` fails when the container copy differs, and a
normal run overwrites the container copy from the repo. Do not edit the live
`SOUL.md` or memory files directly — make the change here and sync.

Tests: `bash docker/hermes/tests/sync-state.test.sh`.

`SOUL.md` and the two memory files are verbatim byte-for-byte copies of the
live files, so they are excluded from the repo's trailing-whitespace and
end-of-file pre-commit hooks (`.pre-commit-config.yaml`). Keep them exact when
you sync back from the container.

## Not tracked here

Secrets and runtime state stay out of Git. The full list, with rebuild
handling for each item, is in
[`docs/portability/INVENTORY.md`](../../../docs/portability/INVENTORY.md);
fresh-host steps are in
[`docs/portability/RESTORE.md`](../../../docs/portability/RESTORE.md).
