"""Offline tests for health_weekly.py (weekly numbers from kanban-reports -> health.jsonl)."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import health_weekly as weekly
import pytest

TODAY = dt.date(2026, 12, 22)  # Tuesday of 2026-W52


def _report(status: str, *, verified: bool = True, body: str = "", title: str = "Task") -> str:
    lines = [f"# {title}", f"- **Status:** {status}", "", "## Changed", "- something", ""]
    if verified:
        lines += ["## Verified", "- `pytest helpers/scripts/tests -q` → 12 passed; `pre-commit run --all-files` → 9/9."]
    lines.append(body)
    return "\n".join(lines) + "\n"


def _write_report(root: Path, day: str, task_id: str, text: str) -> Path:
    path = root / day / "tasks" / f"{task_id}-slug.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run(tmp_path, *extra):
    return weekly.main([
        "--reports-dir", str(tmp_path / "reports"),
        "--path", str(tmp_path / "health.jsonl"),
        "--today", TODAY.isoformat(),
        *extra,
    ])


def test_week_bounds_and_current_week():
    assert weekly.current_week(TODAY) == "2026-W52"
    assert weekly.week_bounds("2026-W52", TODAY) == (dt.date(2026, 12, 21), dt.date(2026, 12, 22))
    assert weekly.week_bounds("2026-W51", TODAY) == (dt.date(2026, 12, 14), dt.date(2026, 12, 20))
    with pytest.raises(ValueError):
        weekly.week_bounds("2026-W53", TODAY)
    with pytest.raises(ValueError):
        weekly.week_bounds("2027-W01", TODAY)


def test_compute_weekly_counts_from_reports(tmp_path):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-21", "t_a", _report("`done`"))
    _write_report(reports, "2026-12-22", "t_b", _report("done (PR open awaiting review/merge)", verified=False))
    _write_report(
        reports,
        "2026-12-22",
        "t_c",
        _report("blocked", verified=False, body="\nBlocked by provider HTTP 429 rate limit.\n"),
    )
    _write_report(reports, "2026-12-22", "t_d", _report("blocked", verified=False, body="\nWaiting on human input.\n"))
    _write_report(reports, "2026-12-22", "t_e", _report("failed", verified=False))
    # Outside the current week window: ignored.
    _write_report(reports, "2026-12-20", "t_old", _report("done"))

    record = weekly.compute_weekly(reports, "2026-W52", today=TODAY)

    assert record["week"] == "2026-W52"
    assert record["from"] == "2026-12-21"
    assert record["to"] == "2026-12-22"
    assert record["tasks_done"] == 2
    assert record["blocked"] == 2
    assert record["blocked_by_429"] == 1
    assert record["verified_with_tests"] == 1
    assert record["first_pass"] is None
    assert record["reworked"] is None
    assert "first_pass and reworked are null" in record["notes"]
    assert "5 task report(s)" in record["notes"]
    assert record["source"] == "agent"


def test_newest_report_for_a_task_wins(tmp_path):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-21", "t_a", _report("`blocked`", verified=False))
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    record = weekly.compute_weekly(reports, "2026-W52", today=TODAY)
    assert record["tasks_done"] == 1
    assert record["blocked"] == 0


def test_verified_requires_a_real_command():
    assert weekly.has_verification_command(_report("done")) is True
    assert weekly.has_verification_command(_report("done", verified=False)) is False
    read_only = "# x\n- **Status:** `done`\n\n## Verified\n- **Command:** `n/a (read-only audit)`\n- **Result:** No automated tests run.\n"
    assert weekly.has_verification_command(read_only) is False
    narrative = "# x\n- **Status:** `done`\n\n## Verified\n- Read-only audit; `modified_settings: false`; counts cross-checked.\n"
    assert weekly.has_verification_command(narrative) is False
    script = "# x\n- **Status:** `done`\n\n## Verified\n- `t_1234_verify_resolve.py` → OK\n"
    assert weekly.has_verification_command(script) is True
    bare = "# x\n- **Status:** `done`\n\n## Verified\n- cargo test --workspace --locked — 41 passed.\n"
    assert weekly.has_verification_command(bare) is True


def test_status_kind_variants():
    assert weekly.status_kind(_report("`done`")) == "done"
    assert weekly.status_kind(_report("done (PR open awaiting review/merge)")) == "done"
    assert weekly.status_kind(_report("blocked by 429", verified=False)) == "blocked"
    assert weekly.status_kind(_report("`failed`", verified=False)) == "failed"
    assert weekly.status_kind("# x\nno status line\n") == "unknown"


def test_missing_reports_dir_yields_nulls_and_reason(tmp_path):
    record = weekly.compute_weekly(tmp_path / "missing", "2026-W52", today=TODAY)
    assert record["tasks_done"] is None
    assert record["blocked"] is None
    assert record["blocked_by_429"] is None
    assert record["verified_with_tests"] is None
    assert record["first_pass"] is None
    assert record["reworked"] is None
    assert "Reports directory missing" in record["notes"]


def test_empty_reports_dir_counts_zero_with_reason(tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    record = weekly.compute_weekly(reports, "2026-W52", today=TODAY)
    assert record["tasks_done"] == 0
    assert record["blocked"] == 0
    assert "No task reports found" in record["notes"]
    assert "first_pass and reworked are null" in record["notes"]


def test_unparseable_status_is_excluded_and_noted(tmp_path):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    _write_report(reports, "2026-12-22", "t_b", "# t_b\nNo status here\n")
    record = weekly.compute_weekly(reports, "2026-W52", today=TODAY)
    assert record["tasks_done"] == 1
    assert "1 report(s) had no parseable Status line" in record["notes"]


def test_main_appends_one_line_and_rerun_skips(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    path = tmp_path / "health.jsonl"

    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "health-weekly: appended line 1" in out
    assert '"week":"2026-W52"' in out
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["tasks_done"] == 1
    assert record["verified_with_tests"] == 1

    assert _run(tmp_path) == 0
    assert "skipped (unchanged) 2026-W52" in capsys.readouterr().out
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_changed_measurement_appends_a_corrected_line_for_the_same_week(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path) == 0
    capsys.readouterr()

    _write_report(reports, "2026-12-22", "t_b", _report("`done`"))
    assert _run(tmp_path) == 0
    out = capsys.readouterr().out
    assert "appended line 2" in out
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first, second = json.loads(lines[0]), json.loads(lines[1])
    assert first["week"] == second["week"] == "2026-W52"
    assert first["tasks_done"] == 1 and second["tasks_done"] == 2
    assert "Correction: supersedes the earlier 2026-W52 line." in second["notes"]

    assert _run(tmp_path) == 0
    assert "skipped (unchanged)" in capsys.readouterr().out
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_force_appends_correction_even_when_unchanged(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path) == 0
    capsys.readouterr()
    assert _run(tmp_path, "--force") == 0
    assert "appended line 2" in capsys.readouterr().out
    lines = path.read_text(encoding="utf-8").splitlines()
    assert "Correction:" in json.loads(lines[1])["notes"]


def test_dry_run_writes_nothing(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    path = tmp_path / "health.jsonl"
    assert _run(tmp_path, "--dry-run") == 0
    printed = capsys.readouterr().out.strip()
    assert json.loads(printed)["week"] == "2026-W52"
    assert not path.exists()


def test_json_output(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    assert _run(tmp_path, "--json") == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["written"] is True
    assert payload["week"] == "2026-W52"
    assert payload["line"]["tasks_done"] == 1


def test_refuses_invalid_existing_health_log(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    path = tmp_path / "health.jsonl"
    path.write_text("{broken\n", encoding="utf-8")
    assert _run(tmp_path) == 2
    assert "existing health log has 1 invalid line(s)" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "{broken\n"


def test_refuses_future_week(tmp_path, capsys):
    assert _run(tmp_path, "--week", "2027-W01") == 2
    assert "is in the future" in capsys.readouterr().err
    assert not (tmp_path / "health.jsonl").exists()


def test_default_week_is_current_week(tmp_path, capsys):
    reports = tmp_path / "reports"
    _write_report(reports, "2026-12-22", "t_a", _report("`done`"))
    assert _run(tmp_path) == 0
    assert '"week":"2026-W52"' in capsys.readouterr().out
