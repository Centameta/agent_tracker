#!/usr/bin/env python3
"""Summarize Hermes agent usage/token consumption from state.db.

Flags runaway sessions (huge repeated prompt replay) and gives per-session and
per-model totals without reading raw logs.

Examples:
  agent_usage_report.py
  agent_usage_report.py --days 3 --top 15
  agent_usage_report.py --json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sqlite3
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "state.db"


def fmt_int(n) -> str:
    try:
        return f"{int(n or 0):,}"
    except (TypeError, ValueError):
        return "0"


def fmt_ts(ts) -> str:
    if not ts:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(float(ts), datetime.UTC).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "-"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--days", type=float, default=0, help="only rows seen in the last N days (0 = all)")
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--json", action="store_true")
    args = p.parse_args()

    db = Path(args.db)
    if not db.is_file():
        raise SystemExit(f"error: database not found: {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    cutoff = None
    if args.days > 0:
        cutoff = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=args.days)).timestamp()

    where = "where u.last_seen >= ?" if cutoff else ""
    params = [cutoff] if cutoff else []

    by_session = [dict(r) for r in conn.execute(f"""
        select u.session_id,
               coalesce(s.title, '') as title,
               group_concat(distinct u.model) as models,
               sum(u.api_call_count) as api_calls,
               sum(u.input_tokens) as input_tokens,
               sum(u.output_tokens) as output_tokens,
               sum(u.cache_read_tokens) as cache_read_tokens,
               sum(u.reasoning_tokens) as reasoning_tokens,
               sum(coalesce(u.estimated_cost_usd, 0)) as est_cost,
               min(u.first_seen) as first_seen,
               max(u.last_seen) as last_seen
        from session_model_usage u
        left join sessions s on s.id = u.session_id
        {where}
        group by u.session_id
        order by input_tokens desc
        limit ?
    """, params + [args.top])]

    totals_row = dict(conn.execute(f"""
        select sum(u.api_call_count) as api_calls,
               sum(u.input_tokens) as input_tokens,
               sum(u.output_tokens) as output_tokens,
               sum(u.cache_read_tokens) as cache_read_tokens,
               sum(u.reasoning_tokens) as reasoning_tokens,
               sum(coalesce(u.estimated_cost_usd, 0)) as est_cost,
               count(distinct u.session_id) as sessions
        from session_model_usage u
        {where}
    """, params).fetchone() or {})

    by_model = [dict(r) for r in conn.execute(f"""
        select u.model, sum(u.api_call_count) as api_calls,
               sum(u.input_tokens) as input_tokens,
               sum(u.output_tokens) as output_tokens
        from session_model_usage u
        {where}
        group by u.model order by input_tokens desc
    """, params)]

    if args.json:
        print(json.dumps({"totals": totals_row, "by_session": by_session, "by_model": by_model},
                         indent=2, default=str))
        return 0

    print("# Agent Usage Report")
    if cutoff:
        print(f"- window: last {args.days:g} day(s)")
    print(f"- sessions: {fmt_int(totals_row.get('sessions'))}")
    print(f"- API calls: {fmt_int(totals_row.get('api_calls'))}")
    print(f"- input tokens: {fmt_int(totals_row.get('input_tokens'))}")
    print(f"- output tokens: {fmt_int(totals_row.get('output_tokens'))}")
    print(f"- cache read tokens: {fmt_int(totals_row.get('cache_read_tokens'))}")
    print(f"- reasoning tokens: {fmt_int(totals_row.get('reasoning_tokens'))}")
    print(f"- estimated cost (usd): {totals_row.get('est_cost') or 0}")
    print()
    print(f"## Top {args.top} sessions by input tokens")
    print("| Session | Title | Calls | Input | Output | Last seen |")
    print("|---|---|---|---|---|---|")
    for r in by_session:
        title = (r.get("title") or "").replace("|", "/")[:48]
        print(f"| `{r['session_id'][:16]}…` | {title} | {fmt_int(r['api_calls'])} | "
              f"{fmt_int(r['input_tokens'])} | {fmt_int(r['output_tokens'])} | {fmt_ts(r['last_seen'])} |")
    print()
    print("## By model")
    print("| Model | Calls | Input | Output |")
    print("|---|---|---|---|")
    for r in by_model:
        print(f"| `{r.get('model') or '-'}` | {fmt_int(r['api_calls'])} | "
              f"{fmt_int(r['input_tokens'])} | {fmt_int(r['output_tokens'])} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
