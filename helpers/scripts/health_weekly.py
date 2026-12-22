#!/usr/bin/env python3
"""Compute one weekly health line from `kanban-reports/` and append it to the local health log.

Reads the task reports under `<reports-dir>/<YYYY-MM-DD>/tasks/*.md` for the
ISO week and derives:

- `tasks_done`: task reports whose `Status` starts with `done`.
- `blocked`: task reports whose `Status` starts with `blocked`.
- `blocked_by_429`: blocked task reports that mention a provider 429 / rate
  limit (`429`, `rate limit`, `throttle`).
- `verified_with_tests`: done task reports whose `## Verified` section names a
  real verification command (not `n/a` or a read-only narrative).
- `first_pass`, `reworked`: always `null`; task reports do not record review
  passes or reopens, and this script never guesses.
- All counts are `null` when the reports directory itself is missing.

The computed line is appended to `/opt/data/hermes_one/reference/health.jsonl`
(override with `--path` or `$HEALTH_PATH`) through `health_append.append_health`,
so the record and the existing file are validated before anything is written.
Rerunning for a week whose last line already matches skips; a changed
measurement appends a corrected line for the same week. Default reports
directory: `/opt/data/hermes_one/drive/kanban-reports` (the local Drive mirror
of `Hermes/kanban-reports/`; override with `--reports-dir` or
`$HEALTH_REPORTS_DIR`).

Exit codes: 0 appended/skipped, 2 refused or unreadable input.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import health_append as ha  # noqa: E402
import health_validate as hv  # noqa: E402

VERSION = "1.0.0"

ENV_REPORTS_DIR = "HEALTH_REPORTS_DIR"
DEFAULT_REPORTS_DIR = "/opt/data/hermes_one/drive/kanban-reports"

MEASURE_KEYS = (
    "week",
    "from",
    "to",
    "tasks_done",
    "first_pass",
    "reworked",
    "blocked",
    "blocked_by_429",
    "verified_with_tests",
    "source",
)

_DATE_DIR_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")
_TASK_ID_RE = re.compile(r"^(t_[0-9a-z]+)", re.IGNORECASE)
_STATUS_RE = re.compile(r"^\s*[-*]\s*\*\*Status:\*\*\s*(.+?)\s*$", re.MULTILINE)
_VERIFIED_HEADING_RE = re.compile(r"^##\s+Verified\s*$", re.MULTILINE | re.IGNORECASE)
_NEXT_HEADING_RE = re.compile(r"^##\s+\S", re.MULTILINE)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_COMMAND_VERB_RE = re.compile(
    r"^(?:\$ )?(?:pytest|python3?|cargo|pre-commit|shellcheck|shfmt|actionlint"
    r"|validate_repo\.py|release\.py|gh|git|bash|sh|nix|node|npm|make|curl|jq"
    r"|sqlite3|ctx7|fd|rg|rustfmt|trivy|yq|install-agent-tools\.sh)\b"
)
_BARE_COMMAND_RE = re.compile(
    r"(?i)\b(?:pytest|python3?|cargo\s+(?:test|check|fmt|clippy|build)|pre-commit"
    r"|shellcheck|shfmt|actionlint|validate_repo\.py|release\.py|gh\s+pr"
    r"|git\s+(?:status|diff|log|ls-remote)|nix\s+(?:eval|build|develop)|npm\s+|node\s+)\b"
)
_RATE_LIMIT_RE = re.compile(r"(?i)\b429\b|rate[ -]?limit|throttl")


@dataclass(frozen=True)
class TaskReport:
    task_id: str
    date: dt.date
    path: Path
    text: str


def utc_today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def current_week(today: Optional[dt.date] = None) -> str:
    """Return the ISO week label (`YYYY-Www`) for `today` (default: today, UTC)."""
    year, week, _ = (today or utc_today()).isocalendar()
    return f"{year}-W{week:02d}"


def week_bounds(week: str, today: Optional[dt.date] = None) -> tuple[dt.date, dt.date]:
    """Return `(from, to)` for an ISO week; the current week ends today, past weeks on Sunday."""
    year, number = hv.parse_week(week)
    monday = dt.date.fromisocalendar(year, number, 1)
    sunday = monday + dt.timedelta(days=6)
    now = today or utc_today()
    if monday > now:
        raise ValueError(f"week {week} is in the future")
    end = now if now <= sunday else sunday
    return monday, end


def resolve_reports_dir(path: str | None = None) -> Path:
    return Path(path or os.environ.get(ENV_REPORTS_DIR) or DEFAULT_REPORTS_DIR)


def _task_id(path: Path, text: str) -> str:
    match = _TASK_ID_RE.match(path.stem)
    if match:
        return match.group(1)
    heading = re.search(r"^#\s+([A-Za-z0-9_]+)", text, re.MULTILINE)
    return heading.group(1) if heading else path.stem


def collect_task_reports(reports_dir: Path, start: dt.date, end: dt.date) -> list[TaskReport]:
    """Collect task reports dated within `[start, end]`; the newest report per task wins."""
    latest: dict[str, TaskReport] = {}
    for day_dir in sorted(reports_dir.iterdir()):
        if not day_dir.is_dir():
            continue
        match = _DATE_DIR_RE.match(day_dir.name)
        if not match:
            continue
        day = dt.date.fromisoformat(day_dir.name)
        if day < start or day > end:
            continue
        tasks_dir = day_dir / "tasks"
        if not tasks_dir.is_dir():
            continue
        for path in sorted(tasks_dir.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            task_id = _task_id(path, text)
            latest[task_id] = TaskReport(task_id=task_id, date=day, path=path, text=text)
    return [latest[key] for key in sorted(latest)]


def status_kind(text: str) -> str:
    """Return `done`, `blocked`, `failed`, `other`, or `unknown` from a report's Status line."""
    match = _STATUS_RE.search(text)
    if not match:
        return "unknown"
    raw = match.group(1).strip().strip("`*_ ").lower()
    for kind in ("done", "blocked", "failed"):
        if raw.startswith(kind):
            return kind
    return "other"


def _verified_section(text: str) -> str | None:
    match = _VERIFIED_HEADING_RE.search(text)
    if not match:
        return None
    rest = text[match.end():]
    next_heading = _NEXT_HEADING_RE.search(rest)
    return rest[: next_heading.start()] if next_heading else rest


def _looks_like_command(snippet: str) -> bool:
    value = snippet.strip()
    if not value:
        return False
    lowered = value.lower()
    if lowered.startswith("n/a") or lowered in ("none", "true", "false"):
        return False
    if value.startswith("./"):
        return True
    first = value.split()[0]
    if first.endswith((".py", ".sh")):
        return True
    return bool(_COMMAND_VERB_RE.match(value))


def has_verification_command(text: str) -> bool:
    """True when the report's `## Verified` section shows a real verification command."""
    section = _verified_section(text)
    if section is None:
        return False
    body = section.strip()
    if not body:
        return False
    for snippet in _BACKTICK_RE.findall(body):
        if _looks_like_command(snippet):
            return True
    for line in body.splitlines():
        if _BARE_COMMAND_RE.search(line):
            return True
    return False


def compute_weekly(
    reports_dir: Path,
    week: str,
    *,
    today: Optional[dt.date] = None,
    source: str = "agent",
) -> dict[str, Any]:
    """Compute the weekly health record without writing anything."""
    start, end = week_bounds(week, today)
    if not reports_dir.is_dir():
        notes = (
            f"Reports directory missing at {reports_dir}; every count is null because nothing could be measured."
        )
        return ha.build_record(
            week=week,
            date_from=start.isoformat(),
            date_to=end.isoformat(),
            tasks_done=None,
            first_pass=None,
            reworked=None,
            blocked=None,
            blocked_by_429=None,
            verified_with_tests=None,
            notes=notes,
            source=source,
        )

    reports = collect_task_reports(reports_dir, start, end)
    done = [report for report in reports if status_kind(report.text) == "done"]
    blocked = [report for report in reports if status_kind(report.text) == "blocked"]
    blocked_429 = [report for report in blocked if _RATE_LIMIT_RE.search(report.text)]
    verified = [report for report in done if has_verification_command(report.text)]
    unclassified = [
        report for report in reports if status_kind(report.text) not in ("done", "blocked", "failed", "other")
    ]

    if reports:
        notes = (
            f"Computed from {len(reports)} task report(s) under {reports_dir} covering "
            f"{start.isoformat()}..{end.isoformat()}; first_pass and reworked are null because "
            "task reports do not record review passes or reopens."
        )
    else:
        notes = (
            f"No task reports found under {reports_dir} covering {start.isoformat()}..{end.isoformat()}; "
            "counts are 0 from the available reports and first_pass and reworked are null because "
            "task reports do not record review passes or reopens."
        )
    if unclassified:
        notes += f" {len(unclassified)} report(s) had no parseable Status line and were excluded."

    return ha.build_record(
        week=week,
        date_from=start.isoformat(),
        date_to=end.isoformat(),
        tasks_done=len(done),
        first_pass=None,
        reworked=None,
        blocked=len(blocked),
        blocked_by_429=len(blocked_429),
        verified_with_tests=len(verified),
        notes=notes,
        source=source,
    )


def last_record_for_week(text: str, week: str) -> Optional[dict[str, Any]]:
    """Return the last parsed record for `week` in existing health-log text, or None."""
    found: Optional[dict[str, Any]] = None
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and record.get("week") == week:
            found = record
    return found


def _same_measurement(previous: dict[str, Any], record: dict[str, Any]) -> bool:
    for key in MEASURE_KEYS:
        if previous.get(key) != record.get(key):
            return False
    return str(previous.get("notes", "")).startswith(str(record.get("notes", "")))


def _parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--week", help="ISO week, e.g. 2026-W52 (default: current week, UTC)")
    parser.add_argument(
        "--reports-dir",
        help=f"kanban-reports directory (default: ${ENV_REPORTS_DIR} or {DEFAULT_REPORTS_DIR})",
    )
    parser.add_argument("--path", help=f"health.jsonl path (default: ${hv.ENV_PATH} or {hv.DEFAULT_HEALTH_PATH})")
    parser.add_argument("--today", help="YYYY-MM-DD override for the current date (testing)")
    parser.add_argument("--source", default="agent", help="one of: " + ", ".join(hv.ALLOWED_SOURCES))
    parser.add_argument("--force", action="store_true", help="append a corrected line even when the week is unchanged")
    parser.add_argument("--dry-run", action="store_true", help="compute and print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"health_weekly {VERSION}")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _parse_args(argv)
    path = hv.resolve_path(args.path)
    reports_dir = resolve_reports_dir(args.reports_dir)
    today = dt.date.fromisoformat(args.today) if args.today else None
    week = args.week or current_week(today)

    try:
        record = compute_weekly(reports_dir, week, today=today, source=args.source)
    except ValueError as exc:
        print(f"health-weekly: refused: {exc}", file=sys.stderr)
        return 2

    errors = hv.validate_record(record)
    if errors:
        print("health-weekly: refused: " + "; ".join(errors), file=sys.stderr)
        return 2

    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if existing.strip():
        _, existing_errors = hv.validate_text(existing, require_trailing_newline=False)
        if existing_errors:
            details = "; ".join(f"line {item['line']}: {item['error']}" for item in existing_errors)
            print(
                f"health-weekly: refused: existing health log has {len(existing_errors)} invalid line(s): {details}",
                file=sys.stderr,
            )
            return 2

    previous = last_record_for_week(existing, week)
    if previous is not None and _same_measurement(previous, record) and not args.force:
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "action": "skipped", "line": record}, ensure_ascii=False))
        else:
            print(f"health-weekly: skipped (unchanged) {week} {path}")
        return 0

    if previous is not None:
        record["notes"] = record["notes"].rstrip() + f" Correction: supersedes the earlier {week} line."

    if args.dry_run:
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "action": "would_append", "line": record}, ensure_ascii=False))
        else:
            print(ha.serialize_record(record))
        return 0

    try:
        line_count = ha.append_health(path, record)
    except ValueError as exc:
        print(f"health-weekly: refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"health-weekly: cannot write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    if args.json:
        print(
            json.dumps(
                {"path": str(path), "written": True, "lines": line_count, "week": week, "line": record},
                ensure_ascii=False,
            )
        )
    else:
        print(f"health-weekly: appended line {line_count} to {path} ({week})")
        print(ha.serialize_record(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
