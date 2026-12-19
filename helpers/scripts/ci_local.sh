#!/usr/bin/env bash
# Local CI parity runner for nixy-edge (no nix required).
# Mirrors the command block in .github/workflows/ci.yml and docs/development.md.
#
# Usage:
#   bash helpers/scripts/ci_local.sh [--repo PATH] [--list] [--only REGEX]
#                                     [--skip-bench] [--keep-going] [--no-log]
#
# Exit code: 0 when every selected step passes, 1 when any step fails.
set -uo pipefail

REPO="${NIXY_EDGE_REPO:-/workspace/nixy-edge}"
LIST_ONLY=0
ONLY_RE=""
SKIP_BENCH=0
KEEP_GOING=0
NO_LOG=0

while [[ $# -gt 0 ]]; do
    case "$1" in
    --repo)
        REPO="$2"; shift 2
        ;;
    --list)
        LIST_ONLY=1; shift
        ;;
    --only)
        ONLY_RE="$2"; shift 2
        ;;
    --skip-bench)
        SKIP_BENCH=1; shift
        ;;
    --keep-going)
        KEEP_GOING=1; shift
        ;;
    --no-log)
        NO_LOG=1; shift
        ;;
    -h | --help)
        sed -n '2,10p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
        exit 0
        ;;
    *)
        echo "unknown argument: $1" >&2; exit 2
        ;;
    esac
done

if [[ ! -d "$REPO/.git" ]]; then
    echo "error: not a git repository: $REPO" >&2
    exit 2
fi

# name|command  (order matches .github/workflows/ci.yml)
STEPS=(
    "fmt|cargo fmt --all --check"
    "clippy-workspace|cargo clippy --workspace --locked --all-targets -- -D warnings"
    "test-workspace|cargo test --workspace --locked"
    "check-wire-thumbv7em|cargo check --locked -p wire-protocol --target thumbv7em-none-eabihf"
    "check-wire-wasm|cargo check --locked -p wire-protocol --target wasm32-unknown-unknown"
    "clippy-stm32|cargo clippy --locked -p stm32-node --features firmware --target thumbv7m-none-eabi --release -- -D warnings"
    "build-stm32|cargo build --locked -p stm32-node --features firmware --target thumbv7m-none-eabi --release"
    "clippy-dashboard|cargo clippy --locked -p dashboard --target wasm32-unknown-unknown --features browser -- -D warnings"
    "trunk-dashboard|(cd apps/dashboard && trunk build --locked)"
    "bench-dashboard|bash bench/check.sh --dashboard"
    "bench-controller|bash bench/check-controller.sh"
)

selected=()
for entry in "${STEPS[@]}"; do
    name="${entry%%|*}"
    if [[ "$SKIP_BENCH" == 1 && "$name" == bench-* ]]; then
        continue
    fi
    if [[ -n "$ONLY_RE" && ! "$name" =~ $ONLY_RE ]]; then
        continue
    fi
    selected+=("$entry")
done

if [[ "$LIST_ONLY" == 1 ]]; then
    for entry in "${selected[@]}"; do
        printf '%-22s %s\n' "${entry%%|*}" "${entry#*|}"
    done
    exit 0
fi

LOG_DIR=""
if [[ "$NO_LOG" == 0 ]]; then
    LOG_DIR="${TMPDIR:-/tmp}/ci_local.$(date -u +%Y%m%dT%H%M%SZ).$$"
    mkdir -p "$LOG_DIR"
fi

echo "ci_local: repo=$REPO steps=${#selected[@]} log_dir=${LOG_DIR:-none}"
started_all=$SECONDS
passed=0
failed=0
failed_names=()

for entry in "${selected[@]}"; do
    name="${entry%%|*}"
    cmd="${entry#*|}"
    step_log=""
    if [[ -n "$LOG_DIR" ]]; then
        step_log="$LOG_DIR/$name.log"
    fi
    t0=$SECONDS
    if [[ -n "$step_log" ]]; then
        (cd "$REPO" && bash -c "$cmd") >"$step_log" 2>&1
        rc=$?
    else
        (cd "$REPO" && bash -c "$cmd") >/dev/null 2>&1
        rc=$?
    fi
    dt=$((SECONDS - t0))
    if [[ $rc -eq 0 ]]; then
        passed=$((passed + 1))
        printf 'PASS  %-22s %4ss\n' "$name" "$dt"
    else
        failed=$((failed + 1))
        failed_names+=("$name")
        printf 'FAIL  %-22s %4ss (exit %d)\n' "$name" "$dt" "$rc"
        if [[ -n "$step_log" ]]; then
            echo "  log: $step_log"
            tail -n 25 "$step_log" | sed 's/^/    /'
        fi
        if [[ "$KEEP_GOING" != 1 ]]; then
            break
        fi
    fi
done

total=$((SECONDS - started_all))
echo "ci_local: passed=$passed failed=$failed duration=${total}s"
if [[ $failed -gt 0 ]]; then
    printf 'failed steps: %s\n' "${failed_names[*]}" >&2
    exit 1
fi
exit 0
