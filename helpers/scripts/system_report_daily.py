#!/usr/bin/env python3
"""Cron entry for the daily system report: collect locally, then publish report + delta to Drive.

Wraps ``system_report_collect.py --mode daily`` (0 LLM tokens) and, after the local report is
written, publishes ``Hermes/reports/daily-system/<day>-report.md`` and ``<day>-delta.md`` via
``report_delta.publish_report``. A Drive failure never loses the local report: the Markdown is
still printed for delivery with a one-line publish note.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import report_delta  # noqa: E402
import system_report_collect as src  # noqa: E402

ROUTINE = "daily-system"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Daily system report + Drive report/delta publish")
    ap.add_argument("--day", default=None, help="UTC day YYYY-MM-DD (default: last complete UTC day)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-publish", action="store_true", help="local collect only; skip Drive")
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    day = args.day or (now - timedelta(days=1)).strftime("%Y-%m-%d")

    snap = src.run_daily(day, reconcile=True, dry_run=args.dry_run, now=now)
    markdown = snap.get("_markdown", "")
    sys.stdout.write(markdown if markdown.endswith("\n") else markdown + "\n")

    if args.dry_run or args.no_publish:
        return 0

    report_path = src.daily_dir() / f"daily_system_{day}.md"
    try:
        res = report_delta.publish_report(ROUTINE, day, report_path.read_text(encoding="utf-8"))
        print(f"*Drive: report {res['report_url']} · delta {res['delta_url']} "
              f"(baseline {res.get('baseline') or 'none'})*")
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", "") or type(exc).__name__
        print(f"*Drive publish skipped: {code}: {str(exc)[:160]}*")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
