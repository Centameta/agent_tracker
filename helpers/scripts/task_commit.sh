#!/usr/bin/env bash
# Task branch + checkpoint commit helper.
#
# Keeps each task's changes on its own branch and gives one deterministic
# commit command, preventing cross-task contamination on a shared checkout.
#
# Usage:
#   task_commit.sh start <repo> <task-id> <slug> [--base REF]
#   task_commit.sh checkpoint <repo> "<message>"
#   task_commit.sh status <repo>
#   task_commit.sh push <repo>
set -euo pipefail

usage() {
    sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

cmd="${1:-}"
[[ -z "$cmd" || "$cmd" == "-h" || "$cmd" == "--help" ]] && { usage; exit 0; }
shift

case "$cmd" in
    start)
        repo="${1:?repo required}"; task_id="${2:?task-id required}"; slug="${3:?slug required}"
        shift 3
        base=""
        while [[ $# -gt 0 ]]; do
            case "$1" in
                --base) base="${2:?base ref required}"; shift 2 ;;
                *) echo "unknown option: $1" >&2; exit 2 ;;
            esac
        done
        [[ -d "$repo/.git" ]] || { echo "error: not a git repository: $repo" >&2; exit 2; }
        safe_id="$(printf '%s' "$task_id" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9._-' '-')"
        safe_slug="$(printf '%s' "$slug" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9._-' '-')"
        branch="task/${safe_id}-${safe_slug}"
        if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch"; then
            git -C "$repo" switch "$branch"
            echo "resumed branch: $branch"
        else
            if [[ -n "$base" ]]; then
                git -C "$repo" switch -c "$branch" "$base"
            else
                git -C "$repo" switch -c "$branch"
            fi
            echo "created branch: $branch"
        fi
        dirty="$(git -C "$repo" status --porcelain | grep -c . || true)"
        echo "head: $(git -C "$repo" rev-parse --short HEAD)  dirty_paths: $dirty"
        ;;
    checkpoint)
        repo="${1:?repo required}"; message="${2:?message required}"
        [[ -d "$repo/.git" ]] || { echo "error: not a git repository: $repo" >&2; exit 2; }
        if [[ -z "$(git -C "$repo" status --porcelain)" ]]; then
            echo "nothing to commit (worktree clean)"
            exit 0
        fi
        git -C "$repo" add -A
        git -C "$repo" commit -m "$message" --quiet
        echo "committed $(git -C "$repo" rev-parse --short HEAD) on $(git -C "$repo" rev-parse --abbrev-ref HEAD): $message"
        ;;
    status)
        repo="${1:?repo required}"
        [[ -d "$repo/.git" ]] || { echo "error: not a git repository: $repo" >&2; exit 2; }
        echo "branch: $(git -C "$repo" rev-parse --abbrev-ref HEAD)"
        echo "head:   $(git -C "$repo" rev-parse --short HEAD)"
        dirty="$(git -C "$repo" status --porcelain | grep -c . || true)"
        echo "dirty:  $dirty path(s)"
        if [[ "$dirty" -gt 0 ]]; then
            git -C "$repo" status --short | sed 's/^/  /'
        fi
        ;;
    push)
        repo="${1:?repo required}"
        [[ -d "$repo/.git" ]] || { echo "error: not a git repository: $repo" >&2; exit 2; }
        branch="$(git -C "$repo" rev-parse --abbrev-ref HEAD)"
        if [[ "$branch" == "main" || "$branch" == "master" ]]; then
            echo "error: refusing to push directly from $branch; run from a task branch" >&2
            exit 2
        fi
        git -C "$repo" push -u origin HEAD
        ;;
    *) usage >&2; exit 2 ;;
esac
