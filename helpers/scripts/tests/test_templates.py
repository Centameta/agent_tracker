"""Offline checks that task templates keep the workflow sections workers rely on."""
from __future__ import annotations

from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[2] / "templates"


def _read(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def test_task_report_has_self_review_and_found_not_fixed() -> None:
    report = _read("task-report.md")
    assert "## Verify (before → after)" in report
    assert "## Self-review" in report
    assert "## Found, not fixed" in report


def test_task_inbox_prompts_verify_act_reverify_and_self_review() -> None:
    inbox = _read("task-inbox.md")
    assert "reference/agent-best-practices.md" in inbox
    for step in ("Verify first", "Act:", "Re-verify", "Self-review"):
        assert step in inbox


def test_task_inbox_wires_the_lessons_log_in_and_out() -> None:
    inbox = _read("task-inbox.md")
    assert "/opt/data/hermes_one/reference/lessons.jsonl" in inbox
    assert "source of truth" in inbox
    assert "Lessons in:" in inbox
    assert "Lesson out:" in inbox
    assert "lessons_append.py" in inbox
    assert "lessons_validate.py" in inbox
    # Logs are pushed once a day at the end of the day, never per task.
    assert "run `helpers/scripts/lessons_push.py`" not in inbox
    assert "f46459e995a7" in inbox
    assert "23:50 UTC" in inbox
    assert "/opt/data/hermes_one/drive/" not in inbox


def test_task_inbox_wires_the_decisions_and_health_logs() -> None:
    inbox = _read("task-inbox.md")
    assert "/opt/data/hermes_one/reference/decisions.jsonl" in inbox
    assert "/opt/data/hermes_one/reference/health.jsonl" in inbox
    assert "Decisions in:" in inbox
    assert "Decision out:" in inbox
    assert "Health log:" in inbox
    assert "do not reverse an `active` decision" in inbox
    assert "decisions_append.py" in inbox
    assert "decisions_validate.py" in inbox
    assert "health_weekly.py" in inbox
    assert "/opt/data/hermes_one/drive/" not in inbox


def test_task_report_has_lesson_logged_line() -> None:
    report = _read("task-report.md")
    assert "- **Lesson logged:**" in report
    assert "/opt/data/hermes_one/reference/lessons.jsonl" in report


def test_task_report_has_decision_and_health_lines() -> None:
    report = _read("task-report.md")
    assert "- **Decision logged:**" in report
    assert "/opt/data/hermes_one/reference/decisions.jsonl" in report
    assert "- **Health log:**" in report
    assert "/opt/data/hermes_one/reference/health.jsonl" in report


def test_templates_readme_points_at_the_local_lessons_log() -> None:
    readme = _read("README.md")
    assert "/opt/data/hermes_one/reference/lessons.jsonl" in readme
    assert "lessons_push.py" in readme
    assert "/opt/data/hermes_one/drive/reference/" not in readme


def test_templates_readme_points_at_the_decisions_and_health_logs() -> None:
    readme = _read("README.md")
    assert "/opt/data/hermes_one/reference/decisions.jsonl" in readme
    assert "/opt/data/hermes_one/reference/health.jsonl" in readme
    assert "decisions_append.py" in readme
    assert "health_weekly.py" in readme
    assert "decision logged" in readme.lower()
