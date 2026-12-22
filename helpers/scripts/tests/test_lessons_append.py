"""Offline tests for lessons_append.py (append one validated lesson line)."""
from __future__ import annotations

import datetime as dt
import json

import lessons_append as append
import pytest

ARGS = [
    "--task-id", "t_test",
    "--category", "workflow",
    "--lesson", "A helper that validates before appending keeps the log parseable.",
    "--rule", "Append through lessons_append.py, never by hand.",
    "--evidence", "pytest helpers/scripts/tests/test_lessons_append.py",
]


def _run(tmp_path, *extra):
    return append.main(ARGS + ["--path", str(tmp_path / "lessons.jsonl"), *extra])


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_creates_file_and_appends_valid_json_line(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path) == 0
    assert "appended line 1" in capsys.readouterr().out
    lines = _lines(path)
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record == {
        "date": dt.datetime.now(dt.timezone.utc).date().isoformat(),
        "task_id": "t_test",
        "category": "workflow",
        "lesson": "A helper that validates before appending keeps the log parseable.",
        "rule": "Append through lessons_append.py, never by hand.",
        "evidence": "pytest helpers/scripts/tests/test_lessons_append.py",
        "status": "new",
        "source": "agent",
    }
    assert list(record) == ["date", "task_id", "category", "lesson", "rule", "evidence", "status", "source"]


def test_append_is_append_only_and_keeps_existing_bytes(tmp_path):
    path = tmp_path / "lessons.jsonl"
    seed = '{"date":"2026-12-19","task_id":"seed","category":"workflow","lesson":"x","rule":"y","evidence":"z","status":"adopted","source":"human"}\n'
    path.write_text(seed, encoding="utf-8")
    assert _run(tmp_path, "--date", "2026-12-22") == 0
    text = path.read_text(encoding="utf-8")
    assert text.startswith(seed)
    assert len(text.splitlines()) == 2
    assert json.loads(text.splitlines()[1])["date"] == "2026-12-22"


def test_adds_newline_when_existing_file_lacks_one(tmp_path):
    path = tmp_path / "lessons.jsonl"
    seed = json.dumps(
        {
            "date": "2026-12-19",
            "task_id": "seed",
            "category": "workflow",
            "lesson": "x",
            "rule": "y",
            "evidence": "z",
            "status": "adopted",
            "source": "human",
        },
        separators=(",", ":"),
    )
    path.write_text(seed, encoding="utf-8")
    assert _run(tmp_path) == 0
    lines = _lines(path)
    assert len(lines) == 2
    assert lines[0] == seed
    assert json.loads(lines[1])["task_id"] == "t_test"


def test_refuses_missing_named_argument(tmp_path):
    path = tmp_path / "lessons.jsonl"
    with pytest.raises(SystemExit) as excinfo:
        append.main(["--task-id", "t_test", "--category", "code", "--path", str(path)])
    assert excinfo.value.code == 2
    assert not path.exists()


def test_refuses_bad_category_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert append.main([*ARGS, "--category", "misc", "--path", str(path)]) == 2
    assert "field 'category' must be one of" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_empty_field_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert append.main([*ARGS, "--evidence", "  ", "--path", str(path)]) == 2
    assert "field 'evidence' must be a non-empty string" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_secret_like_value_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert append.main([*ARGS, "--evidence", "key sk-abcdef1234567890", "--path", str(path)]) == 2
    assert "looks like it contains a secret" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_bad_date(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path, "--date", "22-12-2026") == 2
    assert "field 'date' must be YYYY-MM-DD" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_to_append_to_a_corrupt_file(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    path.write_text('{"date":"2026-12-19","task_id":"seed"}\n{broken\n', encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    assert _run(tmp_path) == 2
    assert "existing lessons log has" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == before


def test_dry_run_prints_line_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path, "--dry-run") == 0
    printed = capsys.readouterr().out.strip()
    assert json.loads(printed)["task_id"] == "t_test"
    assert not path.exists()


def test_dry_run_json_and_write_json(tmp_path, capsys):
    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path, "--dry-run", "--json") == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["written"] is False
    assert _run(tmp_path, "--json") == 0
    written = json.loads(capsys.readouterr().out)
    assert written["written"] is True
    assert written["lines"] == 1
    assert written["line"]["task_id"] == "t_test"


def test_supersedes_and_status_source_flags(tmp_path):
    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path, "--status", "adopted", "--source", "human", "--supersedes", "2026-12-19 seed") == 0
    record = json.loads(_lines(path)[0])
    assert record["status"] == "adopted"
    assert record["source"] == "human"
    assert record["supersedes"] == "2026-12-19 seed"


def test_appended_file_passes_the_validator(tmp_path):
    import lessons_validate as validator

    path = tmp_path / "lessons.jsonl"
    assert _run(tmp_path) == 0
    count, errors = validator.validate_file(path)
    assert count == 1
    assert errors == []


def test_default_path_is_local_and_env_override_is_used(tmp_path, monkeypatch, capsys):
    import lessons_validate as validator

    monkeypatch.setenv("LESSONS_PATH", str(tmp_path / "from-env.jsonl"))
    assert append.main(ARGS) == 0
    assert (tmp_path / "from-env.jsonl").is_file()
    assert "from-env.jsonl" in capsys.readouterr().out
    monkeypatch.delenv("LESSONS_PATH")
    assert str(validator.resolve_path()) == "/opt/data/hermes_one/reference/lessons.jsonl"
