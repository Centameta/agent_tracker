#!/usr/bin/env python3
"""Append one validated decision line to the local decisions log.

The local file is the source of truth:
`/opt/data/hermes_one/reference/decisions.jsonl` (override with `--path` or
`$DECISIONS_PATH`); Drive `Hermes/reference/` is a backup pushed by
`lessons_push.py`. Named arguments build the record,
`decisions_validate.validate_record` checks it (required fields, allowed
`status` / `source` / `action`, `YYYY-MM-DD` date, the optional Director fields
`timestamp` / `actor` / `action`, no key-shaped secrets), and the line is
appended only when both the new record and the existing file are valid. On any
failure the script exits 2 and writes nothing. Existing lines are never
rewritten or reordered.

The Director logs its decisions through `director_log_decision.py`, which calls
`build_record`/`append_decision` here with `actor`, `action`, and a UTC
`timestamp` filled in.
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

import decisions_validate as dv  # noqa: E402

VERSION = "1.0.0"


def build_record(
    *,
    task_id: str,
    decision: str,
    why: str,
    alternatives: str,
    date: str | None = None,
    status: str = "active",
    source: str = "agent",
    timestamp: str | None = None,
    actor: str | None = None,
    action: str | None = None,
    supersedes: str | None = None,
) -> dict[str, Any]:
    """Build a decision record in the canonical field order.

    The optional Director fields (`timestamp`, `actor`, `action`) are only
    included when given, so records without them keep the original 7-field
    shape byte-for-byte.
    """
    record: dict[str, Any] = {
        "date": date or dt.datetime.now(dt.timezone.utc).date().isoformat(),
        "task_id": task_id,
        "decision": decision,
        "why": why,
        "alternatives": alternatives,
        "status": status,
        "source": source,
    }
    for name, value in (("timestamp", timestamp), ("actor", actor), ("action", action)):
        if value is not None:
            record[name] = value
    if supersedes:
        record["supersedes"] = supersedes
    return record


def serialize_record(record: dict[str, Any]) -> str:
    """Render one record as a compact JSON Lines line (no trailing newline)."""
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def append_decision(path: str | Path, record: dict[str, Any]) -> int:
    """Validate `record` and the existing file, then append. Returns the new line count.

    Raises ValueError (nothing written) when the record or the existing file is invalid.
    """
    errors = dv.validate_record(record)
    if errors:
        raise ValueError("invalid decision record: " + "; ".join(errors))

    target = Path(path)
    existing = target.read_text(encoding="utf-8") if target.exists() else ""
    if existing.strip():
        count, existing_errors = dv.validate_text(existing, require_trailing_newline=False)
        if existing_errors:
            details = "; ".join(f"line {item['line']}: {item['error']}" for item in existing_errors)
            raise ValueError(
                f"existing decisions log has {len(existing_errors)} invalid line(s), refusing to append: {details}"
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


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task-id", required=True, help="task where the decision was made, or 'seed'")
    parser.add_argument("--decision", required=True, help="what was chosen, in one plain sentence")
    parser.add_argument("--why", required=True, help="the reason, in one or two sentences")
    parser.add_argument("--alternatives", required=True, help="what was considered and not chosen, in a short phrase")
    parser.add_argument("--date", help="YYYY-MM-DD (default: today, UTC)")
    parser.add_argument("--status", default="active", help="one of: " + ", ".join(dv.ALLOWED_STATUSES))
    parser.add_argument("--source", default="agent", help="one of: " + ", ".join(dv.ALLOWED_SOURCES))
    parser.add_argument("--timestamp", help="optional ISO 8601 UTC time, e.g. 2026-12-26T11:45:03Z (Director entries)")
    parser.add_argument("--actor", help="optional who decided, e.g. director, default, owner (Director entries)")
    parser.add_argument("--action", help="optional one of: " + ", ".join(dv.ALLOWED_ACTIONS))
    parser.add_argument("--supersedes", help="optional '<date> <task_id>' of the older line this replaces")
    parser.add_argument("--path", help=f"decisions.jsonl path (default: ${dv.ENV_PATH} or {dv.DEFAULT_DECISIONS_PATH})")
    parser.add_argument("--dry-run", action="store_true", help="print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"decisions_append {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = dv.resolve_path(args.path)
    record = build_record(
        task_id=args.task_id,
        decision=args.decision,
        why=args.why,
        alternatives=args.alternatives,
        date=args.date,
        status=args.status,
        source=args.source,
        timestamp=args.timestamp,
        actor=args.actor,
        action=args.action,
        supersedes=args.supersedes,
    )

    if args.dry_run:
        errors = dv.validate_record(record)
        if errors:
            print("decisions-append: refused: " + "; ".join(errors), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "line": record}, ensure_ascii=False))
        else:
            print(serialize_record(record))
        return 0

    try:
        line_count = append_decision(path, record)
    except ValueError as exc:
        print(f"decisions-append: refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"decisions-append: cannot write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"path": str(path), "written": True, "lines": line_count, "line": record}, ensure_ascii=False))
    else:
        print(f"decisions-append: appended line {line_count} to {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
