#!/usr/bin/env python3
"""Task-close checks for agent_tracker task branches.

Checks:
- branch name matches ``^task/t_[0-9a-f]+-``
- ``task-report.md`` contains the required headings (including ``## Self-review``)
  and filled ``Lesson logged:`` / ``Decision logged:`` trails
- ``betterleaks dir`` secret scan under ``helpers/``

Pre-commit hook mode (``--hook``) is scoped so unrelated commits and branches are
not blocked: branches that do not start with ``task/`` are skipped, and report
checks are skipped while a task branch has no ``task-report.md`` yet. The
helpers/ secret scan still runs on task branches. Close mode (default) is
strict: a missing report fails unless ``--skip-report`` is passed.

Exits 0 when every applicable check passes, 1 when any check fails.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

VERSION = "1.0.0"

BRANCH_RE = re.compile(r"^task/t_[0-9a-f]+-")

REQUIRED_HEADINGS = (
    "## Changed",
    "## Verify (before → after)",
    "## Verified",
    "## Not Tested",
    "## Self-review",
    "## Risks / Hotspots / Remaining",
    "## Found, not fixed",
    "## Acceptance Criteria",
)

TRAIL_LABELS = ("Lesson logged:", "Decision logged:")


def check_branch(branch: str) -> list[str]:
    """Return problems with the branch name; empty means valid."""
    if not branch or not BRANCH_RE.match(branch):
        return [f"branch {branch!r} does not match ^task/t_[0-9a-f]+-"]
    return []


def check_report(text: str) -> list[str]:
    """Return problems with a task-report.md; empty means valid."""
    errors: list[str] = []
    lines = text.splitlines()
    for heading in REQUIRED_HEADINGS:
        if not any(line.strip() == heading for line in lines):
            errors.append(f"task-report.md missing required heading: {heading}")

    for label in TRAIL_LABELS:
        pattern = re.compile(
            rf"^\s*(?:[-*]\s*)?(?:\*\*)?{re.escape(label)}(?:\*\*)?\s*(.*)$"
        )
        value = ""
        for line in lines:
            match = pattern.match(line)
            if match:
                value = match.group(1).strip().strip("*").strip().strip("`").strip()
                break
        if not value:
            errors.append(f"task-report.md missing filled {label} trail")
        elif value.startswith("<"):
            errors.append(f"task-report.md has placeholder {label} trail: {value}")
    return errors


def find_task_report(repo: Path, explicit: str | None = None) -> Path | None:
    """Resolve the task-report.md path from CLI, env, Kanban task, or repo root."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit))
    env_path = os.environ.get("TASK_REPORT_PATH")
    if env_path:
        candidates.append(Path(env_path))
    task = os.environ.get("HERMES_KANBAN_TASK")
    if task:
        candidates.extend(
            [
                Path(f"/opt/data/kanban/workspaces/{task}/task-report.md"),
                Path(f"/opt/data/kanban/attachments/{task}/task-report.md"),
            ]
        )
    candidates.append(repo / "task-report.md")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def scan_secrets(
    helpers_dir: Path, binary: str = "betterleaks", timeout: int = 300
) -> list[str]:
    """Run ``betterleaks dir`` over helpers/; empty means no findings/errors."""
    if not helpers_dir.is_dir():
        return [f"helpers directory not found for secret scan: {helpers_dir}"]
    executable = binary if Path(binary).exists() else shutil.which(binary)
    if not executable:
        return [f"betterleaks not found (looked for {binary!r})"]
    cmd = [
        executable,
        "dir",
        "--no-banner",
        "--redact",
        "--exit-code",
        "1",
        str(helpers_dir),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"betterleaks failed to run: {exc}"]
    if proc.returncode == 0:
        return []
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return [
        f"betterleaks reported potential leaks under {helpers_dir} "
        f"(exit {proc.returncode}): {output[-500:]}"
    ]


def current_branch(repo: Path) -> str | None:
    """Return the current git branch name, or None when it cannot be read."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    branch = proc.stdout.strip()
    return branch or None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="repository root (default: cwd)")
    parser.add_argument("--branch", help="branch name override (default: current git branch)")
    parser.add_argument("--task-report", help="path to task-report.md")
    parser.add_argument(
        "--hook",
        action="store_true",
        help="pre-commit hook mode: skip non-task branches and allow missing report",
    )
    parser.add_argument("--require-report", action="store_true", help="fail if task-report.md is missing even in --hook mode")
    parser.add_argument("--skip-branch", action="store_true", help="skip the branch naming check")
    parser.add_argument("--skip-report", action="store_true", help="skip the task-report checks")
    parser.add_argument("--skip-secrets", action="store_true", help="skip the betterleaks secret scan")
    parser.add_argument("--betterleaks", default="betterleaks", help="betterleaks executable (default: betterleaks)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo = Path(args.repo).resolve()
    branch = args.branch or current_branch(repo)

    if args.hook and (not branch or not branch.startswith("task/")):
        print(f"task-close-validate: skipped (not a task branch: {branch or 'unknown'})")
        return 0

    errors: list[str] = []
    checked: list[str] = []

    if not args.skip_branch:
        errors.extend(check_branch(branch or ""))
        checked.append("branch")

    report_path: Path | None = None
    if not args.skip_report:
        report_path = find_task_report(repo, args.task_report)
        if report_path is None:
            if args.hook and not args.require_report:
                print("task-close-validate: task-report.md not found; skipping report checks")
            else:
                errors.append("task-report.md not found (use --task-report, TASK_REPORT_PATH, or HERMES_KANBAN_TASK)")
        else:
            try:
                text = report_path.read_text(encoding="utf-8")
            except OSError as exc:
                errors.append(f"cannot read task-report.md {report_path}: {exc}")
            else:
                report_errors = check_report(text)
                errors.extend(f"{report_path}: {msg}" for msg in report_errors)
                checked.append(f"report:{report_path}")

    if not args.skip_secrets:
        secret_errors = scan_secrets(repo / "helpers", args.betterleaks)
        errors.extend(secret_errors)
        checked.append("secrets")

    if errors:
        for error in errors:
            print(f"task-close-validate: FAIL: {error}", file=sys.stderr)
        return 1
    print(f"task-close-validate: OK ({', '.join(checked) or 'no checks'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
