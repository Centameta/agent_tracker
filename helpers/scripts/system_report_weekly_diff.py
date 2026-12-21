#!/usr/bin/env python3
"""Weekly pre-run script for cron job ``system-report-weekly`` (0 LLM tokens, 0 connector calls).

Runs ``system_report_collect.py --mode weekly-diff`` and prints the compact diff JSON that the
weekly agent turn reads (its stdout is injected into the agent prompt as ``Script Output``).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import system_report_collect as src  # noqa: E402


def main(argv=None) -> int:
    args = ["--mode", "weekly-diff"]
    if os.environ.get("SYSTEM_REPORT_WEEKLY_DAY"):
        args += ["--day", os.environ["SYSTEM_REPORT_WEEKLY_DAY"]]
    if os.environ.get("SYSTEM_REPORT_DRY_RUN") == "1":
        args.append("--dry-run")
    return src.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
