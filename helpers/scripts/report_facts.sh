#!/usr/bin/env bash
# Deterministic fact collector for daily reports.
# Emits a compact markdown fact sheet to stdout.
# Read-only against repos and /opt/data/kanban.db; no secrets.
set -euo pipefail

# --- repos to scan (relative to /workspace) ---
REPOS=(
    "agent_tracker"
    "nixy-edge"
    "labwired"
    "centameta.com"
)

# --- kanban db ---
KANBAN_DB="/opt/data/kanban.db"

# --- helpers ---
utc_now() {
    date -u +%FT%TZ
}

utc_date() {
    date -u +%F
}

repo_facts() {
    local repo_dir="/workspace/$1"
    if [[ ! -d "$repo_dir/.git" ]]; then
        printf '%s|missing|missing|0|(not found)\n' "$1"
        return 0
    fi

    local head
    head="$(git -C "$repo_dir" rev-parse --short HEAD 2>/dev/null || echo unknown)"
    local branch
    branch="$(git -C "$repo_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    local dirty
    # grep -c exits 1 when it prints 0; keep its count and ignore the exit code.
    dirty="$(git -C "$repo_dir" status --porcelain 2>/dev/null | grep -c . || true)"
    local recent
    # Semicolon-separated so the "|" markdown table cells stay intact.
    recent="$(git -C "$repo_dir" log -3 --pretty='%h %s' 2>/dev/null | paste -sd ';' - || true)"
    if [[ -z "$recent" ]]; then
        recent="(no commits)"
    fi

    printf '%s|%s|%s|%s|%s\n' "$1" "$head" "$branch" "$dirty" "$recent"
}

# --- main output ---

printf '## Repos\n\n'
printf '| Repo | HEAD | Branch | Dirty | Recent commits |\n'
printf '|------|------|--------|-------|----------------|\n'

for repo in "${REPOS[@]}"; do
    IFS='|' read -r r head branch dirty recent <<<"$(repo_facts "$repo")"
    printf '| %s | %s | %s | %s | %s |\n' "$r" "$head" "$branch" "$dirty" "$recent"
done

printf '\n## Board\n\n'

# counts by status
if [[ -f "$KANBAN_DB" ]]; then
    printf '### Task counts by status\n\n'
    sqlite3 -readonly "$KANBAN_DB" \
        "select status, count(*) from tasks group by status order by count(*) desc;" |
        sed 's/|/ | /g; s/^/| /; s/$/ |/' |
        sed '1i| Status | Count |\n|--------|-------|'

    printf '\n### Recent completed tasks (last 10)\n\n'
    sqlite3 -readonly "$KANBAN_DB" \
        "select id, title, completed_at from tasks where status='done' order by completed_at desc limit 10;" |
        while IFS='|' read -r id title ts; do
            # convert epoch to UTC date
            date_utc="$(date -u -d @"$ts" +%F 2>/dev/null || echo "$ts")"
            printf '| %s | %s | %s |\n' "$id" "$title" "$date_utc"
        done |
        sed '1i| Task ID | Title | Completed |\n|---------|-------|-----------|'
else
    echo "(kanban.db not found at $KANBAN_DB)"
fi

# --- cron jobs summary ---
CRON_JOBS_FILE="/opt/data/cron/jobs.json"
if [[ -f "$CRON_JOBS_FILE" ]]; then
    printf '\n### Cron jobs\n\n'
    python3 - "$CRON_JOBS_FILE" <<'PY'
import json, sys
path = sys.argv[1]
with open(path) as f:
    data = json.load(f)
jobs = data.get("jobs", data) if isinstance(data, dict) else data
if isinstance(jobs, dict):
    jobs = list(jobs.values())

enabled = sum(1 for j in jobs if j.get("enabled"))
total = len(jobs)
print(f"| Total jobs | Enabled | Disabled |")
print(f"|------------|---------|----------|")
print(f"| {total} | {enabled} | {total - enabled} |")

# last status summary
from collections import Counter
status_counts = Counter(j.get("last_status", "unknown") for j in jobs)
print()
print("| Last status | Count |")
print("|-------------|-------|")
for status, count in sorted(status_counts.items(), key=lambda x: -x[1]):
    print(f"| {status} | {count} |")
PY
else
    printf '\n### Cron jobs\n\n(cron jobs.json not found at %s)\n' "$CRON_JOBS_FILE"
fi

printf '\n## Generated\n\n'
printf 'UTC timestamp: %s\n' "$(utc_now)"
