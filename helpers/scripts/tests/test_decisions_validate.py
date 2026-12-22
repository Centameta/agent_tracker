"""Offline tests for decisions_validate.py (decisions.jsonl whole-file validator)."""
from __future__ import annotations

import json

import decisions_validate as validator

GOOD = {
    "date": "2026-12-22",
    "task_id": "t_test",
    "decision": "Keep the decisions log local as JSON Lines.",
    "why": "Local appends are instant and one writer avoids sync conflicts.",
    "alternatives": "Store the log only in Drive; use a markdown table.",
    "status": "active",
    "source": "agent",
}


def _line(**overrides):
    record = dict(GOOD)
    record.update(overrides)
    return json.dumps(record, separators=(",", ":"))


def _write(tmp_path, lines, trailing_newline=True):
    text = "\n".join(lines) + ("\n" if trailing_newline else "")
    path = tmp_path / "decisions.jsonl"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_file_passes_and_exits_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), _line(task_id="seed", source="claude-with-user")])
    assert validator.main(["--path", str(path)]) == 0
    assert "OK (2 lines valid)" in capsys.readouterr().out


def test_empty_file_is_valid(tmp_path):
    path = tmp_path / "decisions.jsonl"
    path.write_text("", encoding="utf-8")
    assert validator.main(["--path", str(path)]) == 0


def test_invalid_json_line_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(), "{not json"])
    assert validator.main(["--path", str(path)]) == 1
    assert ":2: invalid JSON" in capsys.readouterr().err


def test_missing_required_field_exits_non_zero(tmp_path, capsys):
    record = dict(GOOD)
    del record["why"]
    path = _write(tmp_path, [json.dumps(record)])
    assert validator.main(["--path", str(path)]) == 1
    assert "missing required field(s): why" in capsys.readouterr().err


def test_unknown_field_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(owner="nobody")])
    assert validator.main(["--path", str(path)]) == 1
    assert "unknown field(s): owner" in capsys.readouterr().err


def test_bad_status_and_source_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(status="maybe"), _line(source="robot")])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'status' must be one of: active, superseded, reversed" in err
    assert "field 'source' must be one of: agent, human, claude-with-user" in err


def test_bad_date_and_impossible_date_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(date="22-12-2026"), _line(date="2026-02-30")])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'date' must be YYYY-MM-DD" in err
    assert "field 'date' is not a real date: 2026-02-30" in err


def test_empty_field_and_blank_line_exit_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(decision="  "), "", _line()])
    assert validator.main(["--path", str(path)]) == 1
    err = capsys.readouterr().err
    assert "field 'decision' must be a non-empty string" in err
    assert ":2: blank line" in err


def test_secret_like_value_exits_non_zero(tmp_path, capsys):
    path = _write(tmp_path, [_line(why="token sk-abcdefgh12345678 leaked")])
    assert validator.main(["--path", str(path)]) == 1
    assert "looks like it contains a secret" in capsys.readouterr().err


def test_missing_file_exits_two(tmp_path, capsys):
    assert validator.main(["--path", str(tmp_path / "nope.jsonl")]) == 2
    assert "cannot read" in capsys.readouterr().err


def test_json_output_and_summary(tmp_path, capsys):
    path = _write(tmp_path, [_line(), _line(status="superseded", supersedes="2026-12-19 seed")])
    assert validator.main(["--path", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["lines"] == 2
    assert payload["counts"]["status"] == {"active": 1, "superseded": 1}


def test_no_trailing_newline_is_reported(tmp_path, capsys):
    path = _write(tmp_path, [_line()], trailing_newline=False)
    assert validator.main(["--path", str(path)]) == 1
    assert "file does not end with a newline" in capsys.readouterr().err


def test_default_path_and_env_override(tmp_path, monkeypatch):
    monkeypatch.delenv("DECISIONS_PATH", raising=False)
    assert str(validator.resolve_path()) == "/opt/data/hermes_one/reference/decisions.jsonl"
    monkeypatch.setenv("DECISIONS_PATH", str(tmp_path / "dec.jsonl"))
    assert validator.resolve_path() == tmp_path / "dec.jsonl"
