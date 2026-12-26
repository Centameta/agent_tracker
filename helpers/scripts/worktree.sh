#!/usr/bin/env bash
# Per-agent git worktree isolation helper.
#
# One worktree per agent per repo, and a task branch lives in exactly one
# worktree. Worktrees live at <repo>/.worktrees/<agent>/<task-id> on branch
# task/<task-id>-<slug>; merges still go through PRs.
#
# Usage:
#   worktree.sh create <repo> <agent> <task-id> <slug> [--base REF]
#   worktree.sh list <repo> [--agent AGENT]
#   worktree.sh remove <repo> <agent> <task-id> [--force] [--delete-branch]
#   worktree.sh check <repo> <branch>
set -euo pipefail

usage() {
    sed -n '2,12p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() {
    echo "error: $*" >&2
    exit 2
}

safe_name() {
    printf '%s' "$1" | tr '[:upper:]' '[:lower:]' | tr -cs 'a-z0-9._-' '-'
}

require_repo() {
    local repo="$1"
    [[ -e "$repo/.git" ]] || die "not a git repository: $repo"
    (cd -- "$repo" && pwd -P)
}

# Print "<worktree path>\t<branch>" for every registered worktree; branch is
# empty for a detached HEAD.
list_worktrees() {
    git -C "$1" worktree list --porcelain | awk '
        /^worktree / { path = substr($0, 10); branch = "" }
        /^branch / { branch = substr($0, 8); sub(/^refs\/heads\//, "", branch) }
        /^detached$/ { branch = "(detached)" }
        /^$/ { if (path != "") print path "\t" branch; path = "" }
        END { if (path != "") print path "\t" branch }
    '
}

# Make sure <repo>/.worktrees/ is ignored so the shared checkout stays clean.
# Committed .gitignore entries are respected; otherwise .worktrees/ is appended
# once to the repository's shared info/exclude.
ensure_ignored() {
    local repo="$1" common
    if git -C "$repo" check-ignore -q .worktrees/probe 2>/dev/null; then
        return 0
    fi
    common="$(git -C "$repo" rev-parse --git-common-dir)"
    [[ "$common" = /* ]] || common="$repo/$common"
    mkdir -p -- "$common/info"
    printf '\n# Per-agent git worktrees (helpers/scripts/worktree.sh)\n.worktrees/\n' >>"$common/info/exclude"
    echo "ignored .worktrees/ via $common/info/exclude"
}

# Default base: origin/main, then main, then HEAD. Prints the ref name.
default_base() {
    local repo="$1"
    if git -C "$repo" rev-parse --verify --quiet refs/remotes/origin/main >/dev/null; then
        printf 'origin/main\n'
    elif git -C "$repo" rev-parse --verify --quiet refs/heads/main >/dev/null; then
        printf 'main\n'
    else
        printf 'HEAD\n'
    fi
}

# Base used to judge whether a task branch is merged.
merge_base_ref() {
    local repo="$1"
    if git -C "$repo" rev-parse --verify --quiet refs/remotes/origin/main >/dev/null; then
        printf 'refs/remotes/origin/main\n'
    elif git -C "$repo" rev-parse --verify --quiet refs/heads/main >/dev/null; then
        printf 'refs/heads/main\n'
    else
        printf 'HEAD\n'
    fi
}

cmd_create() {
    local repo="${1:-}" agent="${2:-}" task_id="${3:-}" slug="${4:-}"
    [[ -n "$repo" && -n "$agent" && -n "$task_id" && -n "$slug" ]] || {
        usage >&2
        exit 2
    }
    shift 4
    local base=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
        --base)
            base="${2:?base ref required}"
            shift 2
            ;;
        *)
            echo "unknown option: $1" >&2
            exit 2
            ;;
        esac
    done

    repo="$(require_repo "$repo")"
    local s_agent s_task s_slug branch path
    s_agent="$(safe_name "$agent")"
    s_task="$(safe_name "$task_id")"
    s_slug="$(safe_name "$slug")"
    [[ -n "$s_agent" && -n "$s_task" && -n "$s_slug" ]] || die "agent, task-id and slug must contain a letter or digit"
    branch="task/${s_task}-${s_slug}"
    path="$repo/.worktrees/$s_agent/$s_task"

    ensure_ignored "$repo"

    local wt_path wt_branch branch_owner="" agent_owner="" same_branch=0
    while IFS=$'\t' read -r wt_path wt_branch; do
        if [[ "$wt_path" == "$path" ]]; then
            [[ "$wt_branch" == "$branch" ]] && same_branch=1
            continue
        fi
        if [[ "$wt_branch" == "$branch" ]]; then
            branch_owner="$wt_path"
        fi
        if [[ "$wt_path" == "$repo/.worktrees/$s_agent/"* && -z "$agent_owner" ]]; then
            agent_owner="$wt_path"
        fi
    done < <(list_worktrees "$repo")

    if [[ "$same_branch" == 1 ]]; then
        echo "resumed worktree: $path (branch: $branch)"
        return 0
    fi
    if [[ -e "$path" ]]; then
        die "$path exists but is not the worktree for $agent on $branch"
    fi
    if [[ -n "$branch_owner" ]]; then
        die "branch $branch is already checked out at $branch_owner; a task branch lives in exactly one worktree"
    fi
    if [[ -n "$agent_owner" ]]; then
        die "agent $s_agent already has a worktree in $repo: $agent_owner; one worktree per agent per repo (remove it first: worktree.sh remove $repo $s_agent <task-id>)"
    fi

    if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch"; then
        git -C "$repo" worktree add "$path" "$branch"
        echo "attached worktree: $path (branch: $branch, existing)"
        return 0
    fi

    if [[ -n "$base" ]]; then
        git -C "$repo" rev-parse --verify --quiet "${base}^{commit}" >/dev/null ||
            die "base ref not found: $base"
    else
        base="$(default_base "$repo")"
    fi
    git -C "$repo" worktree add --no-track -b "$branch" "$path" "$base"
    echo "created worktree: $path (branch: $branch, base: $base @ $(git -C "$repo" rev-parse --short "${base}^{commit}"))"
}

cmd_list() {
    local repo="${1:-}"
    [[ -n "$repo" ]] || {
        usage >&2
        exit 2
    }
    shift
    local agent_filter=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
        --agent)
            agent_filter="$(safe_name "${2:?agent required}")"
            shift 2
            ;;
        *)
            echo "unknown option: $1" >&2
            exit 2
            ;;
        esac
    done
    repo="$(require_repo "$repo")"

    local found=0 wt_path wt_branch rel wt_agent wt_task dirty
    while IFS=$'\t' read -r wt_path wt_branch; do
        case "$wt_path" in
        "$repo/.worktrees/"*) ;;
        *) continue ;;
        esac
        rel="${wt_path#"$repo/.worktrees/"}"
        wt_agent="${rel%%/*}"
        wt_task="${rel#*/}"
        if [[ -n "$agent_filter" && "$wt_agent" != "$agent_filter" ]]; then
            continue
        fi
        dirty="$(git -C "$wt_path" status --porcelain 2>/dev/null | grep -c . || true)"
        printf 'agent=%s task=%s branch=%s dirty=%s path=%s\n' \
            "$wt_agent" "$wt_task" "${wt_branch:-detached}" "$dirty" "$wt_path"
        found=1
    done < <(list_worktrees "$repo")
    if [[ "$found" == 0 ]]; then
        echo "no agent worktrees in $repo"
    fi
}

cmd_remove() {
    local repo="${1:-}" agent="${2:-}" task_id="${3:-}"
    [[ -n "$repo" && -n "$agent" && -n "$task_id" ]] || {
        usage >&2
        exit 2
    }
    shift 3
    local force=0 delete_branch=0
    while [[ $# -gt 0 ]]; do
        case "$1" in
        --force)
            force=1
            shift
            ;;
        --delete-branch)
            delete_branch=1
            shift
            ;;
        *)
            echo "unknown option: $1" >&2
            exit 2
            ;;
        esac
    done

    repo="$(require_repo "$repo")"
    local s_agent s_task path
    s_agent="$(safe_name "$agent")"
    s_task="$(safe_name "$task_id")"
    path="$repo/.worktrees/$s_agent/$s_task"

    local found=0 wt_path wt_branch branch=""
    while IFS=$'\t' read -r wt_path wt_branch; do
        if [[ "$wt_path" == "$path" ]]; then
            found=1
            branch="$wt_branch"
        fi
    done < <(list_worktrees "$repo")
    [[ "$found" == 1 ]] || die "no worktree for agent $s_agent task $s_task at $path"

    if [[ -e "$path" ]]; then
        local dirty
        dirty="$(git -C "$path" status --porcelain | grep -c . || true)"
        if [[ "$dirty" -gt 0 && "$force" != 1 ]]; then
            die "worktree $path has $dirty uncommitted path(s); commit, push, or use --force"
        fi
        if [[ "$force" == 1 ]]; then
            git -C "$repo" worktree remove --force "$path"
        else
            git -C "$repo" worktree remove "$path"
        fi
        echo "removed worktree: $path"
    else
        echo "pruned missing worktree: $path"
    fi
    git -C "$repo" worktree prune

    if [[ -z "$branch" || "$branch" == "(detached)" ]]; then
        return 0
    fi
    if [[ "$delete_branch" != 1 ]]; then
        echo "kept branch: $branch"
        return 0
    fi
    local base
    base="$(merge_base_ref "$repo")"
    if git -C "$repo" merge-base --is-ancestor "refs/heads/$branch" "$base" 2>/dev/null; then
        git -C "$repo" branch -d "$branch"
        echo "deleted branch: $branch (merged into $base)"
    elif [[ "$force" == 1 ]]; then
        git -C "$repo" branch -D "$branch"
        echo "deleted branch: $branch (forced; not merged into $base)"
    else
        echo "kept branch: $branch (not merged into $base; merge its PR first, or pass --force --delete-branch)"
    fi
}

cmd_check() {
    local repo="${1:-}" branch="${2:-}"
    [[ -n "$repo" && -n "$branch" ]] || {
        usage >&2
        exit 2
    }
    repo="$(require_repo "$repo")"
    branch="${branch#refs/heads/}"

    local count=0 owner="" wt_path wt_branch
    while IFS=$'\t' read -r wt_path wt_branch; do
        if [[ "$wt_branch" == "$branch" ]]; then
            count=$((count + 1))
            owner="$wt_path"
        fi
    done < <(list_worktrees "$repo")

    if [[ "$count" -gt 1 ]]; then
        echo "violation: branch $branch is checked out in $count worktrees (last: $owner)" >&2
        exit 1
    elif [[ "$count" -eq 0 ]]; then
        echo "branch $branch is not checked out in any worktree"
    else
        echo "branch $branch is checked out in exactly one worktree: $owner"
    fi
}

cmd="${1:-}"
[[ -z "$cmd" || "$cmd" == "-h" || "$cmd" == "--help" ]] && {
    usage
    exit 0
}
shift

case "$cmd" in
create) cmd_create "$@" ;;
list) cmd_list "$@" ;;
remove) cmd_remove "$@" ;;
check) cmd_check "$@" ;;
*)
    usage >&2
    exit 2
    ;;
esac
