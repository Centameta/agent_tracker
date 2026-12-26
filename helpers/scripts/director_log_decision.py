#!/usr/bin/env python3
"""Log one Director decision to the local decisions log in a single step.

The Director calls this for every decision it makes — a task created, a
priority changed, a plan changed, or any other Director decision — so logging is
one command, not an afterthought. It fills the Director fields automatically
(`timestamp` now in UTC, `date` the UTC day of that timestamp, `actor` default
`director`, `action`, `status` `active`, `source` `agent`) and hands the record
to `decisions_append.append_decision`, which validates both the new record and
the existing log with `decisions_validate` before appending. On any invalid
input it exits 2 and writes nothing. Existing lines are never rewritten.

One step:

    python3 helpers/scripts/director_log_decision.py \\
      --action task_created --task-id t_1234abcd \\
      --decision "Created a card to fix the stalled Drive inbox." \\
      --why "The inbox stopped on a malformed file and nothing else was queued." \\
      --alternatives "Waiting for the owner; folding the fix into another card."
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

import decisions_append as da  # noqa: E402
import decisions_validate as dv  # noqa: E402

VERSION = "1.0.0"
DEFAULT_ACTOR = "director"


def utc_now_iso(moment: dt.datetime | None = None) -> str:
    """Return the current UTC time in the log's canonical form (`YYYY-MM-DDTHH:MM:SSZ`)."""
    moment = moment or dt.datetime.now(dt.timezone.utc)
    return moment.astimezone(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_date_of(timestamp: str) -> str:
    """Return the UTC `YYYY-MM-DD` day of an ISO 8601 timestamp (falls back to the first 10 chars)."""
    try:
        moment = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return timestamp[:10]
    if moment.tzinfo is None:
        return timestamp[:10]
    return moment.astimezone(dt.timezone.utc).date().isoformat()


def build_director_record(
    *,
    task_id: str,
    action: str,
    decision: str,
    why: str,
    alternatives: str,
    actor: str = DEFAULT_ACTOR,
    timestamp: str | None = None,
    status: str = "active",
    source: str = "agent",
    supersedes: str | None = None,
) -> dict[str, Any]:
    """Build a Director decision record with the Director fields filled in."""
    moment = timestamp or utc_now_iso()
    return da.build_record(
        task_id=task_id,
        decision=decision,
        why=why,
        alternatives=alternatives,
        date=utc_date_of(moment),
        status=status,
        source=source,
        timestamp=moment,
        actor=actor,
        action=action,
        supersedes=supersedes,
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task-id", required=True, help="task the decision is about, or 'seed'")
    parser.add_argument("--action", required=True, help="one of: " + ", ".join(dv.ALLOWED_ACTIONS))
    parser.add_argument("--decision", required=True, help="what was decided, in one plain sentence")
    parser.add_argument("--why", required=True, help="the reason, in one or two sentences")
    parser.add_argument("--alternatives", required=True, help="what was considered and not chosen, in a short phrase")
    parser.add_argument("--actor", default=DEFAULT_ACTOR, help=f"who decided (default: {DEFAULT_ACTOR})")
    parser.add_argument("--timestamp", help="ISO 8601 UTC time (default: now, UTC)")
    parser.add_argument("--status", default="active", help="one of: " + ", ".join(dv.ALLOWED_STATUSES))
    parser.add_argument("--source", default="agent", help="one of: " + ", ".join(dv.ALLOWED_SOURCES))
    parser.add_argument("--supersedes", help="optional '<date> <task_id>' of the older line this replaces")
    parser.add_argument("--path", help=f"decisions.jsonl path (default: ${dv.ENV_PATH} or {dv.DEFAULT_DECISIONS_PATH})")
    parser.add_argument("--dry-run", action="store_true", help="print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"director_log_decision {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = dv.resolve_path(args.path)
    record = build_director_record(
        task_id=args.task_id,
        action=args.action,
        decision=args.decision,
        why=args.why,
        alternatives=args.alternatives,
        actor=args.actor,
        timestamp=args.timestamp,
        status=args.status,
        source=args.source,
        supersedes=args.supersedes,
    )

    if args.dry_run:
        errors = dv.validate_record(record)
        if errors:
            print("director-log-decision: refused: " + "; ".join(errors), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"path": str(path), "written": False, "line": record}, ensure_ascii=False))
        else:
            print(da.serialize_record(record))
        return 0

    try:
        line_count = da.append_decision(path, record)
    except ValueError as exc:
        print(f"director-log-decision: refused: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"director-log-decision: cannot write {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps({"path": str(path), "written": True, "lines": line_count, "line": record}, ensure_ascii=False))
    else:
        print(
            f"director-log-decision: logged {record['action']} for {record['task_id']} "
            f"by {record['actor']} at {record['timestamp']} (line {line_count} of {path})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
