"""Offline tests for health_validate.py (health.jsonl whole-file validator)."""
from __future__ import annotations

import json

import health_validate as validator

GOOD = {
    "week": "2026-W52",
    "from": "2026-12-21",
    "to": "2026-12-22",
    "tasks_done": 3,
    "first_pass": None,
    "reworked": None,
    "blocked": 0,
    "blocked_by_429": 0,
    "verified_with_tests": 3,
    "notes": "Computed from 3 task reports; first_pass and reworked are null because reports do not record them.",
    "source": "agent",
}


def _line(**overrides):
    record = dict(GOOD)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def _write(tmp_path, lines, trailing_newline=True):
    text = "\n".join(lines) + ("\n" if trailing_newline else "")
    path = tmp_path / "health.jsonl"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_file_passes_and_exits_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), _line(week="2026-W51", **{"from": "2026-12-14", "to": "2026-12-19"})])
    assert validator.main(["--path", str(path)]) == 0
    assert "OK (2 lines valid)" in capsys.readouterr().out


def test_empty_file_is_valid(tmp_path):
    path = tmp_path / "health.jsonl"
    path.write_text("", encoding="utf-8")
    assert validator.main(["--path", str(path)]) == 0


def test_invalid_json_line_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), "{not json"])
    assert validator.main(["--path", str(path)]) == 1
    assert ":2: invalid JSON" in capsys.readouterr().err


def test_missing_required_field_exits_non_zero(tmp_path, capsys):
    record = dict(GOOD)
    del record["blocked"]
    path = _write(tmp_path, [json.dumps(record)])
    assert validator.main(["--path", str(path)]) == 1
    assert "missing required field(s): blocked" in capsys.readouterr().err


def test_unknown_field_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(extra=1)])
    assert validator.main(["--path", str(path)]) == 1
    assert "unknown field(s): extra" in capsys.readouterr().err


def test_bad_week_format_and_impossible_week_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(week="2026-52"), _line(week="2026-W99")])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'week' must be YYYY-Www" in err
    assert "field 'week' is not a real ISO week: 2026-W99" in err


def test_bad_dates_and_from_after_to_exit_non_zero(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            _line(**{"from": "21-12-2026", "to": "2026-12-22"}),
            _line(**{"from": "2026-12-23", "to": "2026-12-22"}),
        ],
    )
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'from' must be YYYY-MM-DD" in err
    assert "field 'from' must not be after 'to'" in err


def test_dates_outside_the_named_week_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(**{"from": "2026-12-14", "to": "2026-12-22"})])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'from' is not in ISO week 2026-W52" in err


def test_counts_must_be_non_negative_integers_or_null(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            _line(tasks_done=-1),
            _line(blocked="0"),
            _line(blocked_by_429=True),
            _line(verified_with_tests=1.5),
        ],
    )
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'tasks_done' must be a non-negative integer or null" in err
    assert "field 'blocked' must be a non-negative integer or null" in err
    assert "field 'blocked_by_429' must be a non-negative integer or null" in err
    assert "field 'verified_with_tests' must be a non-negative integer or null" in err


def test_null_counts_are_valid(tmp_path):
    path = _write(
        tmp_path,
        [
            _line(
                tasks_done=None,
                first_pass=None,
                reworked=None,
                blocked=None,
                blocked_by_429=None,
                verified_with_tests=None,
            )
        ],
    )
    assert validator.main(["--path", str(path)]) == 0


def test_bad_source_and_empty_notes_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(source="robot"), _line(notes="  ")])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'source' must be one of: agent, claude-with-user" in err
    assert "field 'notes' must be a non-empty string" in err


def test_secret_like_value_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(notes="token sk-abcdefgh12345678 leaked")])
    assert validator.main(["--path", str(path)]) == 1
    assert "looks like it contains a secret" in capsys.readouterr().err


def test_missing_file_exits_two(tmp_path, capsys):
    assert validator.main(["--path", str(tmp_path / "nope.jsonl")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_json_output(tmp_path, capsys):
    path = _write(tmp_path, [_line()])
    assert validator.main(["--path", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["weeks"] == ["2026-W52"]


def test_no_trailing_newline_is_reported(tmp_path, capsys):
    path = _write(tmp_path, [_line()], trailing_newline=False)
    assert validator.main(["--path", str(path)]) == 1
    assert "file does not end with a newline" in capsys.readouterr().err


def test_default_path_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("HEALTH_PATH", raising=False)
    assert str(validator.resolve_path()) == "/opt/data/hermes_one/reference/health.jsonl"
    monkeypatch.setenv("HEALTH_PATH", str(tmp_path / "health.jsonl"))
    assert validator.resolve_path() == tmp_path / "health.jsonl"
