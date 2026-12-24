"""Offline tests for task_close_check.py (task-close branch/report/secret checks)."""
from __future__ import annotations

import os
from pathlib import Path

import task_close_check as check

GOOD_REPORT = """# t_c105e001: Task close check
- **Status:** `done`
- **Branch / Commit:** `task/t_c105e001-task-close-check @ abc1234`
- **PR:** `#32`
- **Repo:** `/workspace/agent_tracker`
- **Date:** `2026-12-24`
- **Lesson logged:** `2026-12-24 t_c105e001 — one-line lesson`
- **Decision logged:** `2026-12-24 t_c105e001 — one-line decision`
- **Health log:** `2026-W52 line, command output in Verified`

## Changed
- `helpers/scripts/task_close_check.py` — added validator

## Verify (before → after)
- **Before:** `pytest 400 passed`
- **After:** `pytest 420 passed`

## Verified
- **Command:** `/opt/dev-venv/bin/python -m pytest helpers/scripts/tests -q`
- **Result:** `420 passed`

## Not Tested
- none

## Self-review
- **Checked:** full diff against acceptance criteria
- **Found:** none
- **Fixed:** none

## Risks / Hotspots / Remaining
- none

## Found, not fixed
- none

## Acceptance Criteria
- [x] task-close check added
"""


def _fake_betterleaks(tmp_path: Path, rc: int = 0, output: str = "no leaks found") -> tuple[Path, Path]:
    args_file = tmp_path / "betterleaks-args.txt"
    script = tmp_path / "fake-betterleaks"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {args_file}\n"
        f"echo '{output}'\n"
        f"exit {rc}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, args_file


def test_branch_naming_accepts_task_hex_branch():
    assert check.check_branch("task/t_ff7741ef-daily-maintenance") == []


def test_branch_naming_rejects_malformed_branches():
    for branch in ("main", "task/ff7741ef-x", "task/t_XYZ-x", "feature/x"):
        errors = check.check_branch(branch)
        assert errors and "^task/t_[0-9a-f]+-" in errors[0]


def test_valid_report_passes():
    assert check.check_report(GOOD_REPORT) == []


def test_report_missing_self_review_fails():
    text = GOOD_REPORT.replace("## Self-review\n", "")
    errors = check.check_report(text)
    assert any("Self-review" in error for error in errors)


def test_report_missing_trails_fails():
    text = GOOD_REPORT.replace(
        "- **Lesson logged:** `2026-12-24 t_c105e001 — one-line lesson`\n", ""
    )
    text = text.replace(
        "- **Decision logged:** `2026-12-24 t_c105e001 — one-line decision`\n", ""
    )
    errors = check.check_report(text)
    assert any("Lesson logged:" in error for error in errors)
    assert any("Decision logged:" in error for error in errors)


def test_report_placeholder_or_empty_trail_fails():
    placeholder = GOOD_REPORT.replace(
        "`2026-12-24 t_c105e001 — one-line lesson`",
        "`<date task_id — one-line lesson>`",
    )
    assert any("placeholder" in e for e in check.check_report(placeholder))

    empty = GOOD_REPORT.replace(
        "- **Lesson logged:** `2026-12-24 t_c105e001 — one-line lesson`",
        "- **Lesson logged:**",
    )
    assert any("Lesson logged:" in e for e in check.check_report(empty))


def test_find_task_report_uses_explicit_and_env(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    report = tmp_path / "reports" / "task-report.md"
    report.parent.mkdir()
    report.write_text(GOOD_REPORT, encoding="utf-8")
    assert check.find_task_report(repo, str(report)) == report

    monkeypatch.setenv("TASK_REPORT_PATH", str(report))
    assert check.find_task_report(repo) == report

    monkeypatch.delenv("TASK_REPORT_PATH")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_does_not_exist")
    assert check.find_task_report(repo) is None


def test_scan_secrets_invokes_betterleaks_with_verified_flags(tmp_path):
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    script, args_file = _fake_betterleaks(tmp_path, rc=0)
    assert check.scan_secrets(helpers, str(script)) == []
    args = args_file.read_text(encoding="utf-8").splitlines()
    assert args == [
        "dir",
        "--no-banner",
        "--redact",
        "--exit-code",
        "1",
        str(helpers),
    ]


def test_scan_secrets_reports_findings(tmp_path):
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    script, _ = _fake_betterleaks(tmp_path, rc=1, output="Finding: secret")
    errors = check.scan_secrets(helpers, str(script))
    assert errors and "betterleaks reported potential leaks" in errors[0]


def test_scan_secrets_missing_binary_fails(tmp_path):
    helpers = tmp_path / "helpers"
    helpers.mkdir()
    errors = check.scan_secrets(helpers, str(tmp_path / "missing-betterleaks"))
    assert errors and "betterleaks not found" in errors[0]


def _repo_with_helpers(tmp_path: Path) -> Path:
    (tmp_path / "helpers" / "scripts").mkdir(parents=True)
    return tmp_path


def test_close_mode_passes_with_report_and_clean_scan(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    report = tmp_path / "task-report.md"
    report.write_text(GOOD_REPORT, encoding="utf-8")
    script, _ = _fake_betterleaks(tmp_path, rc=0)
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "task/t_c105e001-task-close-check",
            "--task-report",
            str(report),
            "--betterleaks",
            str(script),
        ]
    )
    assert rc == 0
    assert "task-close-validate: OK" in capsys.readouterr().out


def test_close_mode_missing_report_fails(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "task/t_c105e001-task-close-check",
            "--skip-secrets",
        ]
    )
    assert rc == 1
    assert "task-report.md not found" in capsys.readouterr().err


def test_close_mode_leak_fails(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    report = tmp_path / "task-report.md"
    report.write_text(GOOD_REPORT, encoding="utf-8")
    script, _ = _fake_betterleaks(tmp_path, rc=1, output="Finding: secret")
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "task/t_c105e001-task-close-check",
            "--task-report",
            str(report),
            "--betterleaks",
            str(script),
        ]
    )
    assert rc == 1
    assert "betterleaks reported potential leaks" in capsys.readouterr().err


def test_hook_skips_non_task_branch(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "main",
            "--hook",
            "--betterleaks",
            str(tmp_path / "missing-betterleaks"),
        ]
    )
    assert rc == 0
    assert "skipped (not a task branch: main)" in capsys.readouterr().out


def test_hook_rejects_malformed_task_branch(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    rc = check.main(
        ["--repo", str(repo), "--branch", "task/not-hex", "--hook", "--skip-secrets"]
    )
    assert rc == 1
    assert "does not match" in capsys.readouterr().err


def test_hook_task_branch_without_report_skips_report_checks(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    script, _ = _fake_betterleaks(tmp_path, rc=0)
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "task/t_c105e001-task-close-check",
            "--hook",
            "--betterleaks",
            str(script),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "task-report.md not found; skipping report checks" in out
    assert "task-close-validate: OK" in out


def test_hook_require_report_fails_when_missing(tmp_path, capsys):
    repo = _repo_with_helpers(tmp_path)
    script, _ = _fake_betterleaks(tmp_path, rc=0)
    rc = check.main(
        [
            "--repo",
            str(repo),
            "--branch",
            "task/t_c105e001-task-close-check",
            "--hook",
            "--require-report",
            "--betterleaks",
            str(script),
        ]
    )
    assert rc == 1
    assert "task-report.md not found" in capsys.readouterr().err
