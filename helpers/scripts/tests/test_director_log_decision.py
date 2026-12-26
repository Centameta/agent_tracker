"""Offline tests for director_log_decision.py (one-step Director decision logging)."""
from __future__ import annotations

import datetime as dt
import json

import decisions_validate as validator
import director_log_decision as director
import pytest

ARGS = [
    "--task-id", "t_abc123",
    "--action", "task_created",
    "--decision", "Created a card to fix the stalled Drive inbox.",
    "--why", "The inbox stopped on a malformed file and nothing else was queued.",
    "--alternatives", "Waiting for the owner; folding the fix into another card.",
]


def _run(tmp_path, *extra):
    return director.main(ARGS + ["--path", str(tmp_path / "decisions.jsonl"), *extra])


def _first_record(path):
    return json.loads(path.read_text(encoding="utf-8").splitlines()[0])


def test_defaults_fill_timestamp_actor_action_and_date(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "logged task_created for t_abc123 by director" in out
    record = _first_record(path)
    assert record["actor"] == "director"
    assert record["action"] == "task_created"
    assert record["status"] == "active"
    assert record["source"] == "agent"
    assert record["task_id"] == "t_abc123"
    assert record["why"].startswith("The inbox stopped")
    assert record["alternatives"].startswith("Waiting for the owner")
    assert list(record) == [
        "date", "task_id", "decision", "why", "alternatives", "status", "source",
        "timestamp", "actor", "action",
    ]
    timestamp = record["timestamp"]
    assert timestamp.endswith("Z") and len(timestamp) == 20
    assert timestamp[:10] == record["date"]
    moment = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    now = dt.datetime.now(dt.timezone.utc)
    assert abs((now - moment).total_seconds()) < 120


def test_explicit_timestamp_actor_and_action_override(tmp_path):
    path = tmp_path / "decisions.jsonl"
    assert _run(tmp_path, "--timestamp", "2026-12-22T09:15:00Z", "--actor", "owner", "--action", "priority_changed") == 0
    record = _first_record(path)
    assert record["date"] == "2026-12-22"
    assert record["timestamp"] == "2026-12-22T09:15:00Z"
    assert record["actor"] == "owner"
    assert record["action"] == "priority_changed"


def test_offset_timestamp_uses_the_utc_day(tmp_path):
    path = tmp_path / "decisions.jsonl"
    assert _run(tmp_path, "--timestamp", "2026-12-22T23:30:00-05:00") == 0
    record = _first_record(path)
    assert record["date"] == "2026-12-23"
    assert record["timestamp"] == "2026-12-22T23:30:00-05:00"
    assert validator.validate_record(record) == []


def test_unknown_action_is_refused_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    argv = [*ARGS, "--action", "task_deleted", "--path", str(path)]
    assert director.main(argv) == 2
    assert "field 'action' must be one of" in capsys.readouterr().err
    assert not path.exists()


def test_missing_action_exits_two(tmp_path):
    path = tmp_path / "decisions.jsonl"
    with pytest.raises(SystemExit) as excinfo:
        director.main(["--task-id", "t_abc123", "--decision", "x", "--why", "y", "--alternatives", "z", "--path", str(path)])
    assert excinfo.value.code == 2
    assert not path.exists()


def test_empty_why_is_refused_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    assert _run(tmp_path, "--why", "  ") == 2
    assert "field 'why' must be a non-empty string" in capsys.readouterr().err
    assert not path.exists()


def test_dry_run_prints_the_line_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    assert _run(tmp_path, "--dry-run", "--timestamp", "2026-12-22T09:15:00Z") == 0
    record = json.loads(capsys.readouterr().out.strip())
    assert record["actor"] == "director"
    assert record["action"] == "task_created"
    assert not path.exists()


def test_appends_after_existing_lines_and_the_log_stays_valid(tmp_path):
    path = tmp_path / "decisions.jsonl"
    seed = (
        '{"date":"2026-12-19","task_id":"seed","decision":"x","why":"y","alternatives":"z",'
        '"status":"active","source":"claude-with-user"}\n'
    )
    path.write_text(seed, encoding="utf-8")
    assert _run(tmp_path) == 0
    assert path.read_text(encoding="utf-8").startswith(seed)
    count, errors = validator.validate_file(path)
    assert count == 2
    assert errors == []
