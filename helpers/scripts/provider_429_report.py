#!/usr/bin/env python3
"""Report HTTP 429 rate-limit occurrences per UTC hour and provider from errors.log.

Version: see ``__version__`` (``--version`` prints it).

Hermes writes one failed API attempt to up to three log records that share the
same session id and second:

    ERROR    agent.chat_completion_helpers: Streaming failed before delivery: Error code: 429 - ...
    openai.RateLimitError: Error code: 429 - ...            # traceback line, no timestamp
    WARNING  agent.conversation_loop: API call failed ... provider=<name> ... summary=HTTP 429: ...
    WARNING  agent.conversation_loop: Retrying API call ... provider=<name> ... error=Error code: 429 ...

Counting raw lines would therefore over-report by 2-3x. This script counts
events instead:

* ``API call failed`` records are canonical events, attributed to the
  ``provider=<name>`` field. Two providers failing in the same session+second
  (primary then fallback) are two events.
* ``Retrying API call`` records are skipped — they repeat the same attempt.
* ``Streaming failed before delivery`` records are skipped when the same
  session+second has an ``API call failed`` record, otherwise counted with
  provider ``unknown``.
* Any other timestamped 429 record (cron/tool errors) is counted with its
  ``provider=`` field if present, else ``unknown``.
* Only real 429 signatures match (``Error code: 429``, ``HTTP 429``,
  ``status=429``, ``429 Too Many Requests``, ``RateLimitError``); bare "429"
  digits inside timestamps (``16:06:34,429``) or session ids are ignored.

Examples:
  provider_429_report.py
  provider_429_report.py --include-rotated
  provider_429_report.py --log /path/to/errors.log --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

__version__ = "1.0.0"

DEFAULT_LOG = os.environ.get("PROVIDER_429_LOG", "/opt/data/logs/errors.log")

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}):(\d{2}):(\d{2})")
_SESSION_RE = re.compile(r"\[(local-[0-9a-f]+)\]")
_PROVIDER_RE = re.compile(r"\bprovider=([\w.-]+)")
_429_RE = re.compile(
    r"(?:Error code:\s*429\b"
    r"|HTTP\s+429\b"
    r"|\bstatus(?:_code)?[=:]\s*429\b"
    r"|\b429\s+Too\s+Many\s+Requests\b"
    r"|\bRateLimitError\b)",
    re.IGNORECASE,
)


def log_files(log_path: str | Path, include_rotated: bool = False) -> list[Path]:
    """Return the log file plus (optionally) its ``.1``, ``.2`` … rotations."""
    base = Path(log_path)
    files = [base]
    if include_rotated:
        rotated = []
        for candidate in base.parent.glob(base.name + ".*"):
            suffix = candidate.name[len(base.name) + 1 :]
            if suffix.isdigit():
                rotated.append((int(suffix), candidate))
        files.extend(path for _, path in sorted(rotated))
    return files


def parse_record(line: str, path: str | Path | None = None, lineno: int = 0) -> dict[str, Any] | None:
    """Parse one errors.log line into a 429 record, or None if it is not a 429."""
    m = _TS_RE.match(line)
    if not m:
        return None
    if not _429_RE.search(line):
        return None
    day, hh, mm, ss = m.groups()
    session = _SESSION_RE.search(line)
    provider = _PROVIDER_RE.search(line)
    if "API call failed" in line:
        kind = "api"
    elif "Retrying API call" in line:
        kind = "retry"
    elif "Streaming failed before delivery" in line:
        kind = "stream"
    else:
        kind = "other"
    return {
        "ts": f"{day} {hh}:{mm}:{ss}",
        "hour": f"{day} {hh}:00",
        "session": session.group(1) if session else None,
        "provider": provider.group(1) if provider else None,
        "kind": kind,
        "path": str(path) if path is not None else "",
        "lineno": lineno,
    }


def collect_events(log_paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    """Read the given log files and return deduplicated 429 events."""
    records: list[dict[str, Any]] = []
    for path in log_paths:
        p = Path(path)
        if not p.is_file():
            continue
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, line in enumerate(fh, 1):
                rec = parse_record(line, p, lineno)
                if rec is not None:
                    records.append(rec)

    api_keys = {
        (rec["session"], rec["ts"])
        for rec in records
        if rec["kind"] == "api" and rec["session"] is not None
    }

    events: list[dict[str, Any]] = []
    for rec in records:
        if rec["kind"] == "retry":
            continue
        if rec["kind"] == "stream" and (rec["session"], rec["ts"]) in api_keys:
            continue
        events.append(
            {
                "ts": rec["ts"],
                "hour": rec["hour"],
                "provider": rec["provider"] or "unknown",
                "kind": rec["kind"],
                "session": rec["session"],
            }
        )
    return events


def summarize(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate events into per-hour/per-provider and per-provider counts."""
    per_hour_provider: Counter[tuple[str, str]] = Counter()
    per_provider: Counter[str] = Counter()
    hours: set[str] = set()
    total = 0
    for ev in events:
        per_hour_provider[(ev["hour"], ev["provider"])] += 1
        per_provider[ev["provider"]] += 1
        hours.add(ev["hour"])
        total += 1
    rows = [
        {"hour": hour, "provider": provider, "count": count}
        for (hour, provider), count in sorted(per_hour_provider.items())
    ]
    ordered_hours = sorted(hours)
    return {
        "total": total,
        "window": {
            "first_hour": ordered_hours[0] if ordered_hours else None,
            "last_hour": ordered_hours[-1] if ordered_hours else None,
        },
        "by_hour_provider": rows,
        "by_provider": dict(sorted(per_provider.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def render_markdown(summary: dict[str, Any], logs: Iterable[str | Path]) -> str:
    """Render the summary as a Markdown report."""
    out: list[str] = ["# Provider 429 report", ""]
    out.append("- logs: " + ", ".join(str(p) for p in logs))
    out.append(f"- 429 events: {summary['total']}")
    window = summary.get("window") or {}
    if window.get("first_hour"):
        out.append(f"- window (UTC): {window['first_hour']} .. {window['last_hour']}")
    out.append("")
    if not summary["by_hour_provider"]:
        out.append("No 429 events found.")
        return "\n".join(out) + "\n"

    out.append("## Per hour and provider")
    out.append("")
    out.append("| Hour (UTC) | Provider | 429s |")
    out.append("|---|---|---|")
    for row in summary["by_hour_provider"]:
        out.append(f"| {row['hour']} | {row['provider']} | {row['count']} |")
    out.append("")
    out.append("## Totals by provider")
    out.append("")
    out.append("| Provider | 429s |")
    out.append("|---|---|")
    for provider, count in summary["by_provider"].items():
        out.append(f"| {provider} | {count} |")
    return "\n".join(out) + "\n"


def build_report(log_path: str | Path, include_rotated: bool = False) -> dict[str, Any]:
    """Collect, aggregate and package a report for the given log path."""
    files = log_files(log_path, include_rotated=include_rotated)
    events = collect_events(files)
    summary = summarize(events)
    return {
        "version": __version__,
        "logs": [str(p) for p in files if p.is_file()],
        "total": summary["total"],
        "window": summary["window"],
        "by_hour_provider": summary["by_hour_provider"],
        "by_provider": summary["by_provider"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report 429 rate-limit occurrences per UTC hour and provider from errors.log.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--log", default=DEFAULT_LOG, help=f"errors.log path (default: {DEFAULT_LOG})")
    parser.add_argument(
        "--include-rotated",
        action="store_true",
        help="also read rotated siblings (<log>.1, <log>.2, ...)",
    )
    parser.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    log_path = Path(args.log)
    if not log_path.is_file():
        print(f"error: log file not found: {log_path}", file=sys.stderr)
        return 2

    report = build_report(log_path, include_rotated=args.include_rotated)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        summary = {
            "total": report["total"],
            "window": report["window"],
            "by_hour_provider": report["by_hour_provider"],
            "by_provider": report["by_provider"],
        }
        sys.stdout.write(render_markdown(summary, report["logs"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
