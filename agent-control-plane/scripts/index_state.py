#!/usr/bin/env python3
"""Rebuild and query the local control-plane index.

After review, an operator can append a claim_resolved event with task_id,
ts and resolution="released" to abandon conflicting or expired claims and
reopen a blocked or approval-waiting task. A new claim and any required
approval are then necessary. This does not reopen completed/cancelled tasks.
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = "/tmp/agent_control_plane.db"
HEARTBEAT_MAX_AGE = timedelta(minutes=15)
LOCAL_FAILURES_FOR_CLOUD = 2
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
APPLICATION_ID = 0x41435049


@contextmanager
def index_database(path):
    """Open only a private, owned regular index in a protected directory."""
    parent = Path(path).absolute().parent
    directory = os.stat(str(parent), follow_symlinks=False)
    if (not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid not in (0, os.getuid())
            or (directory.st_mode & 0o022 and not directory.st_mode & stat.S_ISVTX)):
        raise ValueError("unsafe SQLite index directory")
    flags = os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError("unsafe SQLite index ownership, permissions, or file type")
        fcntl.flock(fd, fcntl.LOCK_EX)
        if any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")):
            raise ValueError("unexpected SQLite sidecar file")
        db = sqlite3.connect(path)
        try:
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("SQLite index changed while opening")
            db.execute("PRAGMA journal_mode = MEMORY")
            if not created:
                if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                    raise ValueError("existing database is not an agent control plane index")
            else:
                db.execute("PRAGMA application_id = {}".format(APPLICATION_ID))
            yield db
        finally:
            db.close()
    finally:
        os.close(fd)


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("timestamp must be a string")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid timestamp: " + value) from exc
    if result.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return result.astimezone(timezone.utc)


def ident(value, label):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or value in (".", ".."):
        raise ValueError("invalid " + label)
    return value


def string_list(value, label):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ValueError(label + " must be a list of non-empty strings")
    return value


def safe_file(path, directory):
    """Only permit regular, non-symlink .txt files inside the designated tree."""
    if not isinstance(path, str):
        raise ValueError("invalid referenced path")
    p = Path(path)
    if p.is_absolute() or ".." in p.parts or not p.parts or p.parts[0] != directory or p.suffix != ".txt":
        raise ValueError("unsafe referenced path: " + path)
    current = ROOT
    for part in p.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink in referenced path: " + path)
    if not current.is_file() or ROOT.resolve() not in current.resolve().parents:
        raise ValueError("missing or unsafe referenced file: " + path)
    return current


def manifest(project):
    path = safe_file("projects/" + ident(project, "project") + ".txt", "projects")
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError("invalid project manifest line in " + str(path))
        key, value = line.split(":", 1)
        key = key.strip()
        if not key or key in result:
            raise ValueError("duplicate or empty project manifest key")
        result[key] = value.strip()
    return result


def csv_values(value):
    return [part.strip() for part in value.split(",") if part.strip()]


def task_files(task):
    project = ident(task.get("project"), "project")
    rules = manifest(project)
    result = [("project", safe_file("projects/" + project + ".txt", "projects"))]
    for key, directory in (("required_guidelines", "guidelines"), ("required_skills", "skills")):
        for path in csv_values(rules.get(key, "")):
            result.append((key, safe_file(path, directory)))
    for path in string_list(task.get("related_notes", []), "related_notes"):
        result.append(("note", safe_file(path, "notes")))
    return rules, result


def read_events():
    events = []
    state = ROOT / "state"
    if not state.is_dir() or state.is_symlink():
        raise ValueError("state directory missing or unsafe")
    for path in sorted(state.glob("*.jsonl")):
        if path.is_symlink() or not path.is_file():
            raise ValueError("unsafe state file: " + path.name)
        with path.open(encoding="utf-8") as file:
            for number, line in enumerate(file, 1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        raise ValueError("event must be an object")
                    when = timestamp(event.get("ts"))
                    if not isinstance(event.get("event"), str):
                        raise ValueError("missing event")
                except (ValueError, TypeError) as exc:
                    raise ValueError("{}:{}: {}".format(path.name, number, exc)) from exc
                # At equal instants all claims precede terminal events, so two
                # competing claims cannot be hidden by a same-time completion.
                rank = {"created": 0, "updated": 1, "claimed": 2, "claim": 2,
                        "released": 3, "release": 3, "completed": 3,
                        "complete": 3, "claim_resolved": 4}.get(event["event"], 1)
                events.append((when, rank, path.name, number, event))
    return sorted(events, key=lambda x: x[:4])


def load_spec(node_id):
    ident(node_id, "node ID")
    path = ROOT / "nodes" / (node_id + ".spec.yaml")
    if path.is_symlink() or (ROOT / "nodes").is_symlink():
        raise ValueError("unsafe node spec")
    with path.open(encoding="utf-8") as file:
        spec = json.load(file)
    if not isinstance(spec, dict) or spec.get("node_id") != node_id:
        raise ValueError("invalid node spec")
    string_list(spec.get("capabilities"), "capabilities")
    if not isinstance(spec.get("tier"), str) or not spec["tier"]:
        raise ValueError("invalid node tier")
    return spec


def replay(connection, now):
    tasks, nodes, claims, conflicts = {}, {}, {}, set()
    events = read_events()
    for when, _, _, _, event in events:
        # A future-dated event makes ordering and lease ownership ambiguous.
        if when > now:
            raise ValueError("event timestamp is in the future")
        kind = event["event"]
        if kind == "heartbeat":
            node = ident(event.get("node_id"), "node ID")
            string_list(event.get("capabilities"), "capabilities")
            if not isinstance(event.get("tier"), str) or not event["tier"]:
                raise ValueError("invalid heartbeat tier")
            nodes[node] = (when, event)
            continue
        if "task_id" not in event:
            continue
        task_id = ident(event["task_id"], "task ID")
        if kind == "created":
            if task_id in tasks:
                raise ValueError("duplicate task creation: " + task_id)
            task = dict(event)
            ident(task.get("project"), "project")
            for key in ("required_caps", "forbidden_caps", "depends_on", "related_notes"):
                string_list(task.get(key, []), key)
            for dep in task.get("depends_on", []):
                ident(dep, "dependency")
            task["status"] = "open"
            task["local_failures"] = 0
            task["failure_count"] = 0
            task["cost_usd"] = 0.0
            task["approved"] = False
            tasks[task_id] = task
            continue
        if task_id not in tasks:
            raise ValueError("event for unknown task: " + task_id)
        task = tasks[task_id]
        if kind == "updated":
            for key, value in event.items():
                if key not in ("event", "ts", "task_id", "status", "local_failures", "failure_count", "cost_usd", "approved"):
                    task[key] = value
            for key in ("required_caps", "forbidden_caps", "depends_on", "related_notes"):
                string_list(task.get(key, []), key)
        elif kind in ("claimed", "claim"):
            node = ident(event.get("node_id"), "node ID")
            expiry = timestamp(event.get("lease_expires_at"))
            if expiry <= when or task["status"] in ("completed", "cancelled"):
                conflicts.add(task_id)
                continue
            active = claims.get(task_id)
            if active and active[1] > when and active[0] != node:
                conflicts.add(task_id)
            else:
                claims[task_id] = (node, expiry)
        elif kind in ("released", "release", "completed", "complete"):
            node = ident(event.get("node_id"), "node ID")
            active = claims.get(task_id)
            if task_id in conflicts or not active or active[0] != node or active[1] <= when:
                conflicts.add(task_id)
            elif kind in ("completed", "complete"):
                if task["status"] != "open" or (task.get("requires_approval") and not task["approved"]):
                    conflicts.add(task_id)
                else:
                    task["status"] = "completed"
                    claims.pop(task_id, None)
            else:
                claims.pop(task_id, None)
        elif kind == "failed":
            node = ident(event.get("node_id"), "node ID")
            active = claims.get(task_id)
            if task_id in conflicts or not active or active[0] != node or active[1] <= when:
                conflicts.add(task_id)
            else:
                cost = event.get("cost_usd", 0)
                if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost < 0:
                    raise ValueError("invalid failure cost")
                if load_spec(node)["tier"] == "local-free":
                    task["local_failures"] = task.get("local_failures", 0) + 1
                task["failure_count"] = task.get("failure_count", 0) + 1
                task["cost_usd"] += cost
                task["status"] = "open"
                claims.pop(task_id, None)
        elif kind in ("blocked", "awaiting_approval", "unblocked", "approved"):
            if task["status"] in ("completed", "cancelled"):
                continue
            node = ident(event.get("node_id"), "node ID")
            active = claims.get(task_id)
            if task_id in conflicts or not active or active[0] != node or active[1] <= when:
                conflicts.add(task_id)
            else:
                if kind in ("blocked", "awaiting_approval"):
                    task["status"] = kind
                    if kind == "awaiting_approval":
                        task["approved"] = False
                elif (kind == "approved" and task["status"] == "awaiting_approval"
                      or kind == "unblocked" and task["status"] == "blocked"):
                    task["status"] = "open"
                    if kind == "approved":
                        task["approved"] = True
        elif kind in ("cancelled", "canceled", "rejected"):
            if task["status"] != "completed":
                task["status"] = "cancelled"
                claims.pop(task_id, None)
        elif kind == "claim_resolved":
            # An explicit resolution can only clear a conflict by abandoning
            # all claims; a new claim and approval are required before work resumes.
            if event.get("resolution") == "released" and task["status"] not in ("completed", "cancelled"):
                conflicts.discard(task_id)
                claims.pop(task_id, None)
                task["status"] = "open"
                task["approved"] = False

    connection.executescript("""
        DROP VIEW IF EXISTS tasks_current;
        DROP VIEW IF EXISTS task_deps;
        DROP VIEW IF EXISTS nodes_live;
        DROP TABLE IF EXISTS dependencies;
        DROP TABLE IF EXISTS tasks;
        DROP TABLE IF EXISTS nodes;
        CREATE TABLE tasks (task_id TEXT PRIMARY KEY, project TEXT NOT NULL,
            status TEXT NOT NULL, owner TEXT, lease_expires_at TEXT,
            failure_count INTEGER NOT NULL, local_failures INTEGER NOT NULL, data TEXT NOT NULL);
        CREATE TABLE dependencies (task_id TEXT NOT NULL, depends_on TEXT NOT NULL,
            PRIMARY KEY(task_id, depends_on));
        CREATE TABLE nodes (node_id TEXT PRIMARY KEY, ts TEXT NOT NULL, tier TEXT NOT NULL,
            capabilities TEXT NOT NULL, spec TEXT NOT NULL, data TEXT NOT NULL);
        CREATE VIEW tasks_current AS SELECT * FROM tasks;
        CREATE VIEW task_deps AS SELECT * FROM dependencies;
        CREATE VIEW nodes_live AS SELECT * FROM nodes
            WHERE julianday(ts) BETWEEN julianday('now', '-15 minutes') AND julianday('now');
    """)
    for task_id, task in sorted(tasks.items()):
        claim = claims.get(task_id)
        status = task["status"]
        if task_id in conflicts:
            status = "conflicted"
        elif status == "open" and claim and claim[1] > now:
            status = "claimed"
        task["status"] = status
        owner = claim[0] if claim and claim[1] > now else None
        expires = claim[1].isoformat() if owner else None
        connection.execute("INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                           (task_id, task["project"], status, owner, expires,
                            task["failure_count"], task["local_failures"], json.dumps(task, sort_keys=True)))
        for dep in set(task.get("depends_on", [])):
            ident(dep, "dependency")
            connection.execute("INSERT INTO dependencies VALUES (?, ?)", (task_id, dep))
    for node, (when, data) in sorted(nodes.items()):
        spec = load_spec(node)
        effective = sorted(set(spec["capabilities"]) & set(data["capabilities"]))
        if spec["tier"] != data["tier"]:
            effective = []
        connection.execute("INSERT INTO nodes VALUES (?, ?, ?, ?, ?, ?)",
                           (node, when.isoformat(), spec["tier"], json.dumps(effective),
                            json.dumps(spec, sort_keys=True), json.dumps(data, sort_keys=True)))
    connection.commit()


def next_task(connection, node_id, now):
    spec = load_spec(node_id)
    row = connection.execute("SELECT ts, data FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
    if row is None or now - timestamp(row[0]) > HEARTBEAT_MAX_AGE:
        return None
    heartbeat = json.loads(row[1])
    if heartbeat["tier"] != spec["tier"]:
        return None
    caps = set(spec["capabilities"]) & set(heartbeat["capabilities"])
    rows = connection.execute("""
        SELECT t.data FROM tasks t WHERE t.status = 'open'
        AND NOT EXISTS (
          SELECT 1 FROM dependencies d LEFT JOIN tasks p ON p.task_id = d.depends_on
          WHERE d.task_id = t.task_id AND (p.task_id IS NULL OR p.status != 'completed'))
    """).fetchall()
    candidates = []
    for (data,) in rows:
        task = json.loads(data)
        required = set(string_list(task.get("required_caps", []), "required_caps"))
        forbidden = set(string_list(task.get("forbidden_caps", []), "forbidden_caps"))
        if not required <= caps or forbidden & caps:
            continue
        preferred = task.get("preferred_tier", "local-free")
        if preferred not in ("local-free", "cloud-paid"):
            raise ValueError("invalid preferred tier")
        if spec["tier"] != preferred and not (
                preferred == "local-free" and spec["tier"] == "cloud-paid"
                and task.get("local_failures", 0) >= LOCAL_FAILURES_FOR_CLOUD):
            continue
        if spec["tier"] == "cloud-paid":
            budget = task.get("max_cost_usd", 0)
            if (isinstance(budget, bool) or not isinstance(budget, (int, float))
                    or not math.isfinite(budget) or budget <= task["cost_usd"]):
                continue
        rules, _ = task_files(task)
        disallowed = set(csv_values(rules.get("disallowed_languages", "")))
        if required & disallowed or task.get("language", rules.get("preferred_language")) in disallowed:
            continue
        priority = task.get("priority", 0)
        if isinstance(priority, bool) or not isinstance(priority, (int, float)) or not math.isfinite(priority):
            raise ValueError("invalid task priority")
        candidates.append((priority, task.get("preferred_tier") != spec["tier"], task["task_id"], task))
    return min(candidates, default=(None, None, None, None))[3]


def check_dag(connection):
    missing = connection.execute("""
        SELECT d.task_id, d.depends_on FROM dependencies d
        LEFT JOIN tasks t ON t.task_id = d.depends_on
        WHERE t.task_id IS NULL ORDER BY d.task_id, d.depends_on LIMIT 1
    """).fetchone()
    if missing:
        raise ValueError("unknown dependency {} for {}".format(missing[1], missing[0]))
    cycle = connection.execute("""
        WITH RECURSIVE reach(task_id, depends_on) AS (
            SELECT task_id, depends_on FROM dependencies
            UNION
            SELECT reach.task_id, d.depends_on FROM reach
            JOIN dependencies d ON d.task_id = reach.depends_on
        )
        SELECT task_id FROM reach WHERE task_id = depends_on ORDER BY task_id LIMIT 1
    """).fetchone()
    if cycle:
        raise ValueError("dependency cycle involving " + cycle[0])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=DEFAULT_DB, help="SQLite index path")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("rebuild", "index", "check-dag", "next-task", "dump-brief"):
        command = sub.add_parser(name)
        # Allow --db both before and after the subcommand.
        command.add_argument("--db", default=argparse.SUPPRESS)
        if name == "next-task":
            command.add_argument("--node", required=True)
        if name == "dump-brief":
            command.add_argument("--task", required=True)
    args = parser.parse_args(argv)
    try:
        now = datetime.now(timezone.utc)
        with index_database(args.db) as connection:
            replay(connection, now)
            if args.command == "check-dag":
                check_dag(connection)
                print("DAG OK")
            elif args.command == "next-task":
                task = next_task(connection, args.node, now)
                if task is not None:
                    print(json.dumps(task, sort_keys=True, separators=(",", ":"), allow_nan=False))
            elif args.command == "dump-brief":
                row = connection.execute("SELECT data FROM tasks WHERE task_id = ?", (ident(args.task, "task ID"),)).fetchone()
                if row is None:
                    raise ValueError("unknown task: " + args.task)
                task = json.loads(row[0])
                _, files = task_files(task)
                print("Task:\n" + json.dumps(task, indent=2, sort_keys=True))
                for _, path in files:
                    print("\n--- {} ---".format(path.relative_to(ROOT)))
                    print(path.read_text(encoding="utf-8").rstrip())
    except (OSError, ValueError, sqlite3.Error) as exc:
        print("index_state: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
