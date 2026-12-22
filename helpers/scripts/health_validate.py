#!/usr/bin/env python3
"""Validate every line of the local weekly health log (`/opt/data/hermes_one/reference/health.jsonl`).

The local file is the source of truth (`$HEALTH_PATH` or `--path` override);
Drive `Hermes/reference/` is a backup pushed by `lessons_push.py`.
The log is JSON Lines: one weekly measurement object per line. A single broken
line breaks every reader, so this helper checks every line for valid JSON, the
required fields from `decisions-and-health-README.md`, an ISO `week` that
matches the `from`/`to` dates, `YYYY-MM-DD` dates with `from <= to`, allowed
`source` values, integer-or-null counts, no blank lines, and no key-shaped
secrets. Exits 0 when the whole file is valid, 1 when any line is bad, and 2
when the file is missing or unreadable.

The validation functions are importable so `health_append.py` applies the same
rules before writing a line.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

ENV_PATH = "HEALTH_PATH"
DEFAULT_HEALTH_PATH = "/opt/data/hermes_one/reference/health.jsonl"

REQUIRED_FIELDS = (
    "week",
    "from",
    "to",
    "tasks_done",
    "first_pass",
    "reworked",
    "blocked",
    "blocked_by_429",
    "verified_with_tests",
    "notes",
    "source",
)
OPTIONAL_FIELDS = ()
COUNT_FIELDS = (
    "tasks_done",
    "first_pass",
    "reworked",
    "blocked",
    "blocked_by_429",
    "verified_with_tests",
)
TEXT_FIELDS = ("week", "from", "to", "notes", "source")

ALLOWED_SOURCES = ("agent", "claude-with-user")

_WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SECRET_RES = (
    re.compile(
        r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,}"
        r"|ghp_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|AIza[0-9A-Za-z_-]{16,})\b"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)


def resolve_path(path: str | None = None) -> Path:
    """Return the log path: explicit argument, then `$HEALTH_PATH`, then default."""
    return Path(path or os.environ.get(ENV_PATH) or DEFAULT_HEALTH_PATH)


def find_secret(text: str) -> str | None:
    """Return a redacted marker for a key-shaped string in `text`, else None."""
    for pattern in _SECRET_RES:
        match = pattern.search(text)
        if match:
            return f"{match.group(0)[:4]}... (redacted)"
    return None


def parse_week(value: str) -> tuple[int, int]:
    """Parse `YYYY-Www` into `(iso_year, iso_week)`; raises ValueError when invalid."""
    match = _WEEK_RE.match(value)
    if not match:
        raise ValueError("field 'week' must be YYYY-Www")
    year, week = int(match.group(1)), int(match.group(2))
    try:
        dt.date.fromisocalendar(year, week, 1)
    except ValueError as exc:
        raise ValueError(f"field 'week' is not a real ISO week: {value}") from exc
    return year, week


def _parse_date(value: Any, field: str, errors: list[str]) -> dt.date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    if not _DATE_RE.match(value):
        errors.append(f"field {field!r} must be YYYY-MM-DD")
        return None
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        errors.append(f"field {field!r} is not a real date: {value}")
        return None


def validate_record(record: Any) -> list[str]:
    """Return a list of problems with one weekly health object; empty means valid."""
    if not isinstance(record, dict):
        return ["line is not a JSON object"]

    errors: list[str] = []
    missing = [name for name in REQUIRED_FIELDS if name not in record]
    if missing:
        errors.append("missing required field(s): " + ", ".join(missing))

    known = set(REQUIRED_FIELDS) | set(OPTIONAL_FIELDS)
    unknown = sorted(set(record) - known)
    if unknown:
        errors.append("unknown field(s): " + ", ".join(unknown))

    for name in TEXT_FIELDS:
        if name not in record:
            continue
        value = record[name]
        if not isinstance(value, str) or not value.strip():
            errors.append(f"field {name!r} must be a non-empty string")
            continue
        secret = find_secret(value)
        if secret:
            errors.append(f"field {name!r} looks like it contains a secret: {secret}")

    for name in COUNT_FIELDS:
        if name not in record:
            continue
        value = record[name]
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append(f"field {name!r} must be a non-negative integer or null")

    week_value = record.get("week")
    parsed_week: tuple[int, int] | None = None
    if isinstance(week_value, str) and week_value.strip():
        try:
            parsed_week = parse_week(week_value)
        except ValueError as exc:
            errors.append(str(exc))

    start = _parse_date(record.get("from"), "from", errors)
    end = _parse_date(record.get("to"), "to", errors)
    if start and end:
        if start > end:
            errors.append("field 'from' must not be after 'to'")
        if parsed_week:
            for field, value in (("from", start), ("to", end)):
                if value.isocalendar()[:2] != parsed_week:
                    errors.append(f"field {field!r} is not in ISO week {week_value}")

    value = record.get("source")
    if isinstance(value, str) and value.strip() and value not in ALLOWED_SOURCES:
        errors.append("field 'source' must be one of: " + ", ".join(ALLOWED_SOURCES))

    return errors


def validate_text(text: str, *, require_trailing_newline: bool = True) -> tuple[int, list[dict[str, Any]]]:
    """Validate JSON Lines text. Returns `(record_count, errors)`.

    `errors` holds `{"line": <1-based line number>, "error": <message>}` entries.
    """
    errors: list[dict[str, Any]] = []
    count = 0
    if text and require_trailing_newline and not text.endswith("\n"):
        errors.append({"line": len(text.splitlines()), "error": "file does not end with a newline"})
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            errors.append({"line": number, "error": "blank line"})
            continue
        count += 1
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append({"line": number, "error": f"invalid JSON: {exc.msg}"})
            continue
        for message in validate_record(record):
            errors.append({"line": number, "error": message})
    return count, errors


def validate_file(path: str | Path) -> tuple[int, list[dict[str, Any]]]:
    """Validate the health log at `path`. Raises OSError when unreadable."""
    return validate_text(Path(path).read_text(encoding="utf-8"))


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the number of lines and the weeks covered by valid records."""
    weeks = [record["week"] for record in records if isinstance(record.get("week"), str)]
    return {"lines": len(records), "weeks": sorted(set(weeks))}


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", help=f"health.jsonl path (default: ${ENV_PATH} or {DEFAULT_HEALTH_PATH})")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"health_validate {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = resolve_path(args.path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"health-validate: cannot read {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    count, errors = validate_text(text)
    valid = not errors
    records: list[dict[str, Any]] = []
    if args.json:
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)

    if args.json:
        print(
            json.dumps(
                {
                    "path": str(path),
                    "valid": valid,
                    "lines": count,
                    "errors": errors,
                    "weeks": summarize(records)["weeks"],
                },
                indent=2,
                sort_keys=True,
            )
        )
    elif valid:
        print(f"health-validate: OK ({count} lines valid) {path}")
    else:
        for item in errors:
            print(f"{path}:{item['line']}: {item['error']}", file=sys.stderr)
        print(f"health-validate: FAILED ({len(errors)} error(s) in {count} lines) {path}", file=sys.stderr)
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
