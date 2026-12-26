#!/usr/bin/env python3
"""Render the Director's daily decision summary for the owner.

Reads the local decisions log (`/opt/data/hermes_one/reference/decisions.jsonl`,
`$DECISIONS_PATH` / `--path` override), keeps the Director's records for one UTC
day (`--day`, default: yesterday UTC) and renders a short plain-language
Markdown digest of what the Director decided and why. A record counts as the
Director's when its `actor` is `director` (case-insensitive) or, for older lines
without `actor`, when its `decision` text starts with `Director:`.

The digest is printed to stdout (cron delivery) and written to
`/opt/data/hermes_one/reports/director/daily_decisions_<YYYY-MM-DD>.md`
(`$DIRECTOR_SUMMARY_DIR` / `--out-dir` override; `--no-write` prints only).
Exit 0 rendered (including "no decisions that day"), 1 the log has an invalid
line (nothing written), 2 the log is missing/unreadable or an argument is bad.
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

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import decisions_validate as dv  # noqa: E402

VERSION = "1.0.0"
ENV_OUT_DIR = "DIRECTOR_SUMMARY_DIR"
DEFAULT_OUT_DIR = "/opt/data/hermes_one/reports/director"
DEFAULT_ACTOR = "director"

ACTION_LABELS = {
    "task_created": "Task created",
    "priority_changed": "Priority changed",
    "plan_changed": "Plan changed",
    "other": "Decision",
}
LEGACY_PREFIX = "Director:"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class InvalidLog(ValueError):
    """The decisions log has at least one invalid line."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.errors = errors
        super().__init__(f"{len(errors)} invalid line(s) in the decisions log")


def resolve_day(day: str | None, today: dt.date | None = None) -> str:
    """Return the UTC day to summarize: `--day`, or yesterday UTC by default."""
    if day is None:
        base = today or dt.datetime.now(dt.timezone.utc).date()
        return (base - dt.timedelta(days=1)).isoformat()
    if not _DATE_RE.match(day):
        raise ValueError(f"--day must be YYYY-MM-DD, got {day!r}")
    try:
        dt.date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError(f"--day is not a real date: {day}") from exc
    return day


def load_records(path: Path) -> list[dict[str, Any]]:
    """Read and validate the decisions log; raise InvalidLog on any bad line."""
    text = path.read_text(encoding="utf-8")
    _, errors = dv.validate_text(text)
    if errors:
        raise InvalidLog(errors)
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.strip():
            records.append(json.loads(line))
    return records


def is_director_record(record: dict[str, Any], actor: str = DEFAULT_ACTOR) -> bool:
    """True when the record was made by the Director (actor field, or the legacy prefix)."""
    record_actor = record.get("actor")
    if isinstance(record_actor, str) and record_actor.strip():
        return record_actor.strip().lower() == actor.strip().lower()
    decision = record.get("decision")
    return isinstance(decision, str) and decision.strip().startswith(LEGACY_PREFIX)


def _clean_decision(text: str) -> str:
    text = text.strip()
    if text.startswith(LEGACY_PREFIX):
        stripped = text[len(LEGACY_PREFIX):].strip()
        if stripped:
            return stripped
    return text


def _time_label(record: dict[str, Any]) -> str:
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp.strip():
        return "time not recorded"
    try:
        moment = dt.datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return timestamp
    if moment.tzinfo is not None:
        moment = moment.astimezone(dt.timezone.utc)
    return moment.strftime("%H:%M UTC")


def _ordered(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order records by timestamp (untimestamped legacy lines last), file order breaking ties."""
    return [
        record
        for _, record in sorted(
            enumerate(records),
            key=lambda pair: (str(pair[1].get("timestamp") or "9999"), pair[0]),
        )
    ]


def render_summary(day: str, records: list[dict[str, Any]], path: Path | str, actor: str = DEFAULT_ACTOR) -> str:
    """Render the Markdown digest for one UTC day from the whole log's records."""
    day_records = [record for record in records if record.get("date") == day]
    director_records = _ordered([record for record in day_records if is_director_record(record, actor)])

    lines = [f"# Director decisions — {day}", ""]
    if not director_records:
        lines.append(f"No Director decisions were logged on {day} (UTC).")
    else:
        count = len(director_records)
        noun = "decision" if count == 1 else "decisions"
        lines.append(f"What the Director decided on {day} (UTC), and why — {count} {noun}.")
        lines.append("")
        for index, record in enumerate(director_records, start=1):
            action = record.get("action")
            label = ACTION_LABELS.get(action, str(action)) if action else "Decision"
            task_id = record.get("task_id", "")
            header = f"{index}. **{_time_label(record)} · {label}** (`{task_id}`)"
            lines.append(f"{header} — {_clean_decision(str(record.get('decision', '')))}")
            lines.append(f"   - **Why:** {str(record.get('why', '')).strip()}")
            lines.append(f"   - **Not chosen:** {str(record.get('alternatives', '')).strip()}")
            status = record.get("status")
            if status and status != "active":
                lines.append(f"   - **Status:** {status}")
    lines.append("")
    lines.append(
        f"_Source: {path} — {len(director_records)} Director record(s) of "
        f"{len(day_records)} logged on {day}._"
    )
    return "\n".join(lines) + "\n"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--day", help="YYYY-MM-DD UTC day to summarize (default: yesterday, UTC)")
    parser.add_argument("--path", help=f"decisions.jsonl path (default: ${dv.ENV_PATH} or {dv.DEFAULT_DECISIONS_PATH})")
    parser.add_argument("--out-dir", help=f"directory for the rendered digest (default: ${ENV_OUT_DIR} or {DEFAULT_OUT_DIR})")
    parser.add_argument("--actor", default=DEFAULT_ACTOR, help=f"actor whose decisions are summarized (default: {DEFAULT_ACTOR})")
    parser.add_argument("--no-write", action="store_true", help="print the digest only, write no file")
    parser.add_argument("--json", action="store_true", help="print a JSON result instead of the digest")
    parser.add_argument("--version", action="version", version=f"director_daily_summary {VERSION}")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    path = dv.resolve_path(args.path)
    try:
        day = resolve_day(args.day)
    except ValueError as exc:
        print(f"director-daily-summary: {exc}", file=sys.stderr)
        return 2

    try:
        records = load_records(path)
    except OSError as exc:
        print(f"director-daily-summary: cannot read {path}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    except InvalidLog as exc:
        for item in exc.errors:
            print(f"{path}:{item['line']}: {item['error']}", file=sys.stderr)
        print(f"director-daily-summary: refused, decisions log has {len(exc.errors)} invalid line(s)", file=sys.stderr)
        return 1

    markdown = render_summary(day, records, path, actor=args.actor)
    day_records = [record for record in records if record.get("date") == day]
    director_records = [record for record in day_records if is_director_record(record, args.actor)]

    out_file: Path | None = None
    write_error: OSError | None = None
    if not args.no_write:
        out_dir = Path(args.out_dir or os.environ.get(ENV_OUT_DIR) or DEFAULT_OUT_DIR)
        out_file = out_dir / f"daily_decisions_{day}.md"
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            out_file.write_text(markdown, encoding="utf-8")
        except OSError as exc:
            write_error = exc

    if args.json:
        print(
            json.dumps(
                {
                    "day": day,
                    "path": str(path),
                    "out_file": str(out_file) if (out_file and write_error is None) else None,
                    "director_records": len(director_records),
                    "total_records": len(day_records),
                    "markdown": markdown,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(markdown, end="")

    if write_error is not None:
        print(f"director-daily-summary: cannot write {out_file}: {write_error.strerror or write_error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
