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
    # Hermetic wake-state: never read the live /opt/data/state/director-wake.json in tests.
    return director.main(ARGS + ["--path", str(tmp_path / "decisions.jsonl"),
                                 "--wake-state", str(tmp_path / "no-wake-state.json"), *extra])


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


# ---------------------------------------------------------------- covering-mode guard


def _covering_state(tmp_path, active=True):
    state = tmp_path / "director-wake.json"
    state.write_text(json.dumps({
        "version": 1, "day": "2026-12-26", "wakes_today": 1,
        "cover_active": active, "cover_since_ts": 1798290000,
        "cover_reason": "director_rate_limit", "cover_error_kind": "rate_limit",
    }), encoding="utf-8")
    return state


@pytest.mark.parametrize("action", ["priority_changed", "plan_changed"])
def test_covering_mode_refuses_priority_and_plan_changes(tmp_path, capsys, action):
    path = tmp_path / "decisions.jsonl"
    state = _covering_state(tmp_path, active=True)
    argv = [*ARGS, "--action", action, "--path", str(path), "--wake-state", str(state)]
    assert director.main(argv) == 2
    err = capsys.readouterr().err
    assert "refused: covering mode is active (Director unavailable)" in err
    assert f"{action} needs the Director" in err
    assert not path.exists(), "a refused covering decision must write nothing"


def test_covering_mode_still_allows_covering_work_logged_as_default(tmp_path, capsys):
    path = tmp_path / "decisions.jsonl"
    state = _covering_state(tmp_path, active=True)
    argv = [*ARGS, "--action", "task_created", "--actor", "default",
            "--decision", "covering: created a small follow-up card for the stalled Drive inbox.",
            "--path", str(path), "--wake-state", str(state)]
    assert director.main(argv) == 0
    assert "logged task_created" in capsys.readouterr().out
    record = _first_record(path)
    assert record["actor"] == "default" and record["action"] == "task_created"


def test_priority_and_plan_changes_allowed_outside_covering_mode(tmp_path):
    path = tmp_path / "decisions.jsonl"
    state = _covering_state(tmp_path, active=False)
    argv = [*ARGS, "--action", "priority_changed", "--path", str(path), "--wake-state", str(state)]
    assert director.main(argv) == 0
    assert _first_record(path)["action"] == "priority_changed"


def test_covering_flag_reads_env_state_path_and_missing_file_is_not_covering(tmp_path, monkeypatch, capsys):
    path = tmp_path / "decisions.jsonl"
    state = _covering_state(tmp_path, active=True)
    monkeypatch.setenv("DIRECTOR_WAKE_STATE", str(state))
    assert director.main([*ARGS, "--action", "plan_changed", "--path", str(path)]) == 2
    assert "covering mode is active" in capsys.readouterr().err
    assert not path.exists()

    monkeypatch.setenv("DIRECTOR_WAKE_STATE", str(tmp_path / "absent.json"))
    assert director.main([*ARGS, "--action", "plan_changed", "--path", str(path)]) == 0
    assert _first_record(path)["action"] == "plan_changed"
    assert director.covering_active(tmp_path / "absent.json") is False
