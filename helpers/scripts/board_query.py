#!/usr/bin/env python3
"""Read-only query helper for Hermes SQLite stores (kanban, state, cron).

Replaces ad-hoc inline python/sqlite snippets with one auditable, read-only
entry point. All connections use SQLite URI mode=ro; write/DDL statements are
rejected before execution.

Examples:
  board_query.py stats
  board_query.py tasks --status done --limit 10
  board_query.py task t_7fb1a727
  board_query.py runs t_7fb1a727
  board_query.py query state.db "select count(*) as n from sessions"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
DBS = {
    "kanban": HERMES_HOME / "kanban.db",
    "state": HERMES_HOME / "state.db",
    "cron": HERMES_HOME / "cron" / "executions.db",
    "deliveries": HERMES_HOME / "cron" / "deliveries.db",
}
FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|vacuum|reindex|pragma\s+(?!table_info|index_list|foreign_key_list|table_xinfo))\b",
    re.IGNORECASE,
)


def connect(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SystemExit(f"error: database not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def resolve_db(name: str) -> Path:
    if name in DBS:
        return DBS[name]
    p = Path(name)
    if not p.is_absolute():
        p = HERMES_HOME / p
    return p


def rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


def print_rows(rows: list[dict], as_json: bool, columns: list[str] | None = None) -> None:
    if as_json:
        print(json.dumps(rows, indent=2, default=str))
        return
    if not rows:
        print("(no rows)")
        return
    cols = columns or list(rows[0].keys())
    widths = {c: len(c) for c in cols}
    for r in rows:
        for c in cols:
            widths[c] = min(max(widths[c], len(str(r.get(c, "")))), 60)
    print("  ".join(c.ljust(widths[c]) for c in cols))
    print("  ".join("-" * widths[c] for c in cols))
    for r in rows:
        vals = []
        for c in cols:
            v = str(r.get(c, "")).replace("\n", " ")
            vals.append(v[:60].ljust(widths[c]))
        print("  ".join(vals))


def cmd_stats(args) -> int:
    conn = connect(DBS["kanban"])
    rows = [dict(r) for r in conn.execute(
        "select status, count(*) as n from tasks group by status order by n desc"
    )]
    total = sum(r["n"] for r in rows)
    if args.json:
        print(json.dumps({"total": total, "by_status": rows}, indent=2))
    else:
        print(f"tasks: {total}")
        for r in rows:
            print(f"  {r['status']:12} {r['n']}")
    return 0


def cmd_tasks(args) -> int:
    conn = connect(DBS["kanban"])
    sql = "select id, title, status, assignee, priority, created_at, completed_at from tasks"
    params: list = []
    if args.status:
        sql += " where status = ?"
        params.append(args.status)
    sql += " order by created_at desc limit ?"
    params.append(args.limit)
    rows = rows_to_dicts(conn.execute(sql, params))
    print_rows(rows, args.json)
    return 0


def cmd_task(args) -> int:
    conn = connect(DBS["kanban"])
    row = conn.execute("select * from tasks where id = ?", (args.task_id,)).fetchone()
    if row is None:
        print(f"task not found: {args.task_id}", file=sys.stderr)
        return 1
    task = dict(row)
    if args.json:
        out = {"task": task}
        out["runs"] = rows_to_dicts(conn.execute(
            "select id, status, outcome, started_at, ended_at, summary from task_runs where task_id = ? order by id",
            (args.task_id,),
        ))
        out["comments"] = rows_to_dicts(conn.execute(
            "select id, author, body, created_at from task_comments where task_id = ? order by id",
            (args.task_id,),
        ))
        print(json.dumps(out, indent=2, default=str))
        return 0
    print(f"id:      {task.get('id')}")
    print(f"title:   {task.get('title')}")
    print(f"status:  {task.get('status')}")
    print(f"assignee:{task.get('assignee')}")
    print(f"created: {task.get('created_at')}  completed: {task.get('completed_at')}")
    print(f"workspace: {task.get('workspace_path')}")
    body = (task.get("body") or "").strip()
    if body:
        print("body:")
        print("  " + body[:1000].replace("\n", "\n  "))
    runs = rows_to_dicts(conn.execute(
        "select id, status, outcome, started_at, ended_at, summary from task_runs where task_id = ? order by id",
        (args.task_id,),
    ))
    print(f"runs ({len(runs)}):")
    for r in runs:
        print(f"  #{r['id']} {r['status']}/{r['outcome']} summary={(r.get('summary') or '')[:180]}")
    comments = rows_to_dicts(conn.execute(
        "select author, body from task_comments where task_id = ? order by id",
        (args.task_id,),
    ))
    if comments:
        print(f"comments ({len(comments)}):")
        for c in comments:
            print(f"  [{c['author']}] {c['body'][:180]}")
    return 0


def cmd_runs(args) -> int:
    conn = connect(DBS["kanban"])
    rows = rows_to_dicts(conn.execute(
        "select id, status, outcome, started_at, ended_at, summary from task_runs where task_id = ? order by id",
        (args.task_id,),
    ))
    print_rows(rows, args.json, ["id", "status", "outcome", "started_at", "ended_at", "summary"])
    return 0


def cmd_tables(args) -> int:
    conn = connect(resolve_db(args.db))
    rows = [{"table": r[0]} for r in conn.execute(
        "select name from sqlite_master where type='table' order by name"
    )]
    print_rows(rows, args.json)
    return 0


def cmd_query(args) -> int:
    sql = args.sql.strip().rstrip(";")
    if not sql.lower().startswith(("select", "with")):
        print("error: only SELECT/WITH queries are allowed", file=sys.stderr)
        return 2
    if FORBIDDEN_SQL.search(sql):
        print("error: write/DDL statement rejected", file=sys.stderr)
        return 2
    conn = connect(resolve_db(args.db))
    try:
        rows = rows_to_dicts(conn.execute(sql).fetchmany(args.limit))
    except sqlite3.Error as exc:
        print(f"sql error: {exc}", file=sys.stderr)
        return 1
    print_rows(rows, args.json)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true", help="emit JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("stats", help="task counts by status")
    sp.set_defaults(func=cmd_stats)

    sp = sub.add_parser("tasks", help="list tasks")
    sp.add_argument("--status")
    sp.add_argument("--limit", type=int, default=20)
    sp.set_defaults(func=cmd_tasks)

    sp = sub.add_parser("task", help="show one task with runs and comments")
    sp.add_argument("task_id")
    sp.set_defaults(func=cmd_task)

    sp = sub.add_parser("runs", help="list runs for a task")
    sp.add_argument("task_id")
    sp.set_defaults(func=cmd_runs)

    sp = sub.add_parser("tables", help="list tables in a database")
    sp.add_argument("db", choices=sorted(DBS))
    sp.set_defaults(func=cmd_tables)

    sp = sub.add_parser("query", help="run a read-only SELECT/WITH query")
    sp.add_argument("db", help="kanban|state|cron|deliveries or path")
    sp.add_argument("sql")
    sp.add_argument("--limit", type=int, default=100)
    sp.set_defaults(func=cmd_query)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
