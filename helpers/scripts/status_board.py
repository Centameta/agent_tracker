#!/usr/bin/env python3
"""Deterministic 4-slot status board for the cron/inbox routines (v1, local-only).

Renders one Markdown block that the Kanban inbox / board-triage routines return as
their final response:

    [🟦 CRON]  [🟦 GDrive]  [🟦 BOARD]  [🟨 GIT]  ·  2026-12-22 00:11 UTC
    🟨 GIT  TREE · agent_tracker (7) · r#1
      ?? helpers/config/schedules.md.bak.2026-12-21
      ?? helpers/scripts/drive_common.py.bak.2026-12-21
      ...

* Layer 0 (always): the fixed 4-slot row, colours = worst state per slot
  (RED > YELLOW > GREEN > BLUE), UTC timestamp.
* Layer 1: one short line per lit/changed item (no ``▸`` marker). Nothing when
  all four slots are 🟦.
* Layer 2: inline indented lines (two spaces) under each 🟥/🟨 item — the actual
  files, card ids, error codes/URLs. Cap 10 lines; overflow is written to
  /opt/data/state/status_board_detail_<slot>_<subtype>.txt and summarised as
  ``... +N more (full list: <path>)``. No ``<details>`` markup, no clicking.

Zero network calls: reads local SQLite/JSON/git only (no Drive, no GitHub API).
State: /opt/data/state/status_board_state.json  (snapshot + error fingerprints)
       /opt/data/state/status_board_events.jsonl (append-only render ledger)

Subcommands / flags
  status_board.py                      render, update state, print Markdown
  status_board.py --details            deprecated no-op (Layer 2 is always inline)
  status_board.py --json               machine-readable snapshot instead
  status_board.py --now ISO            freeze *now* (tests)
  status_board.py --state P --events P override state/ledger paths (tests)
  status_board.py --fixture NAME       render a synthetic fixture (quiet|quota|mixed)
  status_board.py --no-state           render without reading/writing state
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

STATE_PATH = Path(os.environ.get("STATUS_BOARD_STATE", "/opt/data/state/status_board_state.json"))
EVENTS_PATH = Path(os.environ.get("STATUS_BOARD_EVENTS", "/opt/data/state/status_board_events.jsonl"))

KANBAN_DB = Path(os.environ.get("STATUS_BOARD_KANBAN_DB", "/opt/data/kanban.db"))
EXECUTIONS_DB = Path(os.environ.get("STATUS_BOARD_EXECUTIONS_DB", "/opt/data/cron/executions.db"))
JOBS_JSON = Path(os.environ.get("STATUS_BOARD_JOBS_JSON", "/opt/data/cron/jobs.json"))
STATE_DIR = Path(os.environ.get("STATUS_BOARD_STATE_DIR", "/opt/data/state"))
LEDGER_DB = Path(os.environ.get("STATUS_BOARD_LEDGER_DB", str(STATE_DIR / "connector_ledger.db")))
WORKSPACE = Path(os.environ.get("STATUS_BOARD_WORKSPACE", "/workspace"))

SLOTS = ("CRON", "GDrive", "BOARD", "GIT")
COLORS = {"blue": "🟦", "green": "🟩", "yellow": "🟨", "red": "🟥"}
RANK = {"blue": 0, "green": 1, "yellow": 2, "red": 3}
REPOS = ("agent_tracker", "nixy-edge", "centameta.com", "labwired")
AGE_BUCKETS = (24, 48, 72)
# a job whose scheduler-declared next_run_at is this far in the past, with no
# execution since, counts as a missed tick.
MISSED_GRACE_S = 900

# lock files that stay on disk after a clean release (flock) — only a live,
# over-age holder counts as a stale lock.
_FLOCK_LOCKS = ("pull-drive.lock", "inbox-precheck.lock", "preflight-publish.lock", "rotate-logs.lock")


# --------------------------------------------------------------------------- state


def _fresh_state() -> dict[str, Any]:
    return {
        "version": 1,
        "last_ts": None,
        "last_day": None,
        "slots": {},
        "counts": {},
        "oldest_ready_bucket": 0,
        "oldest_ready_age_s": None,
        "errors": {},
        "next_rid": 1,
        "last_tick_ts": None,
        "repos": {},
    }


def _load_state(path: Optional[Path]) -> dict[str, Any]:
    if path is None:
        return _fresh_state()
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        st = _fresh_state()
        if isinstance(data, dict):
            st.update(data)
        return st
    except (OSError, ValueError):
        return _fresh_state()


def _save_state(path: Optional[Path], state: dict[str, Any]) -> None:
    if path is None:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def _append_event(path: Optional[Path], event: dict[str, Any]) -> None:
    if path is None:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True, ensure_ascii=False) + "\n")


# --------------------------------------------------------------------------- inputs


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def gather_quota(now: datetime) -> dict[str, Any]:
    """Google Drive (googledrive connector) state from the local quota ledger."""
    out: dict[str, Any] = {"calls_today": 0, "daily_limit": 1000, "circuit_open": False,
                           "open_until_utc": None, "warn_threshold": 700,
                           "soft_stop_threshold": 850, "errors_today": []}
    try:
        import quota_guard  # local module, same directory
        st = quota_guard.get_status("googledrive", now=now)
        out["calls_today"] = int(st.get("calls_today") or 0)
        out["daily_limit"] = int(st.get("daily_limit") or 1000)
        out["warn_threshold"] = int(st.get("warn_threshold") or 700)
        out["soft_stop_threshold"] = int(st.get("soft_stop_threshold") or 850)
        out["circuit_open"] = bool(st.get("circuit_open"))
        out["open_until_utc"] = (st.get("circuit") or {}).get("open_until_utc")
    except Exception:
        pass
    try:
        import sqlite3
        db = quota_guard.ledger_db_path() if "quota_guard" in sys.modules else None
        if db and Path(db).exists():
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
            day = now.strftime("%Y-%m-%d")
            rows = con.execute(
                "select coalesce(error_code,'ERR'), count(*) from calls "
                "where utc_day=? and connector='googledrive' and status not like 'SKIPPED%' "
                "and status != 'OK' group by 1 order by 2 desc", (day,)).fetchall()
            con.close()
            out["errors_today"] = [(str(r[0] or "ERR"), int(r[1])) for r in rows]
    except Exception:
        pass
    return out


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def gather_cron(now: datetime, state_dir: Optional[Path] = None) -> dict[str, Any]:
    """Scheduler liveness: failed fires in 24h, missed ticks, stale locks."""
    out: dict[str, Any] = {"failed_24h": {}, "fail_info": {}, "job_names": {}, "missed": [], "stale_locks": []}
    sdir = Path(state_dir or STATE_DIR)
    # --- failed / missed fires + per-job cadence from executions.db
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{EXECUTIONS_DB}?mode=ro", uri=True, timeout=3)
        jobs_all = {str(r[0]) for r in con.execute("select distinct job_id from executions")}
        for job_id in jobs_all:
            streak = 0
            for status in (r[0] for r in con.execute(
                    "select status from executions where job_id=? and status in "
                    "('completed','failed','missed') order by claimed_at desc limit 20", (job_id,))):
                if status in ("failed", "missed"):
                    streak += 1
                else:
                    break
            if streak:
                out["failed_24h"][job_id] = streak
                row = con.execute(
                    "select claimed_at, coalesce(error,'') from executions where job_id=? "
                    "and status in ('failed','missed') order by claimed_at desc limit 1",
                    (job_id,)).fetchone()
                err = ""
                if row and row[1]:
                    err_lines = [ln.strip() for ln in str(row[1]).splitlines() if ln.strip()]
                    err = err_lines[0][:160] if err_lines else ""
                last_dt = _parse_dt(row[0]) if row and row[0] else None
                out["fail_info"][job_id] = {
                    "last_ts": _iso(last_dt) if last_dt else None,
                    "error": err,
                }
        # cadence check on enabled jobs
        try:
            jobs = json.loads(JOBS_JSON.read_text(encoding="utf-8")).get("jobs", [])
        except Exception:
            jobs = []
        out["job_names"] = {str(j.get("id")): str(j.get("name") or "") for j in jobs if isinstance(j, dict)}
        enabled = {j["id"]: j for j in jobs if j.get("enabled", True) and not j.get("paused_at")}
        for job_id, job in enabled.items():
            last_any = con.execute(
                "select max(claimed_at) from executions where job_id=?", (job_id,)).fetchone()[0]
            last_dt = _parse_dt(last_any) if last_any else None
            # Preferred check: the scheduler's own next_run_at. A median of past
            # execution gaps lies for a schedule that just changed (e.g. 2-hourly
            # -> daily), flagging a healthy daily job as missed all day.
            due_dt = _parse_dt(job.get("next_run_at"))
            if due_dt is not None:
                overdue = (now - due_dt).total_seconds()
                if overdue > MISSED_GRACE_S and (last_dt is None or last_dt < due_dt):
                    out["missed"].append({"job_id": str(job_id),
                                          "last": _iso(last_dt) if last_dt else None,
                                          "due": _iso(due_dt), "overdue_s": int(overdue)})
                continue
        for job_id, job in enabled.items():
            if _parse_dt(job.get("next_run_at")) is not None:
                continue
            rows = [r[0] for r in con.execute(
                "select claimed_at from executions where job_id=? and status='completed' "
                "order by claimed_at desc limit 6", (job_id,))]
            stamps = sorted(d for d in (_parse_dt(r) for r in rows) if d)
            if len(stamps) < 3:
                continue
            gaps = sorted((b - a).total_seconds() for a, b in zip(stamps, stamps[1:]))
            interval = gaps[len(gaps) // 2]
            if interval < 60:
                continue
            last_any = con.execute(
                "select max(claimed_at) from executions where job_id=?", (job_id,)).fetchone()[0]
            last_dt = _parse_dt(last_any) or stamps[-1]
            if (now - last_dt).total_seconds() > 2 * interval + 600:
                out["missed"].append({"job_id": str(job_id), "last": _iso(last_dt),
                                      "interval_s": int(interval)})
        con.close()
    except Exception:
        pass
    # --- stale locks (read-only probes; never acquires a lock)
    run_lock = sdir / "drive-inbox-run.lock"
    try:
        if run_lock.exists():
            age = now.timestamp() - run_lock.stat().st_mtime
            if age > 1200:
                out["stale_locks"].append(f"drive-inbox-run.lock ({int(age // 60)}m)")
    except OSError:
        pass
    for name in _FLOCK_LOCKS:
        p = sdir / name
        try:
            if not p.exists():
                continue
            age = now.timestamp() - p.stat().st_mtime
            if age <= 25 * 60:
                continue
            first = p.read_text(encoding="utf-8", errors="ignore").split()[:1]
            if first and first[0].isdigit() and _pid_alive(int(first[0])):
                out["stale_locks"].append(f"{name} (pid {first[0]}, {int(age // 60)}m)")
        except OSError:
            continue
    return out


def gather_board(now: datetime, prev_ts: Optional[datetime]) -> dict[str, Any]:
    """Kanban board counts, aging and count deltas since the previous snapshot."""
    out: dict[str, Any] = {"counts": {}, "blocked": 0, "ready": 0, "oldest_ready_age_s": None,
                           "ready_oldest": [], "blocked_list": [],
                           "delta": {"created": 0, "closed": 0, "promoted": 0, "scheduled": 0}}
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{KANBAN_DB}?mode=ro", uri=True, timeout=3)
        for status, n in con.execute("select status, count(*) from tasks group by 1"):
            out["counts"][str(status)] = int(n)
        out["blocked"] = out["counts"].get("blocked", 0)
        out["ready"] = out["counts"].get("ready", 0)
        row = con.execute("select min(created_at) from tasks where status='ready'").fetchone()
        if row and row[0]:
            out["oldest_ready_age_s"] = max(0, int(now.timestamp() - int(row[0])))
        out["ready_oldest"] = [
            {"id": str(r[0]), "title": str(r[1] or ""),
             "age_s": max(0, int(now.timestamp() - int(r[2])))}
            for r in con.execute("select id, title, created_at from tasks where status='ready' "
                                 "order by created_at asc limit 10")]
        out["blocked_list"] = [
            {"id": str(r[0]), "title": str(r[1] or ""), "block_kind": str(r[2] or "")}
            for r in con.execute("select id, title, block_kind from tasks where status='blocked' "
                                 "order by created_at asc limit 10")]
        if prev_ts is not None:
            since = int(prev_ts.timestamp())
            kinds = {"created": "created", "closed": "completed",
                     "promoted": "promoted", "scheduled": "scheduled"}
            for key, kind in kinds.items():
                n = con.execute("select count(*) from task_events where kind=? and created_at > ?",
                                (kind, since)).fetchone()[0]
                out["delta"][key] = int(n)
        con.close()
    except Exception:
        pass
    return out


def gather_git(now: datetime) -> dict[str, Any]:
    """Local git state of the 4 fixed repos (no fetch, no GitHub API)."""
    out: dict[str, Any] = {"repos": []}
    for name in REPOS:
        path = WORKSPACE / name
        info: dict[str, Any] = {"name": name, "present": path.is_dir(), "branch": None,
                                "head": None, "dirty": 0, "ahead": 0, "behind": 0,
                                "entries": [], "ahead_log": [], "behind_log": []}
        if not info["present"]:
            out["repos"].append(info)
            continue
        try:
            st = subprocess.run(["git", "-C", str(path), "status", "--porcelain"],
                                capture_output=True, text=True, timeout=10)
            info["entries"] = [ln.rstrip() for ln in st.stdout.splitlines() if ln.strip()]
            info["dirty"] = len(info["entries"])
            br = subprocess.run(["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
                                capture_output=True, text=True, timeout=10)
            info["branch"] = (br.stdout.strip() or None)
            hd = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
                                capture_output=True, text=True, timeout=10)
            info["head"] = (hd.stdout.strip() or None)
            if info["branch"] == "main":
                cnt = subprocess.run(
                    ["git", "-C", str(path), "rev-list", "--left-right", "--count",
                     "HEAD...origin/main"], capture_output=True, text=True, timeout=10)
                parts = (cnt.stdout.strip().split() or [])[:2]
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    info["ahead"], info["behind"] = int(parts[0]), int(parts[1])
                if info["behind"]:
                    lg = subprocess.run(
                        ["git", "-C", str(path), "log", "--oneline", "-n", "10", "HEAD..origin/main"],
                        capture_output=True, text=True, timeout=10)
                    info["behind_log"] = [ln.strip() for ln in lg.stdout.splitlines() if ln.strip()]
                if info["ahead"]:
                    lg = subprocess.run(
                        ["git", "-C", str(path), "log", "--oneline", "-n", "10", "origin/main..HEAD"],
                        capture_output=True, text=True, timeout=10)
                    info["ahead_log"] = [ln.strip() for ln in lg.stdout.splitlines() if ln.strip()]
        except Exception:
            pass
        out["repos"].append(info)
    return out


# --------------------------------------------------------------------------- items


def _item(color: str, slot: str, subtype: str, value: str, fp: Optional[str] = None,
          detail: str = "", lines: Optional[list[str]] = None) -> dict[str, Any]:
    return {"color": color, "slot": slot, "subtype": subtype, "value": value,
            "fp": fp, "detail": detail, "lines": list(lines or [])}


def evaluate(now: datetime, quota: dict[str, Any], cron: dict[str, Any],
             board: dict[str, Any], git: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Turn raw inputs + prior state into (items, slot colours, notes for state)."""
    items: list[dict[str, Any]] = []
    today = now.strftime("%Y-%m-%d")
    first_tick_today = state.get("last_day") != today

    # ---- GDrive
    if quota.get("circuit_open"):
        until = _parse_dt(quota.get("open_until_utc"))
        mins = max(0, int((until - now).total_seconds() // 60)) if until else None
        value = f"{quota.get('calls_today', 0)}/{quota.get('daily_limit', 1000)}"
        if mins is not None:
            value += f" · reset 00:00Z (~{mins // 60}h{mins % 60:02d}m)" if mins >= 60 else f" · reset 00:00Z (~{mins}m)"
        items.append(_item("red", "GDrive", "QUOTA", value, fp="GDrive:QUOTA:DAILY_LIMIT_REACHED",
                           detail="google drive daily quota exhausted; billing: https://portal.nousresearch.com/billing",
                           lines=["code=DAILY_LIMIT_REACHED · billing https://portal.nousresearch.com/billing"]))
    else:
        subs = {"DAILY_LIMIT_REACHED": ("QUOTA", "red"), "CONNECTION_REQUIRED": ("OAUTH", "red"),
                "PROVIDER_ERROR": ("EDIT", "red")}
        seen_errs = set()
        for code, n in quota.get("errors_today") or []:
            sub, col = subs.get(code, ("ERROR", "red"))
            if code in seen_errs:
                continue
            seen_errs.add(code)
            items.append(_item(col, "GDrive", sub, f"{code} ×{n}" if n > 1 else code,
                               fp=f"GDrive:{sub}:{code}", detail=f"googledrive error {code} ×{n} today",
                               lines=[f"code={code} ×{n} · ledger {LEDGER_DB}"]))
        limit = quota.get("daily_limit") or 1000
        calls = quota.get("calls_today") or 0
        if not seen_errs and calls >= (quota.get("soft_stop_threshold") or 850):
            items.append(_item("yellow", "GDrive", "QUOTA", f"{calls}/{limit} · soft-stop",
                               fp="GDrive:QUOTA:SOFT_STOP", detail="low-priority Drive sync shed",
                               lines=[f"used {calls}/{limit} · ledger {LEDGER_DB}"]))
        elif not seen_errs and calls >= (quota.get("warn_threshold") or 700):
            items.append(_item("yellow", "GDrive", "QUOTA", f"{calls}/{limit} · warn",
                               fp="GDrive:QUOTA:WARN", detail="Drive quota above 70%",
                               lines=[f"used {calls}/{limit} · ledger {LEDGER_DB}"]))

    # ---- CRON
    for job_id, n in sorted((cron.get("failed_24h") or {}).items()):
        info = (cron.get("fail_info") or {}).get(job_id) or {}
        name = (cron.get("job_names") or {}).get(job_id) or ""
        fail_lines = [f"job={name or job_id} · last={info.get('last_ts') or '?'} · {n} consecutive"]
        fail_lines.append(f"last error: {info.get('error') or '(none recorded)'}")
        items.append(_item("red", "CRON", "FAIL", f"{job_id} ×{n}", fp=f"CRON:FAIL:{job_id}",
                           detail=f"failed cron fires in last 24h for {job_id}", lines=fail_lines))
    for lock in cron.get("stale_locks") or []:
        lock_name = str(lock).split(" ")[0]
        items.append(_item("red", "CRON", "LOCK", lock, fp=f"CRON:LOCK:{lock}",
                           detail="stale run lock",
                           lines=[f"path={STATE_DIR / lock_name} · {lock}"]))
    for m in cron.get("missed") or []:
        if m.get("due"):
            overdue_m = int((m.get("overdue_s") or 0) // 60)
            detail = f"due {m['due']} · overdue {overdue_m}m"
            miss_lines = [f"last={(m.get('last') or 'never')} · due={m['due']} · overdue {overdue_m}m"]
        else:
            detail = f"expected every {m['interval_s']}s"
            miss_lines = [f"last={m['last']} · expected every {m['interval_s']}s"]
        items.append(_item("yellow", "CRON", "MISSED",
                           f"{m['job_id']} · last {m.get('last') or 'never'}",
                           fp=f"CRON:MISSED:{m['job_id']}", detail=detail, lines=miss_lines))

    # ---- BOARD
    if board.get("blocked"):
        blk_lines = [f"{b['id']} · {(b.get('title') or '')[:70]}" for b in (board.get("blocked_list") or [])]
        blk_lines.append("fix: hermes kanban show <id> / unblock <id>")
        items.append(_item("yellow", "BOARD", "BLOCK", f"{board['blocked']} blocked", fp="BOARD:BLOCK",
                           detail="blocked cards need a decision: hermes kanban list --status blocked",
                           lines=blk_lines))
    age_s = board.get("oldest_ready_age_s")
    bucket = 0
    if age_s:
        for b in AGE_BUCKETS:
            if age_s >= b * 3600:
                bucket = b
    if bucket:
        prev_bucket = int(state.get("oldest_ready_bucket") or 0)
        if bucket != prev_bucket or first_tick_today:
            hours = (age_s or 0) / 3600.0
            age_lines = [f"{r['id']} {r['age_s'] / 3600.0:.1f}h · {(r.get('title') or '')[:70]}"
                         for r in (board.get("ready_oldest") or [])[:5]]
            age_lines.append("fix: hermes kanban assign <id> default")
            items.append(_item("yellow", "BOARD", "AGE",
                               f"{board.get('ready', 0)} idle · {bucket}h+ (~{hours:.1f}h)",
                               fp=None, detail="unassigned/idle ready backlog age", lines=age_lines))
    delta = board.get("delta") or {}
    parts = []
    if delta.get("created"):
        parts.append(f"+{delta['created']} created")
    if delta.get("closed"):
        parts.append(f"-{delta['closed']} closed")
    if delta.get("promoted"):
        parts.append(f"+{delta['promoted']} promoted")
    if delta.get("scheduled"):
        parts.append(f"+{delta['scheduled']} sched")
    if parts:
        prev_ready = (state.get("counts") or {}).get("ready")
        if prev_ready is not None and prev_ready != board.get("ready"):
            parts.append(f"ready {prev_ready}→{board.get('ready')}")
        items.append(_item("green", "BOARD", "DELTA", " · ".join(parts), fp="BOARD:DELTA"))

    # ---- GIT
    dirty = [r for r in git.get("repos", []) if r.get("present") and r.get("dirty")]
    if dirty:
        value = " · ".join(f"{r['name']} ({r['dirty']})" for r in dirty)
        multi = len(dirty) > 1
        tree_lines: list[str] = []
        for r in dirty:
            prefix = f"{r['name']} " if multi else ""
            tree_lines += [f"{prefix}{e}" for e in (r.get("entries") or [])]
        items.append(_item("yellow", "GIT", "TREE", value, fp="GIT:TREE",
                           detail="dirty working tree: " + ", ".join(r["name"] for r in dirty),
                           lines=tree_lines))
    for r in git.get("repos", []):
        if not r.get("present") or r.get("branch") != "main":
            continue
        if r.get("behind"):
            sync_lines = [f"{ln}" for ln in (r.get("behind_log") or [])]
            items.append(_item("yellow", "GIT", "SYNC", f"{r['name']} behind {r['behind']}",
                               fp=f"GIT:SYNC:{r['name']}", detail=f"{r['name']} main is behind origin/main",
                               lines=sync_lines))
        elif r.get("ahead"):
            sync_lines = [f"{ln}" for ln in (r.get("ahead_log") or [])]
            items.append(_item("yellow", "GIT", "SYNC", f"{r['name']} ahead {r['ahead']}",
                               fp=f"GIT:SYNC:{r['name']}", detail=f"{r['name']} main has unpushed commits",
                               lines=sync_lines))

    # ---- dedup / recovery
    errors = dict(state.get("errors") or {})
    next_rid = int(state.get("next_rid") or 1)
    current_fps = set()
    for it in items:
        fp = it.get("fp")
        if not fp or it["color"] == "green":
            continue
        current_fps.add(fp)
        rec = errors.get(fp)
        if rec is None:
            rec = {"rid": f"r#{next_rid}", "first_seen": _iso(now), "last_seen": _iso(now),
                   "count": 0, "slot": it["slot"], "subtype": it["subtype"]}
            next_rid += 1
        rec["last_seen"] = _iso(now)
        rec["count"] = int(rec.get("count") or 0) + 1
        errors[fp] = rec
        it["rid"] = rec["rid"]
    # recoveries: fingerprints that cleared since the last render
    for fp, rec in list(errors.items()):
        if fp in current_fps:
            continue
        first = _parse_dt(rec.get("first_seen")) or now
        down_min = max(0, int((now - first).total_seconds() // 60))
        down = f"{down_min // 60}h{down_min % 60:02d}m" if down_min >= 60 else f"{down_min}m"
        items.append(_item("green", str(rec.get("slot") or "CRON"), "RECOVER",
                           f"down {down} · {int(rec.get('count') or 1)} tick",
                           detail=f"{rec.get('rid')} cleared"))
        errors.pop(fp, None)

    # ---- slot colours
    slot_colors = {s: "blue" for s in SLOTS}
    for it in items:
        s = it["slot"]
        if RANK[it["color"]] > RANK[slot_colors[s]]:
            slot_colors[s] = it["color"]

    items.sort(key=lambda it: (-RANK[it["color"]], SLOTS.index(it["slot"]), it["subtype"]))

    new_state = {
        "version": 1,
        "last_ts": _iso(now),
        "last_day": today,
        "slots": slot_colors,
        "counts": board.get("counts") or {},
        "oldest_ready_bucket": bucket,
        "oldest_ready_age_s": age_s,
        "errors": errors,
        "next_rid": next_rid,
        "last_tick_ts": _iso(now),
        "repos": {r["name"]: {"head": r.get("head"), "dirty": r.get("dirty"),
                              "ahead": r.get("ahead"), "behind": r.get("behind")}
                  for r in git.get("repos", [])},
    }
    return {"items": items, "slot_colors": slot_colors, "state": new_state,
            "counts": board.get("counts") or {}}


# --------------------------------------------------------------------------- render


MAX_INLINE = 10


def _detail_path(detail_dir: Optional[Path], it: dict[str, Any]) -> Optional[Path]:
    if detail_dir is None:
        return None
    return Path(detail_dir) / f"status_board_detail_{it['slot'].lower()}_{it['subtype'].lower()}.txt"


def render(now: datetime, slots: dict[str, str], items: list[dict[str, Any]],
           detail_dir: Optional[Path] = None) -> str:
    """Render the board: Layer 0 row + one line per lit item + inline Layer 2 lines.

    No ``▸`` marker and no ``<details>`` markup: inline detail lines are indented
    two spaces under each 🟥/🟨 item (cap MAX_INLINE, overflow written to a file).
    A quiet tick (all slots 🟦) is the Layer-0 row only.
    """
    row = "  ".join(f"[{COLORS[slots[s]]} {s}]" for s in SLOTS)
    lines = [f"{row}  ·  {now.strftime('%Y-%m-%d %H:%M')} UTC"]
    for it in items:
        suffix = f" · {it['rid']}" if it.get("rid") else ""
        lines.append(f"{COLORS[it['color']]} {it['slot']}  {it['subtype']} · {it['value']}{suffix}")
        extra = it.get("lines") or []
        if it["color"] not in ("red", "yellow") or not extra:
            continue
        for ln in extra[:MAX_INLINE]:
            lines.append(f"  {ln}")
        if len(extra) > MAX_INLINE:
            rest = len(extra) - MAX_INLINE
            path = _detail_path(detail_dir, it)
            note = f"full list: {path}" if path is not None else "full list omitted"
            if path is not None:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("\n".join(extra) + "\n", encoding="utf-8")
                except OSError:
                    note = "full list write failed"
            lines.append(f"  ... +{rest} more ({note})")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- fixtures


def _fixture(name: str, now: datetime) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Synthetic inputs + prior state for local smoke tests (no disk reads)."""
    base_quota = {"calls_today": 0, "daily_limit": 1000, "circuit_open": False, "open_until_utc": None,
                  "warn_threshold": 700, "soft_stop_threshold": 850, "errors_today": []}
    base_cron = {"failed_24h": {}, "fail_info": {}, "job_names": {}, "missed": [], "stale_locks": []}
    clean_git = {"repos": [{"name": n, "present": True, "branch": "main", "head": "abc1234",
                            "dirty": 0, "ahead": 0, "behind": 0, "entries": [],
                            "ahead_log": [], "behind_log": []} for n in REPOS]}
    if name == "quiet":
        board = {"counts": {"done": 65, "ready": 0, "scheduled": 1}, "blocked": 0, "ready": 0,
                 "oldest_ready_age_s": None, "ready_oldest": [], "blocked_list": [],
                 "delta": {"created": 0, "closed": 0, "promoted": 0, "scheduled": 0}}
        return base_quota, base_cron, board, clean_git, _fresh_state()
    if name == "quota":
        quota = dict(base_quota, calls_today=1000, circuit_open=True,
                     open_until_utc="2026-12-22T00:02:00Z", errors_today=[("DAILY_LIMIT_REACHED", 1)])
        board = {"counts": {"done": 65, "ready": 0}, "blocked": 0, "ready": 0,
                 "oldest_ready_age_s": None, "ready_oldest": [], "blocked_list": [],
                 "delta": {"created": 0, "closed": 0, "promoted": 0, "scheduled": 0}}
        return quota, base_cron, board, clean_git, _fresh_state()
    # mixed ingest/triage
    quota = dict(base_quota, calls_today=41, errors_today=[("CONNECTION_REQUIRED", 1), ("PROVIDER_ERROR", 2)])
    board = {"counts": {"done": 41, "ready": 17, "running": 1, "todo": 4, "scheduled": 1}, "blocked": 2, "ready": 17,
             "oldest_ready_age_s": 52 * 3600,
             "ready_oldest": [
                 {"id": "t_468f7984", "title": "Add provider 429 throttle, backoff, and hourly 429 report",
                  "age_s": 52 * 3600},
                 {"id": "t_a5cbb657", "title": "Apply engineering standards and propose workflow refinements",
                  "age_s": 51 * 3600}],
             "blocked_list": [
                 {"id": "t_b0000001", "title": "Blocked example one", "block_kind": "gave_up"},
                 {"id": "t_b0000002", "title": "Blocked example two", "block_kind": "needs_input"}],
             "delta": {"created": 3, "closed": 5, "promoted": 0, "scheduled": 0}}
    state = _fresh_state()
    state["counts"] = {"ready": 20, "done": 36}
    git = {"repos": [{"name": "agent_tracker", "present": True, "branch": "main", "head": "8dbfb45",
                      "dirty": 3, "ahead": 0, "behind": 0,
                      "entries": ["?? helpers/scripts/a.bak", " M helpers/scripts/status_board.py",
                                  "?? helpers/scripts/b.bak"],
                      "ahead_log": [], "behind_log": []},
                     {"name": "nixy-edge", "present": True, "branch": "main", "head": "bdcdf0b0",
                      "dirty": 0, "ahead": 0, "behind": 0, "entries": [],
                      "ahead_log": [], "behind_log": []},
                     {"name": "centameta.com", "present": True, "branch": "main", "head": "0c47934",
                      "dirty": 0, "ahead": 0, "behind": 2, "entries": [],
                      "ahead_log": [],
                      "behind_log": ["1111111 feat: newer site commit", "2222222 fix: older site commit"]},
                     {"name": "labwired", "present": True, "branch": "main", "head": "4b5288d04",
                      "dirty": 0, "ahead": 0, "behind": 0, "entries": [],
                      "ahead_log": [], "behind_log": []}]}
    return quota, base_cron, board, git, state


# --------------------------------------------------------------------------- main


def build(now: datetime, quota: dict[str, Any], cron: dict[str, Any], board: dict[str, Any],
          git: dict[str, Any], prev_state: dict[str, Any]) -> dict[str, Any]:
    return evaluate(now, quota, cron, board, git, prev_state)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Render the 4-slot cron status board (local only).")
    ap.add_argument("--details", action="store_true",
                    help="deprecated no-op: Layer 2 detail lines are always inline")
    ap.add_argument("--json", action="store_true", help="print JSON snapshot instead of Markdown")
    ap.add_argument("--now", default=None, help="freeze now (ISO timestamp, tests)")
    ap.add_argument("--state", default=str(STATE_PATH))
    ap.add_argument("--events", default=str(EVENTS_PATH))
    ap.add_argument("--fixture", choices=("quiet", "quota", "mixed"), default=None)
    ap.add_argument("--no-state", action="store_true", help="do not read or write the state file")
    args = ap.parse_args(argv)

    now = _parse_dt(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        now = datetime.now(timezone.utc)

    if args.fixture:
        quota, cron, board, git, prev = _fixture(args.fixture, now)
        state_path = events_path = None  # fixtures never touch production state
    else:
        state_path = None if args.no_state else Path(args.state)
        events_path = None if args.no_state else Path(args.events)
        prev = _load_state(state_path)
        prev_ts = _parse_dt(prev.get("last_ts"))
        quota = gather_quota(now)
        cron = gather_cron(now)
        board = gather_board(now, prev_ts)
        git = gather_git(now)

    ev = build(now, quota, cron, board, git, prev)
    detail_dir = None if args.no_state else Path(args.state).parent
    md = render(now, ev["slot_colors"], ev["items"], detail_dir=detail_dir)

    if args.json:
        print(json.dumps({"ts": _iso(now), "slots": ev["slot_colors"],
                          "items": ev["items"], "counts": ev["counts"]}, ensure_ascii=False))
    else:
        sys.stdout.write(md)

    if not args.fixture and not args.no_state:
        _save_state(state_path, ev["state"])
        _append_event(events_path, {"ts": _iso(now), "slots": ev["slot_colors"],
                                    "items": [{k: it[k] for k in ("color", "slot", "subtype", "value")}
                                              for it in ev["items"]],
                                    "counts": ev["counts"]})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
