"""Offline tests for lessons_validate.py (lessons.jsonl whole-file validator)."""
from __future__ import annotations

import json

import lessons_validate as validator

GOOD = {
    "date": "2026-12-22",
    "task_id": "t_test",
    "category": "workflow",
    "lesson": "A broken line in a JSONL log breaks every reader.",
    "rule": "Validate the whole file before saving.",
    "evidence": "lessons_validate.py exit 1 on line 2 of the test copy",
    "status": "new",
    "source": "agent",
}


def _line(**overrides):
    record = dict(GOOD)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def _write(tmp_path, lines, trailing_newline=True):
    text = "\n".join(lines) + ("\n" if trailing_newline else "")
    path = tmp_path / "lessons.jsonl"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_file_passes_and_exits_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), _line(task_id="t_other")])
    assert validator.main(["--path", str(path)]) == 0
    out = capsys.readouterr().out
    assert "OK (2 lines valid)" in out


def test_empty_file_is_valid(tmp_path):
    path = tmp_path / "lessons.jsonl"
    path.write_text("", encoding="utf-8")
    assert validator.main(["--path", str(path)]) == 0


def test_invalid_json_line_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), "{not json"])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert ":2: invalid JSON" in err


def test_missing_required_field_exits_non_zero(tmp_path, capsys):
    record = dict(GOOD)
    del record["rule"]
    path = _write(tmp_path, [json.dumps(record)])
    assert validator.main(["--path", str(path)]) == 1
    assert "missing required field(s): rule" in capsys.readouterr().err


def test_bad_category_status_and_source_exit_non_zero(tmp_path, capsys):
    path = _write(
        tmp_path,
        [
            _line(category="misc"),
            _line(status="done"),
            _line(source="robot"),
        ],
    )
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'category' must be one of" in err
    assert "field 'status' must be one of" in err
    assert "field 'source' must be one of" in err


def test_bad_date_and_impossible_date_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(date="22-12-2026"), _line(date="2026-02-30")])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'date' must be YYYY-MM-DD" in err
    assert "field 'date' is not a real date: 2026-02-30" in err


def test_blank_line_and_missing_trailing_newline_are_errors(tmp_path):
    path = tmp_path / "lessons.jsonl"
    path.write_text(_line() + "\n\n" + _line(), encoding="utf-8")
    count, errors = validator.validate_text(path.read_text(encoding="utf-8"))
    assert count == 2
    messages = [item["error"] for item in errors]
    assert "blank line" in messages
    assert "file does not end with a newline" in messages


def test_unknown_field_and_empty_field_are_errors():
    record = dict(GOOD, categroy="typo", evidence="   ")
    errors = validator.validate_record(record)
    assert any("unknown field(s): categroy" in item for item in errors)
    assert any("field 'evidence' must be a non-empty string" in item for item in errors)


def test_secret_like_value_is_rejected():
    errors = validator.validate_record(dict(GOOD, evidence="token sk-abcdef1234567890 leaked"))
    assert any("looks like it contains a secret" in item for item in errors)


def test_non_object_line_is_rejected():
    errors = validator.validate_record(["not", "an", "object"])
    assert errors == ["line is not a JSON object"]


def test_supersedes_is_optional_but_validated():
    assert validator.validate_record(dict(GOOD, supersedes="2026-12-19 seed")) == []
    assert validator.validate_record(dict(GOOD, supersedes="")) == [
        "field 'supersedes' must be a non-empty string when present"
    ]


def test_missing_file_exits_two(tmp_path, capsys):
    assert validator.main(["--path", str(tmp_path / "nope.jsonl")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_json_output_reports_counts(tmp_path, capsys):
    path = _write(tmp_path, [_line(), _line(status="adopted", category="code")])
    assert validator.main(["--path", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["lines"] == 2
    assert payload["errors"] == []
    assert payload["counts"]["status"] == {"new": 1, "adopted": 1}
    assert payload["counts"]["category"] == {"workflow": 1, "code": 1}


def test_path_resolution_prefers_argument_then_env(monkeypatch):
    monkeypatch.setenv("LESSONS_PATH", "/tmp/from-env.jsonl")
    assert str(validator.resolve_path()) == "/tmp/from-env.jsonl"
    assert str(validator.resolve_path("/tmp/from-arg.jsonl")) == "/tmp/from-arg.jsonl"
    monkeypatch.delenv("LESSONS_PATH")
    assert str(validator.resolve_path()) == validator.DEFAULT_LESSONS_PATH


def test_default_path_is_the_local_source_of_truth(monkeypatch):
    monkeypatch.delenv("LESSONS_PATH", raising=False)
    assert validator.DEFAULT_LESSONS_PATH == "/opt/data/hermes_one/reference/lessons.jsonl"
    assert str(validator.resolve_path()) == "/opt/data/hermes_one/reference/lessons.jsonl"
    assert "hermes_one/drive" not in validator.DEFAULT_LESSONS_PATH
