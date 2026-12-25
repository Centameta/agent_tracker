#!/usr/bin/env bash
# One-direction sync of tracked Hermes agent state: repo -> container data dir.
#
# Source of truth is this repository (docker/hermes/state/). The live Hermes
# data directory ($HERMES_HOME, default /opt/data) holds runtime state, secrets
# and databases that are never synced by this script.
#
# Usage:
#   bash docker/hermes/sync-state.sh [--check | --dry-run] [--data-dir DIR]
#
#   (default)      copy tracked files that differ into the data directory
#   --dry-run      print what would change, write nothing
#   --check        exit 1 if any tracked file differs or is missing
#   --data-dir DIR target data directory (default: $HERMES_HOME or /opt/data)
#
# Only these files are managed:
#   SOUL.md                -> $DATA/SOUL.md                (mode 0644)
#   memories/MEMORY.md     -> $DATA/memories/MEMORY.md     (mode 0600)
#   memories/USER.md       -> $DATA/memories/USER.md       (mode 0600)
set -euo pipefail

usage() {
    sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

mode=apply
data_dir="${HERMES_HOME:-/opt/data}"

while (($# > 0)); do
    case "$1" in
    --check)
        mode=check
        shift
        ;;
    --dry-run)
        mode=dry-run
        shift
        ;;
    --data-dir)
        data_dir="${2:?--data-dir requires a path}"
        shift 2
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        printf 'unknown option: %s\n' "$1" >&2
        usage >&2
        exit 2
        ;;
    esac
done

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
state_dir="$script_dir/state"

# "<relative path>:<mode>" pairs; keep in sync with state/README.md.
files=(
    "SOUL.md:0644"
    "memories/MEMORY.md:0600"
    "memories/USER.md:0600"
)

changed=0
missing=0

for entry in "${files[@]}"; do
    rel="${entry%%:*}"
    file_mode="${entry##*:}"
    src="$state_dir/$rel"
    dst="$data_dir/$rel"

    if [[ ! -f "$src" ]]; then
        printf 'tracked source missing: %s\n' "$src" >&2
        exit 2
    fi

    if [[ -f "$dst" ]] && cmp -s -- "$src" "$dst"; then
        continue
    fi

    if [[ -f "$dst" ]]; then
        printf 'drift: %s differs from docker/hermes/state/%s\n' "$dst" "$rel"
        changed=$((changed + 1))
    else
        printf 'missing: %s (from docker/hermes/state/%s)\n' "$dst" "$rel"
        missing=$((missing + 1))
    fi

    case "$mode" in
    check)
        ;;
    dry-run)
        printf 'would sync %s -> %s\n' "$src" "$dst"
        ;;
    apply)
        mkdir -p -- "$(dirname -- "$dst")"
        tmp="$(mktemp "${dst}.sync.XXXXXX")"
        install -m "$file_mode" -- "$src" "$tmp"
        mv -f -- "$tmp" "$dst"
        printf 'synced %s -> %s\n' "$src" "$dst"
        ;;
    esac
done

case "$mode" in
check)
    if ((changed + missing > 0)); then
        printf 'state drift: %d changed, %d missing; run: bash docker/hermes/sync-state.sh\n' \
            "$changed" "$missing" >&2
        exit 1
    fi
    printf 'state in sync (%d files)\n' "${#files[@]}"
    ;;
dry-run)
    if ((changed + missing == 0)); then
        printf 'state in sync (%d files)\n' "${#files[@]}"
    else
        printf 'dry-run: %d would change, %d missing\n' "$changed" "$missing"
    fi
    ;;
apply)
    if ((changed + missing == 0)); then
        printf 'state in sync (%d files)\n' "${#files[@]}"
    else
        printf 'synced %d files\n' "$((changed + missing))"
    fi
    ;;
esac
