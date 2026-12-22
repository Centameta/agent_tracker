#!/usr/bin/env python3
"""Append one validated lesson line to the local lessons log.

The local file is the source of truth:
`/opt/data/hermes_one/reference/lessons.jsonl` (override with `--path` or
`$LESSONS_PATH`); Drive `Hermes/reference/` is a backup pushed by
`lessons_push.py`. Named arguments build the record,
`lessons_validate.validate_record` checks it (required fields, allowed
`category` / `status` / `source`, `YYYY-MM-DD` date, no key-shaped secrets),
and the line is appended only when both the new record and the existing file
are valid. On any failure the script exits 2 and writes nothing. Existing
lines are never rewritten or reordered.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import lessons_validate as lv  # noqa: E402

VERSION = "1.0.0"


def build_record(
    *,
    task_id: str,
    category: str,
    lesson: str,
    rule: str,
    evidence: str,
    date: str | None = None,
    status: str = "new",
    source: str = "agent",
    supersedes: str | None = None,
) -> dict[str, Any]:
    """Build a lesson record in the canonical field order."""
    record: dict[str, Any] = {
        "date": date or dt.datetime.now(dt.timezone.utc).date().isoformat(),
        "task_id": task_id,
        "category": category,
        "lesson": lesson,
        "rule": rule,
        "evidence": evidence,
        "status": status,
        "source": source,
    }
    if supersedes:
        record["supersedes"] = supersedes
    return record


def serialize_record(record: dict[str, Any]) -> str:
    """Render one record as a compact JSON Lines line (no trailing newline)."""
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def append_lesson(path: str | Path, record: dict[str, Any]) -> int:
    """Validate `record` and the existing file, then append. Returns the new line count.

    Raises ValueError (nothing written) when the record or the existing file is invalid.
    """
    errors = lv.validate_record(record)
    if errors:
        raise ValueError("invalid lesson record: " + "; ".join(errors))

    target = Path(path)
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    if existing.strip():
        count, existing_errors = lv.validate_text(existing, require_trailing_newline=False)
        if existing_errors:
            details = "; ".join(f"line {item['line']}: {item['error']}" for item in existing_errors)
            raise ValueError(f"existing lessons log has {len(existing_errors)} invalid line(s), refusing to append: {details}")
    else:
        count = 0

    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    line = serialize_record(record) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(prefix + line)
        handle.flush()
    return count + 1


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task-id", required=True, help="task that produced the lesson, or 'seed'")
    parser.add_argument("--category", required=True, help="one of: " + ", ".join(lv.ALLOWED_CATEGORIES))
    parser.add_argument("--lesson", required=True, help="what happened, in one or two plain sentences")
    parser.add_argument("--rule", required=True, help="the specific, checkable habit that prevents a repeat")
    parser.add_argument("--evidence", required=True, help="command output, commit hash, file path, or count")
    parser.add_argument("--date", help="YYYY-MM-DD (default: today, UTC)")
    parser.add_argument("--status", default="new", help="one of: " + ", ".join(lv.ALLOWED_STATUSES))
    parser.add_argument("--source", default="agent", help="one of: " + ", ".join(lv.ALLOWED_SOURCES))
    parser.add_argument("--supersedes", help="optional '<date> <task_id>' of the line this one replaces")
    parser.add_argument("--path", help=f"lessons.jsonl path (default: ${lv.ENV_PATH} or {lv.DEFAULT_LESSONS_PATH})")
    parser.add_argument("--dry-run", action="store_true", help="print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"lessons_append {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = lv.resolve_path(args.path)
    record = build_record(
        task_id=args.task_id,
        category=args.category,
        lesson=args.lesson,
        rule=args.rule,
        evidence=args.evidence,
        date=args.date,
        status=args.status,
        source=args.source,
        supersedes=args.supersedes,
    )

    if args.dry_run:
        errors = lv.validate_record(record)
        if errors:
            print("lessons-append: refused: " + "; ".join(errors), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "line": record}, ensure_ascii=False))
        else:
            print(serialize_record(record))
        return 0

    try:
        line_count = append_lesson(path, record)
    except ValueError as exc:
        print(f"lessons-append: refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"lessons-append: cannot write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"path": str(path), "written": True, "lines": line_count, "line": record}, ensure_ascii=False))
    else:
        print(f"lessons-append: appended line {line_count} to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
