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
