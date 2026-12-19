"""Unit tests for helpers/scripts/board_query.py (read-only SQLite query helper).

Every test builds its own temporary SQLite database and points HERMES_HOME at
it, so no live /opt/data database is read or written.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "board_query.py"
REPO_ROOT = SCRIPT.parents[2]

# Subset of the live kanban.db schema covering every column board_query.py reads.
KANBAN_SCHEMA = """
CREATE TABLE tasks (
    id                   TEXT PRIMARY KEY,
    title                TEXT NOT NULL,
    body                 TEXT,
    assignee             TEXT,
    status               TEXT NOT NULL,
    priority             INTEGER DEFAULT 0,
    created_by           TEXT,
    created_at           INTEGER NOT NULL,
    started_at           INTEGER,
    completed_at         INTEGER,
    workspace_kind       TEXT NOT NULL DEFAULT 'scratch',
    workspace_path       TEXT,
    branch_name          TEXT
);
CREATE TABLE task_runs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             TEXT NOT NULL,
    profile             TEXT,
    status              TEXT NOT NULL,
    started_at          INTEGER NOT NULL,
    ended_at            INTEGER,
    outcome             TEXT,
    summary             TEXT
);
CREATE TABLE task_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    run_id     INTEGER,
    kind       TEXT NOT NULL,
    payload    TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE task_comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""


def _seed(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(KANBAN_SCHEMA)
        conn.executemany(
            "insert into tasks (id, title, body, assignee, status, priority,"
            " created_at, completed_at, workspace_path) values (?,?,?,?,?,?,?,?,?)",
            [
                ("t_done", "Done task", "Finished body\nsecond line", "default",
                 "done", 2, 100, 200, "/tmp/ws/done"),
                ("t_ready", "Ready task", None, "default",
                 "ready", 1, 200, None, "/tmp/ws/ready"),
                ("t_blocked", "Blocked task", None, None,
                 "blocked", 0, 300, None, None),
            ],
        )
        conn.executemany(
            "insert into task_runs (id, task_id, profile, status, started_at,"
            " ended_at, outcome, summary) values (?,?,?,?,?,?,?,?)",
            [
                (1, "t_done", "default", "done", 110, 150, "completed", "first run ok"),
                (2, "t_done", "default", "failed", 160, 190, "crashed", "second run failed"),
                (3, "t_ready", "default", "running", 210, None, None, None),
            ],
        )
        conn.executemany(
            "insert into task_events (task_id, run_id, kind, payload, created_at)"
            " values (?,?,?,?,?)",
            [
                ("t_done", 1, "created", "{}", 105),
                ("t_done", 1, "heartbeat", None, 120),
            ],
        )
        conn.executemany(
            "insert into task_comments (task_id, author, body, created_at)"
            " values (?,?,?,?)",
            [
                ("t_done", "alice", "looks good", 130),
                ("t_done", "bob", "ship it", 140),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def home(tmp_path):
    """A temp HERMES_HOME containing a seeded kanban.db."""
    _seed(tmp_path / "kanban.db")
    return tmp_path


def run_bq(hermes_home: Path, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["HERMES_HOME"] = str(hermes_home)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def _load_module(monkeypatch, hermes_home: Path):
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    spec = importlib.util.spec_from_file_location("board_query_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------
def test_stats_text(home):
    r = run_bq(home, "stats")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "tasks: 3"
    counts = {parts[0]: int(parts[1]) for parts in (line.split() for line in lines[1:])}
    assert counts == {"done": 1, "ready": 1, "blocked": 1}


def test_stats_json(home):
    r = run_bq(home, "--json", "stats")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert data["total"] == 3
    assert {row["status"]: row["n"] for row in data["by_status"]} == {
        "done": 1,
        "ready": 1,
        "blocked": 1,
    }
    assert sum(row["n"] for row in data["by_status"]) == data["total"]


# ---------------------------------------------------------------------------
# tasks
# ---------------------------------------------------------------------------
def test_tasks_status_filter_text(home):
    r = run_bq(home, "tasks", "--status", "done")
    assert r.returncode == 0, r.stderr
    assert "Done task" in r.stdout
    assert "Ready task" not in r.stdout
    assert "Blocked task" not in r.stdout
    assert r.stdout.splitlines()[0].split() == [
        "id", "title", "status", "assignee", "priority", "created_at", "completed_at",
    ]


def test_tasks_status_filter_json(home):
    r = run_bq(home, "--json", "tasks", "--status", "done")
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "t_done"
    assert row["title"] == "Done task"
    assert row["status"] == "done"
    assert row["assignee"] == "default"
    assert row["priority"] == 2
    assert row["completed_at"] == 200
    assert set(row) == {
        "id", "title", "status", "assignee", "priority", "created_at", "completed_at",
    }


def test_tasks_ordered_by_created_at_desc_with_limit(home):
    r = run_bq(home, "--json", "tasks", "--limit", "2")
    assert r.returncode == 0, r.stderr
    assert [row["id"] for row in json.loads(r.stdout)] == ["t_blocked", "t_ready"]
    r = run_bq(home, "--json", "tasks")
    assert [row["id"] for row in json.loads(r.stdout)] == ["t_blocked", "t_ready", "t_done"]


def test_tasks_unknown_status_is_empty(home):
    r = run_bq(home, "tasks", "--status", "nope")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "(no rows)"
    r = run_bq(home, "--json", "tasks", "--status", "nope")
    assert json.loads(r.stdout) == []


# ---------------------------------------------------------------------------
# task <id>
# ---------------------------------------------------------------------------
def test_task_text_includes_runs_and_comments(home):
    r = run_bq(home, "task", "t_done")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "id:      t_done" in out
    assert "title:   Done task" in out
    assert "status:  done" in out
    assert "workspace: /tmp/ws/done" in out
    assert "body:" in out
    assert "Finished body" in out
    assert "  second line" in out
    assert "runs (2):" in out
    assert "#1 done/completed summary=first run ok" in out
    assert "#2 failed/crashed summary=second run failed" in out
    assert "comments (2):" in out
    assert "[alice] looks good" in out
    assert "[bob] ship it" in out


def test_task_json_shape(home):
    r = run_bq(home, "--json", "task", "t_done")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert set(data) == {"task", "runs", "comments"}
    assert data["task"]["id"] == "t_done"
    assert data["task"]["body"] == "Finished body\nsecond line"
    assert [run["id"] for run in data["runs"]] == [1, 2]
    assert set(data["runs"][0]) == {
        "id", "status", "outcome", "started_at", "ended_at", "summary",
    }
    assert [c["author"] for c in data["comments"]] == ["alice", "bob"]
    assert set(data["comments"][0]) == {"id", "author", "body", "created_at"}


def test_task_without_body_or_comments_omits_sections(home):
    r = run_bq(home, "task", "t_ready")
    assert r.returncode == 0, r.stderr
    assert "body:" not in r.stdout
    assert "runs (1):" in r.stdout
    assert "#3 running/None summary=" in r.stdout
    assert "comments (" not in r.stdout


def test_task_missing_returns_error(home):
    r = run_bq(home, "task", "t_nope")
    assert r.returncode == 1
    assert r.stdout == ""
    assert "task not found: t_nope" in r.stderr


# ---------------------------------------------------------------------------
# runs <id>
# ---------------------------------------------------------------------------
def test_runs_text_and_json(home):
    r = run_bq(home, "runs", "t_done")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0].split() == ["id", "status", "outcome", "started_at", "ended_at", "summary"]
    assert len(lines) == 4
    assert "completed" in lines[2] and "first run ok" in lines[2]
    assert "crashed" in lines[3] and "second run failed" in lines[3]

    r = run_bq(home, "--json", "runs", "t_done")
    assert r.returncode == 0, r.stderr
    rows = json.loads(r.stdout)
    assert [row["id"] for row in rows] == [1, 2]
    assert [row["outcome"] for row in rows] == ["completed", "crashed"]
    assert set(rows[0]) == {"id", "status", "outcome", "started_at", "ended_at", "summary"}


def test_runs_unknown_task_is_empty(home):
    r = run_bq(home, "runs", "t_nope")
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "(no rows)"
    r = run_bq(home, "--json", "runs", "t_nope")
    assert json.loads(r.stdout) == []


# ---------------------------------------------------------------------------
# tables / query
# ---------------------------------------------------------------------------
def test_tables_lists_schema(home):
    r = run_bq(home, "--json", "tables", "kanban")
    assert r.returncode == 0, r.stderr
    names = {row["table"] for row in json.loads(r.stdout)}
    assert {"tasks", "task_runs", "task_events", "task_comments"} <= names


def test_query_named_db_text_and_json(home):
    r = run_bq(home, "query", "kanban", "select count(*) as n from tasks")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0].split() == ["n"]
    assert lines[2].strip() == "3"

    r = run_bq(home, "--json", "query", "kanban", "select id, status from tasks order by id")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [
        {"id": "t_blocked", "status": "blocked"},
        {"id": "t_done", "status": "done"},
        {"id": "t_ready", "status": "ready"},
    ]


def test_query_accepts_trailing_semicolon_with_and_limit(home):
    r = run_bq(home, "--json", "query", "kanban", "select count(*) as n from tasks;")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"n": 3}]

    sql = (
        "with counts as (select status, count(*) as n from tasks group by status)"
        " select status, n from counts order by status"
    )
    r = run_bq(home, "--json", "query", "kanban", sql)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [
        {"status": "blocked", "n": 1},
        {"status": "done", "n": 1},
        {"status": "ready", "n": 1},
    ]

    r = run_bq(home, "--json", "query", "kanban",
               "select id from tasks order by created_at desc", "--limit", "2")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"id": "t_blocked"}, {"id": "t_ready"}]


def test_query_resolves_relative_and_absolute_paths(home):
    r = run_bq(home, "--json", "query", "kanban.db", "select id from tasks where id = 't_done'")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"id": "t_done"}]

    r = run_bq(home, "--json", "query", str(home / "kanban.db"),
               "select id from tasks where id = 't_ready'")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"id": "t_ready"}]


def test_query_allows_columns_containing_forbidden_words(home):
    # `created_at` / `updated_at` must not trip the whole-word FORBIDDEN_SQL regex.
    r = run_bq(home, "--json", "query", "kanban",
               "select id, created_at from tasks order by created_at")
    assert r.returncode == 0, r.stderr
    assert [row["id"] for row in json.loads(r.stdout)] == ["t_done", "t_ready", "t_blocked"]


def test_query_sql_error_is_reported(home):
    r = run_bq(home, "query", "kanban", "select * from missing_table")
    assert r.returncode == 1
    assert "sql error: no such table: missing_table" in r.stderr


# ---------------------------------------------------------------------------
# read-only guard: bare write/DDL statements
# ---------------------------------------------------------------------------
BARE_FORBIDDEN = [
    "insert into tasks (id, title, status, created_at) values ('x','x','ready',1)",
    "update tasks set status = 'done'",
    "delete from tasks",
    "drop table tasks",
    "alter table tasks add column evil text",
    "create table evil (id text)",
    "replace into tasks (id, title, status, created_at) values ('x','x','ready',1)",
    "attach database ':memory:' as evil",
    "detach database evil",
    "vacuum",
    "reindex",
    "pragma writable_schema = on",
]


@pytest.mark.parametrize("sql", BARE_FORBIDDEN)
def test_query_rejects_bare_write_statements(home, sql):
    before = (home / "kanban.db").read_bytes()
    r = run_bq(home, "query", "kanban", sql)
    assert r.returncode == 2
    assert "only SELECT/WITH queries are allowed" in r.stderr
    assert r.stdout == ""
    assert (home / "kanban.db").read_bytes() == before


# ---------------------------------------------------------------------------
# read-only guard: write/DDL smuggled behind SELECT/WITH
# ---------------------------------------------------------------------------
SMUGGLED_FORBIDDEN = [
    "select 1; insert into tasks (id, title, status, created_at) values ('x','x','ready',1)",
    "select 1; update tasks set status = 'done'",
    "select 1; delete from tasks",
    "select 1; drop table tasks",
    "select 1; alter table tasks add column evil text",
    "select 1; create table evil (id text)",
    "select 1; replace into tasks (id, title, status, created_at) values ('x','x','ready',1)",
    "select 1; attach database ':memory:' as evil",
    "select 1; detach database evil",
    "select 1; vacuum",
    "with x as (select 1) delete from tasks",
    "with x as (select 1) update tasks set status = 'done'",
    "with x as (select 1) insert into tasks (id, title, status, created_at)"
    " select 'x','x','ready',1",
    "SeLeCt 1; DrOp TaBlE tasks",
]


@pytest.mark.parametrize("sql", SMUGGLED_FORBIDDEN)
def test_query_rejects_write_smuggled_after_select_or_with(home, sql):
    before = (home / "kanban.db").read_bytes()
    r = run_bq(home, "query", "kanban", sql)
    assert r.returncode == 2
    assert "write/DDL statement rejected" in r.stderr
    assert r.stdout == ""
    assert (home / "kanban.db").read_bytes() == before


def test_rejected_writes_leave_database_intact(home):
    for sql in BARE_FORBIDDEN + SMUGGLED_FORBIDDEN:
        run_bq(home, "query", "kanban", sql)
    conn = sqlite3.connect(home / "kanban.db")
    try:
        assert conn.execute("select count(*) from tasks").fetchone()[0] == 3
        tables = {row[0] for row in conn.execute(
            "select name from sqlite_master where type='table'"
        )}
    finally:
        conn.close()
    assert {"tasks", "task_runs", "task_events", "task_comments"} <= tables


# ---------------------------------------------------------------------------
# missing database / file errors
# ---------------------------------------------------------------------------
def test_missing_database_error_for_stats(tmp_path):
    empty = tmp_path / "empty_home"
    empty.mkdir()
    r = run_bq(empty, "stats")
    assert r.returncode != 0
    assert f"error: database not found: {empty / 'kanban.db'}" in r.stderr


def test_missing_database_error_for_query_explicit_path(tmp_path):
    missing = tmp_path / "nope.db"
    r = run_bq(tmp_path, "query", str(missing), "select 1")
    assert r.returncode != 0
    assert f"error: database not found: {missing}" in r.stderr


@pytest.mark.parametrize(
    "args",
    [
        ("tasks",),
        ("task", "t_x"),
        ("runs", "t_x"),
        ("tables", "kanban"),
        ("query", "state", "select 1"),
    ],
)
def test_missing_database_error_for_other_subcommands(tmp_path, args):
    empty = tmp_path / "empty_home"
    empty.mkdir()
    r = run_bq(empty, *args)
    assert r.returncode != 0
    assert "database not found" in r.stderr


# ---------------------------------------------------------------------------
# module-level helpers
# ---------------------------------------------------------------------------
def test_module_connect_is_read_only(home, monkeypatch):
    mod = _load_module(monkeypatch, home)
    assert mod.DBS["kanban"] == home / "kanban.db"
    conn = mod.connect(home / "kanban.db")
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "insert into tasks (id, title, status, created_at) values ('x','x','ready',1)"
            )
    finally:
        conn.close()


def test_module_connect_missing_raises_systemexit(tmp_path, monkeypatch):
    mod = _load_module(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        mod.connect(tmp_path / "missing.db")
    assert "database not found" in str(excinfo.value)


def test_module_forbidden_regex(tmp_path, monkeypatch):
    mod = _load_module(monkeypatch, tmp_path)
    for sql in (
        "select 1; DELETE from tasks",
        "WITH x AS (SELECT 1) DrOp TABLE t",
        "select 1; attach database 'x' as y",
        "select 1; ATTACH DATABASE 'x' AS y",
    ):
        assert mod.FORBIDDEN_SQL.search(sql), sql
    assert not mod.FORBIDDEN_SQL.search("select created_at, updated_at from tasks")
