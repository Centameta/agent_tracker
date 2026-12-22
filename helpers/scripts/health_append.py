#!/usr/bin/env python3
"""Append one validated weekly line to the local health log.

The local file is the source of truth:
`/opt/data/hermes_one/reference/health.jsonl` (override with `--path` or
`$HEALTH_PATH`); Drive `Hermes/reference/` is a backup pushed by
`lessons_push.py`. `health_weekly.py` computes the numbers and calls
`append_health`; this CLI is for manual appends and corrections. A count that
cannot be measured is `null` (`--tasks-done null`), never guessed. The line is
appended only when both the new record and the existing file are valid. On any
failure the script exits 2 and writes nothing. Existing lines are never
rewritten or reordered.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import health_validate as hv  # noqa: E402

VERSION = "1.0.0"


def build_record(
    *,
    week: str,
    date_from: str,
    date_to: str,
    tasks_done: int | None,
    first_pass: int | None,
    reworked: int | None,
    blocked: int | None,
    blocked_by_429: int | None,
    verified_with_tests: int | None,
    notes: str,
    source: str = "agent",
) -> dict[str, Any]:
    """Build a weekly health record in the canonical field order."""
    return {
        "week": week,
        "from": date_from,
        "to": date_to,
        "tasks_done": tasks_done,
        "first_pass": first_pass,
        "reworked": reworked,
        "blocked": blocked,
        "blocked_by_429": blocked_by_429,
        "verified_with_tests": verified_with_tests,
        "notes": notes,
        "source": source,
    }


def serialize_record(record: dict[str, Any]) -> str:
    """Render one record as a compact JSON Lines line (no trailing newline)."""
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def append_health(path: str | Path, record: dict[str, Any]) -> int:
    """Validate `record` and the existing file, then append. Returns the new line count.

    Raises ValueError (nothing written) when the record or the existing file is invalid.
    """
    errors = hv.validate_record(record)
    if errors:
        raise ValueError("invalid health record: " + "; ".join(errors))

    target = Path(path)
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    if existing.strip():
        count, existing_errors = hv.validate_text(existing, require_trailing_newline=False)
        if existing_errors:
            details = "; ".join(f"line {item['line']}: {item['error']}" for item in existing_errors)
            raise ValueError(
                f"existing health log has {len(existing_errors)} invalid line(s), refusing to append: {details}"
            )
    else:
        count = 0

    prefix = "" if (not existing or existing.endswith("\n")) else "\n"
    line = serialize_record(record) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(prefix + line)
        handle.flush()
    return count + 1


def parse_count(value: str, name: str) -> int | None:
    """Parse a CLI count value: `null`/`none` means unmeasured, otherwise a non-negative int."""
    text = value.strip().lower()
    if text in ("null", "none"):
        return None
    try:
        number = int(text)
    except ValueError as exc:
        raise ValueError(f"field {name!r} must be a non-negative integer or null") from exc
    if number < 0:
        raise ValueError(f"field {name!r} must be a non-negative integer or null")
    return number


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--week", required=True, help="ISO week, e.g. 2026-W52")
    parser.add_argument("--from", dest="date_from", required=True, help="first date covered, YYYY-MM-DD")
    parser.add_argument("--to", dest="date_to", required=True, help="last date covered, YYYY-MM-DD")
    parser.add_argument("--tasks-done", required=True, help="tasks closed as done, or null")
    parser.add_argument("--first-pass", default="null", help="tasks passing with no rework, or null")
    parser.add_argument("--reworked", default="null", help="tasks reopened or fixed after close, or null")
    parser.add_argument("--blocked", required=True, help="tasks blocked, or null")
    parser.add_argument("--blocked-by-429", required=True, help="cards blocked by provider 429s, or null")
    parser.add_argument("--verified-with-tests", default="null", help="tasks closed with a verification command, or null")
    parser.add_argument("--notes", required=True, help="one or two sentences on causes of rework or delay")
    parser.add_argument("--source", default="agent", help="one of: " + ", ".join(hv.ALLOWED_SOURCES))
    parser.add_argument("--path", help=f"health.jsonl path (default: ${hv.ENV_PATH} or {hv.DEFAULT_HEALTH_PATH})")
    parser.add_argument("--dry-run", action="store_true", help="print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"health_append {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = hv.resolve_path(args.path)
    try:
        record = build_record(
            week=args.week,
            date_from=args.date_from,
            date_to=args.date_to,
            tasks_done=parse_count(args.tasks_done, "tasks_done"),
            first_pass=parse_count(args.first_pass, "first_pass"),
            reworked=parse_count(args.reworked, "reworked"),
            blocked=parse_count(args.blocked, "blocked"),
            blocked_by_429=parse_count(args.blocked_by_429, "blocked_by_429"),
            verified_with_tests=parse_count(args.verified_with_tests, "verified_with_tests"),
            notes=args.notes,
            source=args.source,
        )
    except ValueError as exc:
        print(f"health-append: refused: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        errors = hv.validate_record(record)
        if errors:
            print("health-append: refused: " + "; ".join(errors), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "line": record}, ensure_ascii=False))
        else:
            print(serialize_record(record))
        return 0

    try:
        line_count = append_health(path, record)
    except ValueError as exc:
        print(f"health-append: refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"health-append: cannot write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"path": str(path), "written": True, "lines": line_count, "line": record}, ensure_ascii=False))
    else:
        print(f"health-append: appended line {line_count} to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
