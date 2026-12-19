"""Unit tests for helpers/scripts/agent_usage_report.py (state.db usage report).

Each test builds a temporary state.db with the tables the report reads and
points HERMES_HOME (or --db) at it, so no live /opt/data database is touched.
"""
from __future__ import annotations

import datetime
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "agent_usage_report.py"
REPO_ROOT = SCRIPT.parents[2]

DAY = 86400.0

RECENT = "s_recent"
MID = "s_mid"
OLD = "s_old"
ORPHAN = "local-0123456789abcdef-orphan"  # usage row without a sessions row

# session_model_usage is the exact live schema; sessions is the subset of live
# columns the report reads (id, title) plus started_at/model for realism.
STATE_SCHEMA = """
CREATE TABLE sessions (
    id         TEXT PRIMARY KEY,
    title      TEXT,
    started_at REAL NOT NULL,
    model      TEXT
);
CREATE TABLE session_model_usage (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    billing_provider TEXT NOT NULL DEFAULT '',
    billing_base_url TEXT NOT NULL DEFAULT '',
    billing_mode TEXT NOT NULL DEFAULT '',
    task TEXT NOT NULL DEFAULT '',
    api_call_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    actual_cost_usd REAL NOT NULL DEFAULT 0,
    cost_status TEXT,
    cost_source TEXT,
    first_seen REAL,
    last_seen REAL,
    PRIMARY KEY (session_id, model, billing_provider, billing_base_url, billing_mode, task)
);
"""


def _seed(path: Path, now: float) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(STATE_SCHEMA)
        conn.executemany(
            "insert into sessions (id, title, started_at, model) values (?,?,?,?)",
            [
                (RECENT, "Recent chat", now - 7200, "model-a"),
                (MID, "Mid-week chat", now - 4 * DAY, "model-a"),
                (OLD, "Old chat", now - 41 * DAY, "model-c"),
            ],
        )
        conn.executemany(
            "insert into session_model_usage (session_id, model, api_call_count,"
            " input_tokens, output_tokens, cache_read_tokens, reasoning_tokens,"
            " estimated_cost_usd, first_seen, last_seen)"
            " values (?,?,?,?,?,?,?,?,?,?)",
            [
                # s_recent: two models, last seen 1h and 0.5h ago
                (RECENT, "model-a", 10, 1000, 100, 200, 30, 0.50, now - 7200, now - 3600),
                (RECENT, "model-b", 5, 500, 50, 100, 10, 0.25, now - 7000, now - 1800),
                # s_mid: last seen 3d ago
                (MID, "model-a", 4, 4000, 400, 800, 40, 1.00, now - 4 * DAY, now - 3 * DAY),
                # s_old: last seen 40d ago
                (OLD, "model-c", 2, 9000, 900, 0, 0, 2.00, now - 41 * DAY, now - 40 * DAY),
                # orphan usage row (no sessions row), last seen 2h ago
                (ORPHAN, "model-b", 1, 100, 10, 0, 0, 0.00, now - 3 * 3600, now - 2 * 3600),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def now() -> float:
    return datetime.datetime.now(datetime.UTC).timestamp()


@pytest.fixture()
def home(tmp_path, now):
    """A temp HERMES_HOME containing a seeded state.db."""
    _seed(tmp_path / "state.db", now)
    return tmp_path


def run_report(hermes_home: Path, *args: str) -> subprocess.CompletedProcess:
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
    spec = importlib.util.spec_from_file_location("agent_usage_report_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _json(report: subprocess.CompletedProcess) -> dict:
    assert report.returncode == 0, report.stderr
    return json.loads(report.stdout)


def _row_for(lines: list[str], title: str) -> str:
    matches = [line for line in lines if f"| {title} |" in line]
    assert len(matches) == 1, lines
    return matches[0]


# ---------------------------------------------------------------------------
# plain text report: totals, sessions, models
# ---------------------------------------------------------------------------
def test_plain_totals(home):
    r = run_report(home)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "# Agent Usage Report"
    assert "- window:" not in r.stdout
    assert "- sessions: 4" in lines
    assert "- API calls: 22" in lines
    assert "- input tokens: 14,600" in lines
    assert "- output tokens: 1,460" in lines
    assert "- cache read tokens: 1,100" in lines
    assert "- reasoning tokens: 80" in lines
    assert "- estimated cost (usd): 3.75" in lines
    assert "## Top 15 sessions by input tokens" in lines
    assert "| Session | Title | Calls | Input | Output | Last seen |" in lines
    assert "## By model" in lines


def test_plain_sessions_ordered_by_input_tokens(home):
    r = run_report(home)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    model_idx = lines.index("## By model")
    session_rows = [line for line in lines[:model_idx] if line.startswith("| `")]
    titles = [line.split("|")[2].strip() for line in session_rows]
    assert titles == ["Old chat", "Mid-week chat", "Recent chat", ""]

    old_row = _row_for(lines, "Old chat")
    assert old_row.startswith(f"| `{OLD[:16]}…` |")
    assert old_row.split("|")[3:6] == [" 2 ", " 9,000 ", " 900 "]

    recent_row = _row_for(lines, "Recent chat")
    assert recent_row.split("|")[3:6] == [" 15 ", " 1,500 ", " 150 "]

    orphan_row = next(line for line in session_rows if f"`{ORPHAN[:16]}…`" in line)
    assert orphan_row.split("|")[2].strip() == ""
    assert orphan_row.split("|")[3:6] == [" 1 ", " 100 ", " 10 "]


def test_plain_by_model_table(home):
    r = run_report(home)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    model_idx = lines.index("## By model")
    model_rows = [line for line in lines[model_idx:] if line.startswith("| `")]
    assert len(model_rows) == 3
    assert model_rows[0].startswith("| `model-c` | 2 | 9,000 | 900 |")
    assert model_rows[1].startswith("| `model-a` | 14 | 5,000 | 500 |")
    assert model_rows[2].startswith("| `model-b` | 6 | 600 | 60 |")


# ---------------------------------------------------------------------------
# --json output shape
# ---------------------------------------------------------------------------
def test_json_totals_shape(home):
    data = _json(run_report(home, "--json"))
    assert set(data) == {"totals", "by_session", "by_model"}
    totals = data["totals"]
    assert set(totals) == {
        "api_calls", "input_tokens", "output_tokens", "cache_read_tokens",
        "reasoning_tokens", "est_cost", "sessions",
    }
    assert totals["sessions"] == 4
    assert totals["api_calls"] == 22
    assert totals["input_tokens"] == 14600
    assert totals["output_tokens"] == 1460
    assert totals["cache_read_tokens"] == 1100
    assert totals["reasoning_tokens"] == 80
    assert totals["est_cost"] == pytest.approx(3.75)


def test_json_by_session_shape(home, now):
    data = _json(run_report(home, "--json"))
    by_session = data["by_session"]
    assert [row["session_id"] for row in by_session] == [OLD, MID, RECENT, ORPHAN]
    assert set(by_session[0]) == {
        "session_id", "title", "models", "api_calls", "input_tokens",
        "output_tokens", "cache_read_tokens", "reasoning_tokens", "est_cost",
        "first_seen", "last_seen",
    }

    recent = by_session[2]
    assert recent["title"] == "Recent chat"
    assert set(recent["models"].split(",")) == {"model-a", "model-b"}
    assert recent["api_calls"] == 15
    assert recent["input_tokens"] == 1500
    assert recent["output_tokens"] == 150
    assert recent["cache_read_tokens"] == 300
    assert recent["reasoning_tokens"] == 40
    assert recent["est_cost"] == pytest.approx(0.75)
    assert recent["first_seen"] == pytest.approx(now - 7200)
    assert recent["last_seen"] == pytest.approx(now - 1800)

    orphan = by_session[3]
    assert orphan["session_id"] == ORPHAN
    assert orphan["title"] == ""
    assert orphan["models"] == "model-b"
    assert orphan["input_tokens"] == 100


def test_json_by_model_shape(home):
    data = _json(run_report(home, "--json"))
    by_model = data["by_model"]
    assert [row["model"] for row in by_model] == ["model-c", "model-a", "model-b"]
    assert set(by_model[0]) == {"model", "api_calls", "input_tokens", "output_tokens"}
    assert by_model[0] == {
        "model": "model-c", "api_calls": 2, "input_tokens": 9000, "output_tokens": 900,
    }
    assert by_model[1] == {
        "model": "model-a", "api_calls": 14, "input_tokens": 5000, "output_tokens": 500,
    }
    assert by_model[2] == {
        "model": "model-b", "api_calls": 6, "input_tokens": 600, "output_tokens": 60,
    }


# ---------------------------------------------------------------------------
# --top
# ---------------------------------------------------------------------------
def test_top_limits_session_rows_but_not_totals(home):
    data = _json(run_report(home, "--json", "--top", "2"))
    assert [row["session_id"] for row in data["by_session"]] == [OLD, MID]
    assert data["totals"]["sessions"] == 4
    assert data["totals"]["input_tokens"] == 14600
    assert len(data["by_model"]) == 3

    r = run_report(home, "--top", "1")
    assert r.returncode == 0, r.stderr
    assert "## Top 1 sessions by input tokens" in r.stdout
    assert "Old chat" in r.stdout
    assert "Mid-week chat" not in r.stdout
    assert "Recent chat" not in r.stdout


def test_top_larger_than_session_count_returns_all(home):
    data = _json(run_report(home, "--json", "--top", "100"))
    assert [row["session_id"] for row in data["by_session"]] == [OLD, MID, RECENT, ORPHAN]


# ---------------------------------------------------------------------------
# --days
# ---------------------------------------------------------------------------
def test_days_one_excludes_older_rows(home):
    data = _json(run_report(home, "--json", "--days", "1"))
    totals = data["totals"]
    assert totals["sessions"] == 2
    assert totals["api_calls"] == 16
    assert totals["input_tokens"] == 1600
    assert totals["output_tokens"] == 160
    assert totals["cache_read_tokens"] == 300
    assert totals["reasoning_tokens"] == 40
    assert totals["est_cost"] == pytest.approx(0.75)
    assert [row["session_id"] for row in data["by_session"]] == [RECENT, ORPHAN]
    assert [row["model"] for row in data["by_model"]] == ["model-a", "model-b"]
    assert data["by_model"][0]["input_tokens"] == 1000
    assert data["by_model"][1]["input_tokens"] == 600


def test_days_fractional_window(home):
    # 0.05 day = 72 min: keeps s_recent's rows (1h and 0.5h ago), drops the
    # orphan row last seen 2h ago.
    data = _json(run_report(home, "--json", "--days", "0.05"))
    totals = data["totals"]
    assert totals["sessions"] == 1
    assert totals["api_calls"] == 15
    assert totals["input_tokens"] == 1500
    assert totals["output_tokens"] == 150
    assert [row["session_id"] for row in data["by_session"]] == [RECENT]
    assert [row["model"] for row in data["by_model"]] == ["model-a", "model-b"]


def test_days_seven_includes_mid_but_not_old(home):
    data = _json(run_report(home, "--json", "--days", "7"))
    totals = data["totals"]
    assert totals["sessions"] == 3
    assert totals["api_calls"] == 20
    assert totals["input_tokens"] == 5600
    assert totals["output_tokens"] == 560
    assert totals["cache_read_tokens"] == 1100
    assert totals["reasoning_tokens"] == 80
    assert totals["est_cost"] == pytest.approx(1.75)
    assert [row["session_id"] for row in data["by_session"]] == [MID, RECENT, ORPHAN]
    assert [row["model"] for row in data["by_model"]] == ["model-a", "model-b"]


def test_days_sixty_includes_everything(home):
    data = _json(run_report(home, "--json", "--days", "60"))
    assert data["totals"]["sessions"] == 4
    assert data["totals"]["input_tokens"] == 14600
    assert [row["session_id"] for row in data["by_session"]] == [OLD, MID, RECENT, ORPHAN]


def test_days_zero_means_no_window(home):
    default = _json(run_report(home, "--json"))
    zero = _json(run_report(home, "--json", "--days", "0"))
    assert zero == default
    r = run_report(home, "--days", "0")
    assert r.returncode == 0, r.stderr
    assert "- window:" not in r.stdout


def test_days_window_with_no_matching_rows(home):
    data = _json(run_report(home, "--json", "--days", "0.0001"))
    totals = data["totals"]
    assert totals["sessions"] == 0
    assert totals["api_calls"] is None
    assert totals["input_tokens"] is None
    assert totals["est_cost"] is None
    assert data["by_session"] == []
    assert data["by_model"] == []

    r = run_report(home, "--days", "0.0001")
    assert r.returncode == 0, r.stderr
    assert "- window: last 0.0001 day(s)" in r.stdout
    assert "- sessions: 0" in r.stdout
    assert "- API calls: 0" in r.stdout
    assert "- input tokens: 0" in r.stdout
    assert "- estimated cost (usd): 0" in r.stdout


def test_plain_window_line_for_days(home):
    r = run_report(home, "--days", "7")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert lines[0] == "# Agent Usage Report"
    assert lines[1] == "- window: last 7 day(s)"


# ---------------------------------------------------------------------------
# database resolution / errors
# ---------------------------------------------------------------------------
def test_explicit_db_flag_overrides_hermes_home(home, tmp_path):
    other_home = tmp_path / "other_home"
    other_home.mkdir()
    data = _json(run_report(other_home, "--db", str(home / "state.db"), "--json"))
    assert data["totals"]["sessions"] == 4


def test_missing_database_error_for_explicit_db(tmp_path):
    missing = tmp_path / "nope.db"
    r = run_report(tmp_path, "--db", str(missing))
    assert r.returncode != 0
    assert f"error: database not found: {missing}" in r.stderr


def test_missing_default_database_uses_hermes_home(tmp_path):
    empty = tmp_path / "empty_home"
    empty.mkdir()
    r = run_report(empty)
    assert r.returncode != 0
    assert f"error: database not found: {empty / 'state.db'}" in r.stderr


# ---------------------------------------------------------------------------
# module-level helpers
# ---------------------------------------------------------------------------
def test_module_default_db_follows_hermes_home(tmp_path, monkeypatch):
    mod = _load_module(monkeypatch, tmp_path)
    assert mod.DEFAULT_DB == tmp_path / "state.db"


def test_fmt_int(tmp_path, monkeypatch):
    mod = _load_module(monkeypatch, tmp_path)
    assert mod.fmt_int(None) == "0"
    assert mod.fmt_int("") == "0"
    assert mod.fmt_int(0) == "0"
    assert mod.fmt_int(1234567) == "1,234,567"
    assert mod.fmt_int("42") == "42"
    assert mod.fmt_int("not-a-number") == "0"


def test_fmt_ts(tmp_path, monkeypatch):
    mod = _load_module(monkeypatch, tmp_path)
    assert mod.fmt_ts(None) == "-"
    assert mod.fmt_ts(0) == "-"
    assert mod.fmt_ts("not-a-number") == "-"
    assert mod.fmt_ts(1700000000) == "2023-11-14 22:13"
