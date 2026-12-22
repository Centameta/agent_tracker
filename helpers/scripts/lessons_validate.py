#!/usr/bin/env python3
"""Validate every line of the local lessons log (`/opt/data/hermes_one/reference/lessons.jsonl`).

The local file is the source of truth (`$LESSONS_PATH` or `--path` override);
Drive `Hermes/reference/` is a backup pushed by `lessons_push.py`.
The log is JSON Lines: one lesson object per line. A single broken line breaks
every reader, so this helper checks every line for valid JSON, the required
fields from `lessons-README.md`, allowed `category` / `status` /
`source` values, a `YYYY-MM-DD` date, no blank lines, and no key-shaped
secrets. Exits 0 when the whole file is valid, 1 when any line is bad, and 2
when the file is missing or unreadable.

The validation functions are importable so `lessons_append.py` applies the
same rules before writing a line.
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

ENV_PATH = "LESSONS_PATH"
DEFAULT_LESSONS_PATH = "/opt/data/hermes_one/reference/lessons.jsonl"

REQUIRED_FIELDS = (
    "date",
    "task_id",
    "category",
    "lesson",
    "rule",
    "evidence",
    "status",
    "source",
)
OPTIONAL_FIELDS = ("supersedes",)

ALLOWED_CATEGORIES = ("workflow", "code", "tooling", "provider", "git", "process", "wasm")
ALLOWED_STATUSES = ("new", "adopted", "retired")
ALLOWED_SOURCES = ("agent", "human", "claude-with-user")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SECRET_RES = (
    re.compile(
        r"\b(sk-[A-Za-z0-9_-]{8,}|oc_[A-Za-z0-9_-]{8,}|cb_[A-Za-z0-9_-]{8,}"
        r"|ghp_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|AIza[0-9A-Za-z_-]{16,})\b"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)


def resolve_path(path: str | None = None) -> Path:
    """Return the log path: explicit argument, then `$LESSONS_PATH`, then default."""
    return Path(path or os.environ.get(ENV_PATH) or DEFAULT_LESSONS_PATH)


def find_secret(text: str) -> str | None:
    """Return a redacted marker for a key-shaped string in `text`, else None."""
    for pattern in _SECRET_RES:
        match = pattern.search(text)
        if match:
            return f"{match.group(0)[:4]}... (redacted)"
    return None


def validate_record(record: Any) -> list[str]:
    """Return a list of problems with one lesson object; empty means valid."""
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

    for name in REQUIRED_FIELDS:
        if name not in record:
            continue
        value = record[name]
        if not isinstance(value, str) or not value.strip():
            errors.append(f"field {name!r} must be a non-empty string")
        else:
            secret = find_secret(value)
            if secret:
                errors.append(f"field {name!r} looks like it contains a secret: {secret}")

    supersedes = record.get("supersedes")
    if supersedes is not None and (not isinstance(supersedes, str) or not supersedes.strip()):
        errors.append("field 'supersedes' must be a non-empty string when present")

    date_value = record.get("date")
    if isinstance(date_value, str) and date_value.strip():
        if not _DATE_RE.match(date_value):
            errors.append("field 'date' must be YYYY-MM-DD")
        else:
            try:
                dt.date.fromisoformat(date_value)
            except ValueError:
                errors.append(f"field 'date' is not a real date: {date_value}")

    for name, allowed in (
        ("category", ALLOWED_CATEGORIES),
        ("status", ALLOWED_STATUSES),
        ("source", ALLOWED_SOURCES),
    ):
        value = record.get(name)
        if isinstance(value, str) and value.strip() and value not in allowed:
            errors.append(f"field {name!r} must be one of: " + ", ".join(allowed))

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
    """Validate the lessons log at `path`. Raises OSError when unreadable."""
    return validate_text(Path(path).read_text(encoding="utf-8"))


def summarize(records: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Count records by `status` and `category` (valid records only)."""
    counts: dict[str, dict[str, int]] = {"status": {}, "category": {}}
    for record in records:
        for key in ("status", "category"):
            value = record.get(key)
            if isinstance(value, str):
                counts[key][value] = counts[key].get(value, 0) + 1
    return counts


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", help=f"lessons.jsonl path (default: ${ENV_PATH} or {DEFAULT_LESSONS_PATH})")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"lessons_validate {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = resolve_path(args.path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"lessons-validate: cannot read {path}: {exc.strerror or exc}", file=sys.stderr)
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
                    "counts": summarize(records),
                },
                indent=2,
                sort_keys=True,
            )
        )
    elif valid:
        print(f"lessons-validate: OK ({count} lines valid) {path}")
    else:
        for item in errors:
            print(f"{path}:{item['line']}: {item['error']}", file=sys.stderr)
        print(f"lessons-validate: FAILED ({len(errors)} error(s) in {count} lines) {path}", file=sys.stderr)
    return 0 if valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
