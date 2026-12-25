#!/usr/bin/env bash
# Offline tests for docker/hermes/sync-state.sh.
set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
sync="$script_dir/../sync-state.sh"
state="$script_dir/../state"
tmp_root="$(mktemp -d)"
trap 'rm -rf -- "$tmp_root"' EXIT

pass=0
fail=0
ok() {
    pass=$((pass + 1))
    printf 'PASS %s\n' "$1"
}
bad() {
    fail=$((fail + 1))
    printf 'FAIL %s\n' "$1" >&2
}

data="$tmp_root/data"
mkdir -p "$data"

# 1. --check on an empty data dir reports the missing files and exits 1.
set +e
out="$(bash "$sync" --check --data-dir "$data" 2>&1)"
rc=$?
set -e
if [[ $rc -eq 1 && $out == *"state drift: 0 changed, 3 missing"* ]]; then
    ok "check reports missing files"
else
    bad "check reports missing files (rc=$rc): $out"
fi

# 2. --dry-run writes nothing.
bash "$sync" --dry-run --data-dir "$data" >/dev/null
if [[ ! -e "$data/SOUL.md" && ! -e "$data/memories/MEMORY.md" ]]; then
    ok "dry-run writes nothing"
else
    bad "dry-run wrote files"
fi

# 3. apply copies the tracked files with the expected modes, never templates.
bash "$sync" --data-dir "$data" >/dev/null
if cmp -s "$state/SOUL.md" "$data/SOUL.md" &&
    cmp -s "$state/memories/MEMORY.md" "$data/memories/MEMORY.md" &&
    cmp -s "$state/memories/USER.md" "$data/memories/USER.md"; then
    ok "apply copies tracked files"
else
    bad "apply copies tracked files"
fi
if [[ "$(stat -c %a "$data/SOUL.md")" == "644" &&
    "$(stat -c %a "$data/memories/MEMORY.md")" == "600" &&
    "$(stat -c %a "$data/memories/USER.md")" == "600" ]]; then
    ok "apply sets file modes"
else
    bad "apply sets file modes"
fi
if [[ ! -e "$data/config.example.yaml" && ! -e "$data/README.md" ]]; then
    ok "templates are not synced"
else
    bad "template leaked into data dir"
fi

# 4. --check passes after apply.
if out="$(bash "$sync" --check --data-dir "$data" 2>&1)" &&
    [[ $out == *"state in sync (3 files)"* ]]; then
    ok "check passes after sync"
else
    bad "check passes after sync: $out"
fi

# 5. Container-side edits are reported and overwritten (repo wins).
printf '\ncontainer drift\n' >>"$data/memories/USER.md"
set +e
out="$(bash "$sync" --check --data-dir "$data" 2>&1)"
rc=$?
set -e
if [[ $rc -eq 1 && $out == *"drift:"*"USER.md"* ]]; then
    ok "check detects container drift"
else
    bad "check detects container drift (rc=$rc): $out"
fi
bash "$sync" --data-dir "$data" >/dev/null
if bash "$sync" --check --data-dir "$data" >/dev/null 2>&1; then
    ok "repo wins after re-sync"
else
    bad "repo wins after re-sync"
fi

# 6. Unknown option exits 2.
set +e
bash "$sync" --bogus >/dev/null 2>&1
rc=$?
set -e
if [[ $rc -eq 2 ]]; then
    ok "unknown option exits 2"
else
    bad "unknown option exits 2 (rc=$rc)"
fi

printf '%d passed, %d failed\n' "$pass" "$fail"
[[ $fail -eq 0 ]]
