#!/usr/bin/env bash
set -euo pipefail

if (($# != 0)); then
    printf 'Usage: bash docker/hermes/verify-release.sh\n' >&2
    exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

image=$(docker compose config --images)
if [[ ! $image =~ ^[^[:space:]@]+@sha256:[0-9a-f]{64}$ ]]; then
    printf 'Set HERMES_IMAGE to a published image by digest in Compose .env; got %s\n' "$image" >&2
    exit 1
fi

revision=$(git rev-parse --verify HEAD)
changes=$(git status --porcelain)
if [[ -n $changes ]]; then
    printf 'Release checkout must be clean. Review git status before deploying.\n' >&2
    exit 1
fi

image_revision=$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image")
if [[ $image_revision != "$revision" ]]; then
    printf 'Image revision does not match the mounted checkout: image=%s checkout=%s\n' "${image_revision:-missing}" "$revision" >&2
    exit 1
fi

printf 'Release verified: %s (%s)\n' "$image" "$revision"
