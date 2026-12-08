#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 1 || ! $1 =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "Usage: $0 NODE_ID" >&2
  exit 2
fi
node=$1
branch="nodes/$node"
root=$(git rev-parse --show-toplevel)
cd "$root"
plane=agent-control-plane
git check-ref-format "refs/heads/$branch"

if [[ -n $(git status --porcelain --untracked-files=normal) ]]; then
  echo "Refusing to sync a dirty working tree" >&2
  exit 1
fi

git fetch origin '+refs/heads/main:refs/remotes/origin/main'
if git ls-remote --exit-code --heads origin "refs/heads/$branch" >/dev/null; then
  git fetch origin "+refs/heads/$branch:refs/remotes/origin/$branch"
  if git show-ref --verify --quiet "refs/heads/$branch"; then
    git switch "$branch"
    git merge --ff-only "refs/remotes/origin/$branch"
  else
    git switch -c "$branch" --track "refs/remotes/origin/$branch"
  fi
else
  status=$?
  if [[ $status != 2 ]]; then
    echo "Unable to inspect remote node branch" >&2
    exit "$status"
  fi
  if git show-ref --verify --quiet "refs/heads/$branch"; then
    git switch "$branch"
  else
    git switch -c "$branch" refs/remotes/origin/main
  fi
fi

# Do not accumulate proposals or union-merge competing event histories.
# A rejected or divergent branch requires explicit operator reconciliation.
if ! git merge-base --is-ancestor HEAD refs/remotes/origin/main; then
  echo "Node branch has an unmerged or rejected proposal; reconcile it before retrying" >&2
  exit 1
fi
git merge --ff-only refs/remotes/origin/main
main_sha=$(git rev-parse refs/remotes/origin/main)
NODE="$node" MAIN_SHA="$main_sha" python3 -c '
import os, subprocess
allowed = {"agent-control-plane/state/tasks.jsonl", "agent-control-plane/state/nodes.jsonl",
           "agent-control-plane/logs/" + os.environ["NODE"] + ".jsonl"}
changed = set(subprocess.check_output(["git", "diff", "--name-only", "--no-renames", "-z",
                                      os.environ["MAIN_SHA"], "HEAD"]).decode().split("\0")) - {""}
if changed - allowed:
    raise SystemExit("Node branch contains changes requiring review")
'
python3 "$plane/scripts/validate_repo.py" --base refs/remotes/origin/main

heartbeat=$(python3 "$plane/scripts/node_probe.py" --node "$node")
HEARTBEAT="$heartbeat" NODE="$node" python3 -c '
import json, os
event = json.loads(os.environ["HEARTBEAT"])
if not isinstance(event, dict) or event.get("event") != "heartbeat" or event.get("node_id") != os.environ["NODE"]:
    raise SystemExit("Invalid heartbeat")
line = json.dumps(event, separators=(",", ":")) + "\n"
for path in ("agent-control-plane/state/nodes.jsonl", "agent-control-plane/logs/" + os.environ["NODE"] + ".jsonl"):
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
'
index_args=()
if [[ -n ${ACP_INDEX_DB:-} ]]; then
  index_args=(--db "$ACP_INDEX_DB")
fi
task=$(python3 "$plane/scripts/index_state.py" next-task --node "$node" "${index_args[@]}")
if [[ -n $task ]]; then
  TASK="$task" NODE="$node" MAIN_SHA="$main_sha" python3 -c '
import datetime, json, os
task = json.loads(os.environ["TASK"])
if not isinstance(task, dict) or not isinstance(task.get("task_id"), str) or not task["task_id"] or not isinstance(task.get("target_branch"), str) or not task["target_branch"]:
    raise SystemExit("Invalid next-task output")
now = datetime.datetime.now(datetime.timezone.utc)
event = {"ts": now.isoformat().replace("+00:00", "Z"), "event": "claimed",
         "task_id": task["task_id"], "node_id": os.environ["NODE"],
         "lease_expires_at": (now + datetime.timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
         "control_plane_sha": os.environ["MAIN_SHA"], "target_branch": task["target_branch"]}
line = json.dumps(event, separators=(",", ":")) + "\n"
for path in ("agent-control-plane/state/tasks.jsonl", "agent-control-plane/logs/" + os.environ["NODE"] + ".jsonl"):
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)
'
fi

python3 "$plane/scripts/validate_repo.py" --base refs/remotes/origin/main
git add -- "$plane/state/nodes.jsonl" "$plane/state/tasks.jsonl" "$plane/logs/$node.jsonl"
if ! git diff --cached --quiet; then
  git -c user.name="control-plane $node" -c user.email="control-plane@users.noreply.github.com" \
    commit -m "Update control plane for $node"
  git push origin "HEAD:refs/heads/$branch"
fi

# A pushed claim is tentative until the coordinator accepts it on main.
# No local selection or lease is a distributed lock.
