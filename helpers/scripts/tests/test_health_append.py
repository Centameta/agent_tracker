"""Offline tests for health_append.py (append one validated weekly health line)."""
from __future__ import annotations

import json

import health_append as append
import pytest

ARGS = [
    "--week", "2026-W52",
    "--from", "2026-12-21",
    "--to", "2026-12-22",
    "--tasks-done", "3",
    "--blocked", "0",
    "--blocked-by-429", "0",
    "--verified-with-tests", "3",
    "--notes", "Computed from task reports; first_pass and reworked are null because reports do not record them.",
]


def _run(tmp_path, *extra):
    return append.main(ARGS + ["--path", str(tmp_path / "health.jsonl"), *extra])


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def test_creates_file_and_appends_valid_json_line(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path) == 0
    assert "appended line 1" in capsys.readouterr().out
    record = json.loads(_lines(path)[0])
    assert record == {
        "week": "2026-W52",
        "from": "2026-12-21",
        "to": "2026-12-22",
        "tasks_done": 3,
        "first_pass": None,
        "reworked": None,
        "blocked": 0,
        "blocked_by_429": 0,
        "verified_with_tests": 3,
        "notes": "Computed from task reports; first_pass and reworked are null because reports do not record them.",
        "source": "agent",
    }
    assert list(record) == [
        "week",
        "from",
        "to",
        "tasks_done",
        "first_pass",
        "reworked",
        "blocked",
        "blocked_by_429",
        "verified_with_tests",
        "notes",
        "source",
    ]


def test_append_is_append_only_and_keeps_existing_bytes(tmp_path):
    path = tmp_path / "health.jsonl"
    seed = (
        '{"week":"2026-W51","from":"2026-12-14","to":"2026-12-19","tasks_done":33,'
        '"first_pass":null,"reworked":null,"blocked":0,"blocked_by_429":3,'
        '"verified_with_tests":null,"notes":"seed","source":"claude-with-user"}\n'
    )
    path.write_text(seed, encoding="utf-8")
    assert _run(tmp_path) == 0
    text = path.read_text(encoding="utf-8")
    assert text.startswith(seed)
    assert len(text.splitlines()) == 2
    assert json.loads(text.splitlines()[1])["week"] == "2026-W52"


def test_adds_newline_when_existing_file_lacks_one(tmp_path):
    path = tmp_path / "health.jsonl"
    seed = json.dumps(
        {
            "week": "2026-W51",
            "from": "2026-12-14",
            "to": "2026-12-19",
            "tasks_done": 33,
            "first_pass": None,
            "reworked": None,
            "blocked": 0,
            "blocked_by_429": 3,
            "verified_with_tests": None,
            "notes": "seed",
            "source": "claude-with-user",
        },
        separators=(",", ":"),
    )
    path.write_text(seed, encoding="utf-8")
    assert _run(tmp_path) == 0
    lines = _lines(path)
    assert len(lines) == 2
    assert lines[0] == seed


def test_null_values_are_accepted(tmp_path):
    path = tmp_path / "health.jsonl"
    argv = [
        "--week", "2026-W52",
        "--from", "2026-12-21",
        "--to", "2026-12-22",
        "--tasks-done", "null",
        "--first-pass", "null",
        "--reworked", "none",
        "--blocked", "null",
        "--blocked-by-429", "null",
        "--verified-with-tests", "null",
        "--notes", "Reports directory missing; every count is null.",
        "--path", str(path),
    ]
    assert append.main(argv) == 0
    record = json.loads(_lines(path)[0])
    assert record["tasks_done"] is None
    assert record["reworked"] is None


def test_refuses_missing_named_argument(tmp_path):
    path = tmp_path / "health.jsonl"
    with pytest.raises(SystemExit) as excinfo:
        append.main(["--week", "2026-W52", "--path", str(path)])
    assert excinfo.value.code == 2
    assert not path.exists()


def test_refuses_bad_count_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert append.main([*ARGS, "--tasks-done", "-2", "--path", str(path)]) == 2
    assert "field 'tasks_done' must be a non-negative integer or null" in capsys.readouterr().err
    assert not path.exists()
    assert append.main([*ARGS, "--blocked", "lots", "--path", str(path)]) == 2
    assert "field 'blocked' must be a non-negative integer or null" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_week_date_mismatch_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert append.main([*ARGS, "--from", "2026-12-14", "--path", str(path)]) == 2
    assert "field 'from' is not in ISO week 2026-W52" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_empty_notes_and_secret_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert append.main([*ARGS, "--notes", "  ", "--path", str(path)]) == 2
    assert "field 'notes' must be a non-empty string" in capsys.readouterr().err
    assert not path.exists()
    assert append.main([*ARGS, "--notes", "token ghp_abcdefgh12345678", "--path", str(path)]) == 2
    assert "looks like it contains a secret" in capsys.readouterr().err
    assert not path.exists()


def test_refuses_to_append_to_a_corrupt_file(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    path.write_text('{"week":"2026-W51"}\n{broken\n', encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    assert _run(tmp_path) == 2
    assert "existing health log has" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == before


def test_dry_run_prints_line_and_writes_nothing(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path, "--dry-run") == 0
    printed = capsys.readouterr().out.strip()
    assert json.loads(printed)["week"] == "2026-W52"
    assert not path.exists()


def test_dry_run_json_and_write_json(tmp_path, capsys):
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path, "--dry-run", "--json") == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["written"] is False
    assert _run(tmp_path, "--json") == 0
    written = json.loads(capsys.readouterr().out)
    assert written["written"] is True
    assert written["lines"] == 1
    assert written["line"]["week"] == "2026-W52"


def test_appended_file_passes_the_validator(tmp_path):
    import health_validate as validator

    path = tmp_path / "health.jsonl"
    assert _run(tmp_path) == 0
    count, errors = validator.validate_file(path)
    assert count == 1
    assert errors == []


def test_default_path_is_local_and_env_override_is_used(tmp_path, monkeypatch, capsys):
    import health_validate as validator

    monkeypatch.setenv("HEALTH_PATH", str(tmp_path / "from-env.jsonl"))
    assert append.main(ARGS) == 0
    assert (tmp_path / "from-env.jsonl").is_file()
    assert "from-env.jsonl" in capsys.readouterr().out
    monkeypatch.delenv("HEALTH_PATH")
    assert str(validator.resolve_path()) == "/opt/data/hermes_one/reference/health.jsonl"
