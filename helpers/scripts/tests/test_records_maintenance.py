"""Offline tests for records_maintenance.py (daily agent-record maintenance)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import decisions_validate as dv
import health_validate as hv
import lessons_validate as lv
import records_maintenance as rm


@pytest.fixture(autouse=True)
def _isolate_records_lock(tmp_path, monkeypatch):
    """Keep the run lock under tmp_path so tests never touch /opt/data/state."""
    monkeypatch.setenv("RECORDS_MAINTENANCE_LOCK", str(tmp_path / "state" / "records-maintenance.lock"))


def _decision(**overrides):
    record = {
        "date": "2026-12-20",
        "task_id": "t_old",
        "decision": "Use the local JSONL log as source of truth.",
        "why": "Local appends are instant.",
        "alternatives": "Drive only.",
        "status": "active",
        "source": "agent",
    }
    record.update(overrides)
    return record


def _lesson(**overrides):
    record = {
        "date": "2026-12-20",
        "task_id": "t_old",
        "category": "tooling",
        "lesson": "Old lesson text.",
        "rule": "Old rule.",
        "evidence": "Old evidence.",
        "status": "new",
        "source": "agent",
    }
    record.update(overrides)
    return record


def _health(**overrides):
    record = {
        "week": "2026-W51",
        "from": "2026-12-14",
        "to": "2026-12-19",
        "tasks_done": 1,
        "first_pass": None,
        "reworked": None,
        "blocked": 0,
        "blocked_by_429": 0,
        "verified_with_tests": 1,
        "notes": "Seed line.",
        "source": "agent",
    }
    record.update(overrides)
    return record


def _write_jsonl(path: Path, records) -> None:
    lines = []
    for record in records:
        if isinstance(record, str):
            lines.append(record)
        else:
            lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_env(tmp_path, *, decisions=None, lessons=None, health=None, memory=None, user=None, docs=None):
    ref = tmp_path / "ref"
    mem = tmp_path / "mem"
    doc_dir = tmp_path / "docs"
    state = tmp_path / "state"
    ref.mkdir()
    mem.mkdir()
    doc_dir.mkdir()
    state.mkdir()
    _write_jsonl(ref / "decisions.jsonl", decisions if decisions is not None else [_decision()])
    _write_jsonl(ref / "lessons.jsonl", lessons if lessons is not None else [_lesson()])
    _write_jsonl(ref / "health.jsonl", health if health is not None else [_health()])
    if memory is not None:
        (mem / "MEMORY.md").write_text(memory, encoding="utf-8")
    if user is not None:
        (mem / "USER.md").write_text(user, encoding="utf-8")
    for name, text in (docs or {}).items():
        (doc_dir / name).write_text(text, encoding="utf-8")
    return {
        "ref": ref,
        "mem": mem,
        "docs": doc_dir,
        "reports": tmp_path / "reports",
        "backups": tmp_path / "backups",
        "lock": state / "records-maintenance.lock",
    }


def _args(env, *extra):
    return [
        "--reference-dir", str(env["ref"]),
        "--memories-dir", str(env["mem"]),
        "--reference-doc-dir", str(env["docs"]),
        "--reports-dir", str(env["reports"]),
        "--backup-dir", str(env["backups"]),
        "--lock", str(env["lock"]),
        "--date", "2026-12-24",
        *extra,
    ]


def _lines(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_supersedes_marks_older_decision_superseded_in_place(tmp_path, capsys):
    env = _make_env(
        tmp_path,
        decisions=[
            _decision(task_id="t_old", decision="Old rule."),
            _decision(date="2026-12-23", task_id="t_new", decision="New rule.", supersedes="2026-12-20 t_old"),
        ],
    )
    assert rm.main(_args(env)) == 0
    records = _lines(env["ref"] / "decisions.jsonl")
    assert [r["status"] for r in records] == ["superseded", "active"]
    # only the status changed; the historical line is kept in place
    assert records[0]["decision"] == "Old rule."
    assert records[0]["task_id"] == "t_old"
    assert records[1]["decision"] == "New rule."
    assert dv.main(["--path", str(env["ref"] / "decisions.jsonl")]) == 0
    report = env["reports"] / "records_maintenance_2026-12-24.md"
    assert report.exists()
    assert report.stat().st_mode & 0o777 == 0o644
    text = report.read_text(encoding="utf-8")
    assert "line 1 (2026-12-20 t_old) status active -> superseded" in text
    assert list(env["backups"].iterdir())
    assert "decisions.jsonl" in capsys.readouterr().out


def test_dry_run_reports_plan_without_writing(tmp_path, capsys):
    env = _make_env(
        tmp_path,
        decisions=[
            _decision(task_id="t_old"),
            _decision(date="2026-12-23", task_id="t_new", decision="New rule.", supersedes="t_old"),
        ],
    )
    before = (env["ref"] / "decisions.jsonl").read_text(encoding="utf-8")
    assert rm.main(_args(env, "--dry-run")) == 0
    assert (env["ref"] / "decisions.jsonl").read_text(encoding="utf-8") == before
    assert not env["reports"].exists()
    assert not env["backups"].exists()
    out = capsys.readouterr().out
    assert "would apply:" in out
    assert "line 1 (2026-12-20 t_old) status active -> superseded" in out


def test_ambiguous_supersedes_is_flagged_and_left_untouched(tmp_path):
    env = _make_env(
        tmp_path,
        decisions=[
            _decision(task_id="t_dup", decision="Rule A."),
            _decision(task_id="t_dup", decision="Rule B."),
            _decision(date="2026-12-23", task_id="t_new", decision="Rule C.", supersedes="t_dup"),
        ],
    )
    assert rm.main(_args(env)) == 0
    records = _lines(env["ref"] / "decisions.jsonl")
    assert [r["status"] for r in records] == ["active", "active", "active"]
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "ambiguous, left untouched" in report


def test_dangling_and_chronologically_wrong_supersedes_are_flagged(tmp_path):
    env = _make_env(
        tmp_path,
        decisions=[
            _decision(date="2026-12-23", task_id="t_old", decision="Old."),
            _decision(date="2026-12-20", task_id="t_early", decision="Early.", supersedes="2026-12-23 t_old"),
            _decision(date="2026-12-21", task_id="t_missing", decision="Missing.", supersedes="t_nope"),
        ],
    )
    assert rm.main(_args(env)) == 0
    records = _lines(env["ref"] / "decisions.jsonl")
    assert all(r["status"] == "active" for r in records)
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "supersedes newer" in report
    assert "supersedes unknown record t_nope" in report


def test_duplicate_decisions_keep_newest_active(tmp_path):
    env = _make_env(tmp_path, decisions=[_decision(), _decision(), _decision(task_id="t_other", decision="Other.")])
    assert rm.main(_args(env)) == 0
    records = _lines(env["ref"] / "decisions.jsonl")
    assert [r["status"] for r in records] == ["superseded", "active", "active"]
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "exact duplicate of line 2" in report


def test_lessons_supersedes_retires_older_and_validates(tmp_path):
    env = _make_env(
        tmp_path,
        lessons=[
            _lesson(task_id="t_old"),
            _lesson(date="2026-12-23", task_id="t_new", lesson="New lesson.", supersedes="2026-12-20 t_old"),
        ],
    )
    assert rm.main(_args(env)) == 0
    records = _lines(env["ref"] / "lessons.jsonl")
    assert [r["status"] for r in records] == ["retired", "new"]
    assert lv.main(["--path", str(env["ref"] / "lessons.jsonl")]) == 0


def test_health_duplicate_week_and_identical_line_flagged_not_changed(tmp_path):
    env = _make_env(
        tmp_path,
        health=[
            _health(to="2026-12-19"),
            _health(to="2026-12-20", notes="Correction."),
            _health(to="2026-12-20", notes="Correction."),
        ],
    )
    before = (env["ref"] / "health.jsonl").read_text(encoding="utf-8")
    assert rm.main(_args(env)) == 0
    assert (env["ref"] / "health.jsonl").read_text(encoding="utf-8") == before
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "identical duplicate line(s) 2, 3" in report
    assert "multiple lines (last line wins" in report
    assert hv.main(["--path", str(env["ref"] / "health.jsonl")]) == 0


def test_health_correction_with_earlier_end_date_is_flagged(tmp_path):
    env = _make_env(
        tmp_path,
        health=[
            _health(week="2026-W52", **{"from": "2026-12-21"}, to="2026-12-23"),
            _health(week="2026-W52", **{"from": "2026-12-21"}, to="2026-12-22", notes="Correction."),
        ],
    )
    assert rm.main(_args(env)) == 0
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "correction order looks wrong" in report


def test_memory_duplicates_marked_inactive_conflicts_and_stale_paths_flagged(tmp_path):
    memory = "\n§\n".join(
        [
            "Approvals: cron_mode=approve.",
            "Container tools live in /opt/data/scripts.",
            "Container tools live in /opt/data/scripts.",
            "Approvals: cron_mode=deny.",
            "Missing helper at /opt/data/does-not-exist-xyz.py.",
        ]
    ) + "\n"
    env = _make_env(tmp_path, memory=memory, user="User prefers short reports.\n")
    assert rm.main(_args(env)) == 0
    entries = (env["mem"] / "MEMORY.md").read_text(encoding="utf-8").split("\n§\n")
    assert entries[0] == "Approvals: cron_mode=approve."
    assert entries[1].startswith("[INACTIVE 2026-12-24: duplicate of entry 3] ")
    assert entries[2] == "Container tools live in /opt/data/scripts."
    assert entries[3] == "Approvals: cron_mode=deny."
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "conflicting entries with label 'approvals'" in report
    assert "references missing path /opt/data/does-not-exist-xyz.py" in report
    assert "marked inactive (exact duplicate)" in report


def test_reference_docs_flag_duplicates_stale_paths_and_key_conflicts(tmp_path):
    docs = {
        "a.md": "# Title\n\n## Rules\n\n- Version: 1\n- Read the whole file at the start of every task and apply it.\n\n## Rules\n\n- Read the whole file at the start of every task and apply it.\n- See /opt/data/missing-doc-path.md\n",
        "b.md": "# Title\n\n## Rules\n\n- Version: 2\n- Daily maintenance: long prose bullet with a placeholder path /opt/data/reports/<YYYY-MM-DD>.md that is not a stale reference.\n",
    }
    env = _make_env(tmp_path, docs=docs)
    assert rm.main(_args(env)) == 0
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "duplicate heading 'rules'" in report
    assert "duplicate line at lines" in report
    assert "references missing path /opt/data/missing-doc-path.md" in report
    assert "has conflicting values" in report
    assert "<YYYY-MM-DD>" not in report
    # docs are read-only for the routine
    assert (env["docs"] / "a.md").read_text(encoding="utf-8") == docs["a.md"]


def test_schema_error_exits_one_and_leaves_file_untouched(tmp_path):
    env = _make_env(
        tmp_path,
        decisions=[_decision(), "{not json", _decision(date="2026-12-23", task_id="t_new", supersedes="t_old")],
    )
    before = (env["ref"] / "decisions.jsonl").read_text(encoding="utf-8")
    assert rm.main(_args(env)) == 1
    assert (env["ref"] / "decisions.jsonl").read_text(encoding="utf-8") == before
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "FAILED" in report
    assert "schema error(s) left untouched" in report


def test_stale_active_record_flagged(tmp_path):
    env = _make_env(
        tmp_path,
        decisions=[_decision(date="2026-01-01", task_id="t_ancient")],
        lessons=[_lesson(date="2026-01-01", task_id="t_ancient")],
    )
    assert rm.main(_args(env, "--stale-days", "90")) == 0
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "is active and" in report and "> 90d" in report
    assert report.count("is active and") == 2


def test_missing_memory_files_are_skipped(tmp_path):
    env = _make_env(tmp_path)
    assert rm.main(_args(env)) == 0
    report = (env["reports"] / "records_maintenance_2026-12-24.md").read_text(encoding="utf-8")
    assert "MEMORY.md: missing at" in report
    assert "USER.md: missing at" in report


def test_json_output_and_env_overrides_with_no_path_args(tmp_path, monkeypatch, capsys):
    env = _make_env(tmp_path, memory="User prefers short reports.\n")
    monkeypatch.setenv("RECORDS_REFERENCE_DIR", str(env["ref"]))
    monkeypatch.setenv("RECORDS_MEMORIES_DIR", str(env["mem"]))
    monkeypatch.setenv("RECORDS_REFERENCE_DOC_DIRS", str(env["docs"]))
    monkeypatch.setenv("RECORDS_MAINTENANCE_REPORTS_DIR", str(env["reports"]))
    monkeypatch.setenv("RECORDS_MAINTENANCE_BACKUP_DIR", str(env["backups"]))
    monkeypatch.setenv("RECORDS_MAINTENANCE_LOCK", str(env["lock"]))
    assert rm.main(["--date", "2026-12-24", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["mode"] == "apply"
    assert payload["report_path"] == str(env["reports"] / "records_maintenance_2026-12-24.md")
    assert Path(payload["report_path"]).exists()
