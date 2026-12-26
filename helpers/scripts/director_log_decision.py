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

Covering-mode guard: while the wake script is in covering mode (the Director's
paid call failed with a usage or rate limit; `cover_active: true` in
/opt/data/state/director-wake.json, override with `--wake-state` or
`$DIRECTOR_WAKE_STATE`), this logger REFUSES `priority_changed` and
`plan_changed` with exit 2 and writes nothing: priority and plan changes need
the Director. Covering decisions stay loggable with `--actor default` and
action `task_created` or `other`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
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
COVER_REFUSED_ACTIONS = ("priority_changed", "plan_changed")


def default_wake_state_path() -> Path:
    """Path of the wake script's state file (covering-mode flag lives there)."""
    override = os.environ.get("DIRECTOR_WAKE_STATE")
    if override:
        return Path(override)
    home = Path(os.environ.get("HERMES_HOME", "/opt/data"))
    return home / "state" / "director-wake.json"


def covering_active(path: str | Path | None = None) -> bool:
    """True when the wake script's state file says covering mode is active."""
    p = Path(path) if path else default_wake_state_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(isinstance(raw, dict) and raw.get("cover_active"))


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
    parser.add_argument("--wake-state", help="director-wake state file read for the covering-mode guard "
                                             "(default: $DIRECTOR_WAKE_STATE or /opt/data/state/director-wake.json)")
    parser.add_argument("--dry-run", action="store_true", help="print the line without writing")
    parser.add_argument("--json", action="store_true", help="print a JSON result")
    parser.add_argument("--version", action="version", version=f"director_log_decision {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.action in COVER_REFUSED_ACTIONS and covering_active(args.wake_state):
        print(
            "director-log-decision: refused: covering mode is active (Director unavailable); "
            f"{args.action} needs the Director. Leave the decision for the Director and log covering "
            "work with --actor default --action other (or task_created).",
            file=sys.stderr,
        )
        return 2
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
