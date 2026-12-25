#!/usr/bin/env python3
"""Deterministic system-report collector for the Hermes node (0 LLM tokens, 0 connector calls).

Separates *collection* (this script: reads only local files/SQLite, buckets by UTC day)
from *synthesis* (the weekly cron agent turn reads ``weekly_diff_<day>.json`` only).

Modes
-----
``--mode daily`` (default, cron job ``ea0aeb679760``, 09:00 UTC)
    Writes ``reports/snapshots/<day>.json`` + ``reports/daily/daily_system_<day>.md``,
    updates the dead-man heartbeat and the closed-loop issue ledger, then prints the
    rendered Markdown to stdout (that stdout is the cron delivery payload).

``--mode weekly-diff`` (cron pre-run script ``system_report_weekly_diff.py``)
    Writes ``reports/snapshots/weekly_diff_<day>.json`` (last 7 daily snapshots vs the
    prior 7-day baseline) and prints the compact JSON for the weekly agent turn.

Hard rules
----------
* NEVER imports or calls the Google Drive connector (``drive_common`` / ``connectors__``);
  reporting must survive ``DAILY_LIMIT_REACHED``. The only write outside reports/state is
  the idempotent ``quota_guard.reconcile_agent_calls`` backfill into the local ledger.
* NEVER prints secrets: auth freshness is timestamps/status only, drift is SHA-256 only.

Env overrides (used by tests, all optional): HERMES_HOME, STATE_DB_PATH, KANBAN_DB_PATH,
CRON_DIR, SYSTEM_REPORT_STATE_DIR, HERMES_ONE_ROOT, SYSTEM_REPORT_HEARTBEAT,
SYSTEM_REPORT_KNOWN_ISSUES, SYSTEM_REPORT_LOGS_DIR, AUTH_PATH, CONFIG_PATH, SOUL_PATH,
MEMORY_PATH, SKILLS_DIR, PULL_DRIVE_TARGET, PULL_DRIVE_STATE, QUOTA_* (via quota_guard),
SYSTEM_REPORT_HEALTH_SCAN (set ``0`` to skip the embedded hermes_health_scan run) and
SYSTEM_REPORT_HEALTH_SCAN_SCRIPT (override the scanner path).
"""
from __future__ import annotations

import argparse
import fcntl
import glob as _glob
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

SCHEMA = "system_report_snapshot/v1"
WEEKLY_SCHEMA = "system_report_weekly_diff/v1"
HEARTBEAT_SCHEMA = "system_report_heartbeat/v1"
ISSUE_STATE_SCHEMA = "system_report_issue_state/v1"

TOKEN_DAILY_BUDGET = int(os.environ.get("SYSTEM_REPORT_TOKEN_BUDGET", "15000000"))
QUOTA_WARN_PCT = 70.0
STALE_LOCK_GRACE_SECONDS = int(os.environ.get("SYSTEM_REPORT_STALE_LOCK_SECONDS", "7200"))
PENDING_STALE_HOURS = float(os.environ.get("SYSTEM_REPORT_PENDING_STALE_HOURS", "48"))
KANBAN_AGING_HOURS = 48
KANBAN_AGING_DAYS = 7
REFRESH_WARN_DAYS = float(os.environ.get("SYSTEM_REPORT_REFRESH_WARN_DAYS", "7"))
HEARTBEAT_GAP_HOURS = float(os.environ.get("SYSTEM_REPORT_HEARTBEAT_GAP_HOURS", "36"))
ISSUE_RESOLVED_KEEP_DAYS = 7
DRIVE_CONNECTOR = "googledrive"
MAX_CALLER_ROWS = 6

VISIBILITY_BOUNDARY = (
    "This container cannot observe `daily_market` (7:00 AM), `Agent Logs` (7:00/17:00), "
    "`gemini-prompt.md` remote state, host `hermes_docker` Compose/ports, or external hosts "
    "sharing the Nous Portal quota — so green here ≠ green across the entire setup."
)

MONTHLY_CHECKLIST = [
    "Compare `portal.nousresearch.com/billing` call count with the local ledger sum "
    "(`quota_guard.py summary --day YYYY-MM-DD` per day + the UNATTRIBUTED slot) and raise the "
    "connector limit if 1,000/day is routinely hit.",
    "Confirm the host-side `hermes_docker` Compose file maps the dashboard port `127.0.0.1:9120:9120` "
    "(the container binds 0.0.0.0:9120).",
    "Spot-check non-container jobs: `daily_market` (7:00 AM), `Agent Logs` (7:00/17:00) and "
    "`gemini-prompt.md` remote state — this container has no visibility into them.",
]


# ---------------------------------------------------------------- paths (env-overridable)


def _env(name: str, default: str) -> str:
    return os.environ.get(name) or default


def home() -> Path:
    return Path(_env("HERMES_HOME", "/opt/data"))


def state_db() -> Path:
    return Path(_env("STATE_DB_PATH", "/opt/data/state.db"))


def kanban_db() -> Path:
    return Path(_env("KANBAN_DB_PATH", "/opt/data/kanban.db"))


def cron_dir() -> Path:
    return Path(_env("CRON_DIR", "/opt/data/cron"))


def state_dir() -> Path:
    return Path(_env("SYSTEM_REPORT_STATE_DIR", "/opt/data/state"))


def one_root() -> Path:
    return Path(_env("HERMES_ONE_ROOT", "/opt/data/hermes_one"))


def reports_dir() -> Path:
    return one_root() / "reports"


def snapshots_dir() -> Path:
    return reports_dir() / "snapshots"


def daily_dir() -> Path:
    return reports_dir() / "daily"


def weekly_dir() -> Path:
    return reports_dir() / "weekly"


def known_issues_path() -> Path:
    return Path(_env("SYSTEM_REPORT_KNOWN_ISSUES", str(reports_dir() / "known_issues.txt")))


def issue_state_path() -> Path:
    return reports_dir() / "issue_state.json"


def heartbeat_path() -> Path:
    return Path(_env("SYSTEM_REPORT_HEARTBEAT", str(state_dir() / "system_report_heartbeat.json")))


def mirror_dir() -> Path:
    return Path(_env("PULL_DRIVE_TARGET", str(one_root() / "drive")))


def pull_state_path() -> Path:
    return Path(_env("PULL_DRIVE_STATE", str(one_root() / "state" / "pull_drive_state.json")))


def logs_dir() -> Path:
    return Path(_env("SYSTEM_REPORT_LOGS_DIR", "/opt/data/logs"))


def one_logs_dir() -> Path:
    return one_root() / "logs"


def auth_path() -> Path:
    return Path(_env("AUTH_PATH", "/opt/data/auth.json"))


def config_path() -> Path:
    return Path(_env("CONFIG_PATH", str(home() / "config.yaml")))


def soul_path() -> Path:
    return Path(_env("SOUL_PATH", str(home() / "SOUL.md")))


def memory_path() -> Path:
    return Path(_env("MEMORY_PATH", str(home() / "memories" / "MEMORY.md")))


def skills_dir() -> Path:
    return Path(_env("SKILLS_DIR", str(home() / "skills")))


# ---------------------------------------------------------------- time / io helpers


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def day_start(day: str) -> datetime:
    return datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)


def day_end(day: str) -> datetime:
    return day_start(day) + timedelta(days=1)


def valid_day(day: str) -> str:
    datetime.strptime(day, "%Y-%m-%d")
    return day


def display_label(day: str) -> str:
    start = day_start(day)
    la_start = start.astimezone(ZoneInfo("America/Los_Angeles"))
    la_end = (start + timedelta(days=1)).astimezone(ZoneInfo("America/Los_Angeles"))
    return (
        f"{day} ({start.strftime('%a')}) · UTC day = {la_start:%Y-%m-%d %H:%M} {la_start.tzname()} → "
        f"{la_end:%Y-%m-%d %H:%M} {la_end.tzname()}"
    )


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def atomic_write_json(path: Path, obj: Any, mode: int = 0o644) -> None:
    atomic_write_text(path, json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n", mode=mode)


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def ro_connect(path: Path) -> Optional[sqlite3.Connection]:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _short(text: Any, limit: int = 90) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _mb(num_bytes: Optional[float]) -> Optional[float]:
    if num_bytes is None:
        return None
    return round(num_bytes / (1024.0 * 1024.0), 2)


def _sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _load_jobs() -> list[dict[str, Any]]:
    data = read_json(cron_dir() / "jobs.json", {}) or {}
    jobs = data.get("jobs", [])
    return jobs if isinstance(jobs, list) else []


def _job_names() -> dict[str, str]:
    return {str(j.get("id")): str(j.get("name") or j.get("id")) for j in _load_jobs()}


# ---------------------------------------------------------------- quota / circuit


def collect_quota(day: str) -> dict[str, Any]:
    """Drive calls for the UTC day from the shared connector ledger (local SQLite only)."""
    import quota_guard as qg

    summary = qg.day_summary(day, connector=DRIVE_CONNECTOR)
    all_summary = qg.day_summary(day)
    db = qg.ledger_db_path()
    out: dict[str, Any] = {
        "connector": DRIVE_CONNECTOR,
        "day": day,
        "daily_limit": summary.get("daily_limit"),
        "billable_calls": summary.get("billable_calls", 0),
        "total_rows": summary.get("total_rows", 0),
        "pct_used": summary.get("pct_used", 0.0),
        "thresholds": summary.get("thresholds", {}),
        "by_status": summary.get("by_status", {}),
        "by_caller_type": summary.get("by_caller_type", {}),
        "by_op": summary.get("by_op", []),
        "error_codes": summary.get("error_codes", []),
        "skipped": summary.get("skipped", {}),
        "retries": summary.get("retries", 0),
        "first_ts_utc": summary.get("first_ts_utc"),
        "last_ts_utc": summary.get("last_ts_utc"),
        "all_connectors": {
            "billable_calls": all_summary.get("billable_calls", 0),
            "by_connector": all_summary.get("by_connector", {}),
        },
        "callers": [],
        "errors": {"429": 0, "502": 0, "409": 0, "5xx_other": 0, "other": 0},
        "latency_ms": {"samples": 0, "p50": None, "p95": None, "max": None},
        "unattributed": None,
        "unattributed_reason": "no exhaustion evidence — ledger consistent with the daily cap",
    }
    conn = ro_connect(db)
    if conn is None:
        out["error"] = f"ledger missing: {db}"
        return out
    try:
        rows = conn.execute(
            "SELECT caller_job_id, caller_type, status, error_code, latency_ms, retry_count "
            "FROM calls WHERE utc_day = ? AND connector = ?",
            (day, DRIVE_CONNECTOR),
        ).fetchall()
    finally:
        conn.close()

    jobs = _job_names()
    sessions = _session_labels({str(r["caller_job_id"]) for r in rows if str(r["caller_type"]) == "agent"})
    by_label: dict[str, dict[str, Any]] = {}
    latencies: list[int] = []
    for row in rows:
        status = str(row["status"] or "")
        code = str(row["error_code"] or "")
        skipped = status.startswith("SKIPPED")
        bucket = _error_bucket(status, code)
        if not skipped:
            if bucket:
                out["errors"][bucket] += 1
            elif status != "OK":
                out["errors"]["other"] += 1
        lat = int(row["latency_ms"] or 0)
        if lat > 0 and not skipped:
            latencies.append(lat)
        if skipped:
            continue
        label = _caller_label(str(row["caller_job_id"]), str(row["caller_type"]), sessions, jobs)
        entry = by_label.setdefault(label, {"label": label, "calls": 0, "errors": 0, "caller_type": str(row["caller_type"])})
        entry["calls"] += 1
        if bucket or (status != "OK" and not skipped):
            entry["errors"] += 1
    out["callers"] = sorted(by_label.values(), key=lambda e: (-e["calls"], e["label"]))
    if latencies:
        latencies.sort()
        out["latency_ms"] = {
            "samples": len(latencies),
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
            "max": latencies[-1],
        }
    limit = int(summary.get("daily_limit") or 0)
    billable = int(summary.get("billable_calls") or 0)
    exhausted = out["errors"]["429"] > 0 or (limit > 0 and billable >= limit)
    if exhausted and limit > 0:
        out["unattributed"] = max(0, limit - billable)
        ev = []
        if out["errors"]["429"]:
            ev.append(f"{out['errors']['429']}× 429/DAILY_LIMIT_REACHED")
        if limit and billable >= limit:
            ev.append(f"ledger at cap ({billable}/{limit})")
        out["unattributed_reason"] = (
            f"quota exhausted ({', '.join(ev)}) with {max(0, limit - billable)} calls not present in the ledger"
        )
    return out


def _percentile(sorted_values: list[int], pct: float) -> int:
    if not sorted_values:
        return 0
    n = len(sorted_values)
    idx = int(round((pct / 100.0) * (n - 1)))
    return int(sorted_values[max(0, min(n - 1, idx))])


def _error_bucket(status: str, error_code: str) -> Optional[str]:
    s = (status or "").upper()
    e = (error_code or "").upper()
    if "429" in s or any(tok in e for tok in ("DAILY_LIMIT", "RESOURCE_EXHAUSTED", "RATE_LIMIT", "TOO_MANY")):
        return "429"
    if "502" in s or "502" in e or "BAD_GATEWAY" in e:
        return "502"
    if "409" in s or "409" in e or "CONFLICT" in e:
        return "409"
    if "503" in s or "504" in s or "503" in e or "504" in e:
        return "5xx_other"
    return None


def _session_labels(session_ids: set[str]) -> dict[str, dict[str, str]]:
    """session_id -> {title, source} from state.db (local only)."""
    out: dict[str, dict[str, str]] = {}
    ids = [sid for sid in session_ids if sid]
    if not ids:
        return out
    conn = ro_connect(state_db())
    if conn is None:
        return out
    try:
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT id, title, source FROM sessions WHERE id IN ({placeholders})", ids
        ).fetchall()
        for row in rows:
            out[str(row["id"])] = {"title": str(row["title"] or ""), "source": str(row["source"] or "")}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _caller_label(caller_job_id: str, caller_type: str, sessions: dict[str, dict[str, str]], jobs: dict[str, str]) -> str:
    if caller_job_id in jobs:
        return jobs[caller_job_id]
    if caller_type == "agent":
        info = sessions.get(caller_job_id)
        if info:
            base = info["title"].split("·")[0].strip()
            if base:
                return base
            if info["source"]:
                return f"{info['source']} session"
        return f"agent session {caller_job_id[:14]}" if caller_job_id else "agent session"
    return caller_job_id or "unknown script"


def collect_live_quota(now: datetime) -> dict[str, Any]:
    """Current UTC day usage at generation time (local ledger read only, no connector call)."""
    import quota_guard as qg

    day = now.strftime("%Y-%m-%d")
    summary = qg.day_summary(day, connector=DRIVE_CONNECTOR)
    state = read_json(qg.state_path(), {}) or {}
    conn_state = ((state.get("connectors") or {}).get(DRIVE_CONNECTOR)) or {}
    return {
        "utc_now": _iso(now),
        "utc_day": day,
        "billable_calls": summary.get("billable_calls", 0),
        "daily_limit": summary.get("daily_limit"),
        "pct_used": summary.get("pct_used", 0.0),
        "circuit_open": bool(conn_state.get("open")),
    }


def collect_circuit(day: str) -> dict[str, Any]:
    import quota_guard as qg

    state = read_json(qg.state_path(), {}) or {}
    conn_state = ((state.get("connectors") or {}).get(DRIVE_CONNECTOR)) or {}
    log_path = qg.event_log_path()
    trips_total = 0
    trips_today = 0
    warns_today = 0
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if "decision=TRIPPED" in line:
                trips_total += 1
                if line.startswith(day):
                    trips_today += 1
            elif "QUOTA_WARN" in line and line.startswith(day):
                warns_today += 1
    except OSError:
        pass
    return {
        "connector": DRIVE_CONNECTOR,
        "state_file_exists": qg.state_path().is_file(),
        "open": bool(conn_state.get("open")),
        "opened_at_utc": conn_state.get("opened_at_utc"),
        "open_until_utc": conn_state.get("open_until_utc"),
        "reason": conn_state.get("reason"),
        "triggered_by": conn_state.get("triggered_by"),
        "closed_at_utc": conn_state.get("closed_at_utc"),
        "closed_reason": conn_state.get("closed_reason"),
        "times_tripped_total": trips_total,
        "times_tripped_today": trips_today,
        "warns_today": warns_today,
    }


# ---------------------------------------------------------------- cron / tokens


def collect_cron(day: str) -> dict[str, Any]:
    jobs = _job_names()
    out: dict[str, Any] = {
        "executions": {"completed": 0, "failed": 0, "skipped": 0, "other": 0},
        "per_job": [],
        "failure_samples": [],
        "incidents": {"touched_today": 0, "open": 0, "resolved": 0, "by_failure_type": {}},
        "deliveries": {"delivered": 0, "failed": 0, "pending": 0, "other": 0},
        "delivery_error_samples": [],
    }
    conn = ro_connect(cron_dir() / "executions.db")
    if conn is not None:
        try:
            per_job: dict[str, dict[str, Any]] = defaultdict(lambda: {"job_id": "", "job_name": "", "completed": 0, "failed": 0, "skipped": 0, "other": 0})
            for row in conn.execute(
                "SELECT job_id, status, COUNT(*) AS n FROM executions "
                "WHERE substr(claimed_at, 1, 10) = ? GROUP BY job_id, status",
                (day,),
            ):
                job_id = str(row["job_id"])
                status = str(row["status"])
                entry = per_job[job_id]
                entry["job_id"] = job_id
                entry["job_name"] = jobs.get(job_id, job_id)
                if status == "completed":
                    entry["completed"] += int(row["n"])
                    out["executions"]["completed"] += int(row["n"])
                elif status == "failed":
                    entry["failed"] += int(row["n"])
                    out["executions"]["failed"] += int(row["n"])
                elif status in ("missed", "cancelled"):
                    entry["skipped"] += int(row["n"])
                    out["executions"]["skipped"] += int(row["n"])
                else:
                    entry["other"] += int(row["n"])
                    out["executions"]["other"] += int(row["n"])
            out["per_job"] = sorted(per_job.values(), key=lambda e: (-e["failed"], -e["completed"], e["job_id"]))

            sigs: dict[tuple[str, str], int] = Counter()
            for row in conn.execute(
                "SELECT job_id, error FROM executions WHERE substr(claimed_at, 1, 10) = ? AND status = 'failed'",
                (day,),
            ):
                sigs[(str(row["job_id"]), _failure_signature(row["error"]))] += 1
            out["failure_samples"] = [
                {"job_id": jid, "job_name": jobs.get(jid, jid), "signature": sig, "count": n}
                for (jid, sig), n in sigs.most_common(6)
            ]

            for row in conn.execute(
                "SELECT job_id, state, failure_type, first_seen_at, last_seen_at, closed_at FROM cron_incidents"
            ):
                first = str(row["first_seen_at"] or "")[:10]
                last = str(row["last_seen_at"] or "")[:10]
                closed = str(row["closed_at"] or "")[:10]
                if day not in (first, last, closed):
                    continue
                out["incidents"]["touched_today"] += 1
                state = str(row["state"] or "")
                if state in ("resolved", "closed"):
                    out["incidents"]["resolved"] += 1
                else:
                    out["incidents"]["open"] += 1
                ft = str(row["failure_type"] or "unknown")
                out["incidents"]["by_failure_type"][ft] = out["incidents"]["by_failure_type"].get(ft, 0) + 1
        except sqlite3.Error as exc:
            out["error"] = f"executions.db: {exc}"
        finally:
            conn.close()

    dconn = ro_connect(cron_dir() / "deliveries.db")
    if dconn is not None:
        try:
            for row in dconn.execute(
                "SELECT status, COUNT(*) AS n FROM deliveries WHERE substr(created_at, 1, 10) = ? GROUP BY status",
                (day,),
            ):
                status = str(row["status"])
                if status == "delivered":
                    out["deliveries"]["delivered"] += int(row["n"])
                elif status == "failed":
                    out["deliveries"]["failed"] += int(row["n"])
                elif status in ("pending", "delivering"):
                    out["deliveries"]["pending"] += int(row["n"])
                else:
                    out["deliveries"]["other"] += int(row["n"])
            for row in dconn.execute(
                "SELECT error FROM deliveries WHERE substr(created_at, 1, 10) = ? AND status = 'failed' LIMIT 3",
                (day,),
            ):
                out["delivery_error_samples"].append(_short(row["error"], 90))
        except sqlite3.Error as exc:
            out["error"] = f"deliveries.db: {exc}"
        finally:
            dconn.close()
    return out


def _failure_signature(error: Any) -> str:
    text = str(error or "")
    for marker in ("DAILY_LIMIT_REACHED", "429", "HTTP 429", "timeout", "Timeout", "exit code"):
        if marker in text:
            if marker == "429" and "DAILY_LIMIT_REACHED" in text:
                return "429 DAILY_LIMIT_REACHED"
            return marker
    first = " ".join(text.split("\n")[0].split())
    return _short(first or "unknown error", 60)


def collect_tokens(day: str) -> dict[str, Any]:
    jobs = _job_names()
    out: dict[str, Any] = {
        "runs": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "silent_runs": 0,
        "silent_ratio": None,
        "provider_errors": 0,
        "provider_429": 0,
        "model_fallbacks": 0,
        "fallbacks": 0,
        "avg_duration_ms": None,
        "models": {},
        "per_job": [],
        "error_samples": [],
    }
    path = cron_dir() / "usage_audit.jsonl"
    if not path.is_file():
        return out
    per_job: dict[str, dict[str, Any]] = {}
    durations: list[int] = []
    has_fallback_field = False
    models: Counter = Counter()
    errors: list[str] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if str(row.get("ts") or "")[:10] != day:
            continue
        job_id = str(row.get("job_id") or "unknown")
        entry = per_job.setdefault(job_id, {
            "job_id": job_id, "job_name": jobs.get(job_id, job_id), "runs": 0,
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "silent_runs": 0, "errors": 0, "provider_429": 0, "models": {},
            "fallbacks": 0, "fallback_models": {},
        })
        prompt = int(row.get("prompt_tokens") or 0)
        completion = int(row.get("completion_tokens") or 0)
        total = int(row.get("total_tokens") or (prompt + completion))
        entry["runs"] += 1
        entry["prompt_tokens"] += prompt
        entry["completion_tokens"] += completion
        entry["total_tokens"] += total
        out["runs"] += 1
        out["prompt_tokens"] += prompt
        out["completion_tokens"] += completion
        out["total_tokens"] += total
        if row.get("response_silent"):
            entry["silent_runs"] += 1
            out["silent_runs"] += 1
        model = str(row.get("model") or "unknown")
        entry["models"][model] = entry["models"].get(model, 0) + 1
        models[model] += 1
        # Fallback activations are recorded per fire by the scheduler (usage_audit.fallbacks);
        # older rows without the field fall back to the model-mix heuristic below.
        if "fallbacks" in row:
            has_fallback_field = True
            fb = int(row.get("fallbacks") or 0)
            entry["fallbacks"] += fb
            out["fallbacks"] += fb
            fb_model = row.get("fallback_model")
            if fb_model:
                entry["fallback_models"][str(fb_model)] = entry["fallback_models"].get(str(fb_model), 0) + 1
        duration = int(row.get("duration_ms") or 0)
        if duration > 0:
            durations.append(duration)
        err = row.get("error")
        if err:
            entry["errors"] += 1
            out["provider_errors"] += 1
            low = str(err).lower()
            if "429" in low or "rate limit" in low or "rate_limit" in low or "ratelimit" in low:
                entry["provider_429"] += 1
                out["provider_429"] += 1
            errors.append(_short(err, 90))
    for entry in per_job.values():
        counts = entry["models"]
        if has_fallback_field:
            entry["model_fallbacks"] = entry["fallbacks"]
        elif counts:
            entry["model_fallbacks"] = entry["runs"] - max(counts.values())
        else:
            entry["model_fallbacks"] = 0
        out["model_fallbacks"] += entry["model_fallbacks"]
    out["per_job"] = sorted(per_job.values(), key=lambda e: (-e["total_tokens"], e["job_id"]))
    out["models"] = dict(models)
    if out["runs"]:
        out["silent_ratio"] = round(out["silent_runs"] / out["runs"], 3)
    if durations:
        out["avg_duration_ms"] = int(sum(durations) / len(durations))
    out["error_samples"] = errors[:5]
    return out


# ---------------------------------------------------------------- kanban


def collect_kanban(day: str, now: datetime) -> dict[str, Any]:
    out: dict[str, Any] = {
        "counts": {},
        "aging": {"over_48h": 0, "over_7d": 0, "oldest": []},
        "running_expired_claim": [],
        "as_of_utc": "",
    }
    as_of = min(now, day_end(day))
    out["as_of_utc"] = _iso(as_of)
    conn = ro_connect(kanban_db())
    if conn is None:
        out["error"] = f"kanban.db missing: {kanban_db()}"
        return out
    try:
        for row in conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"):
            out["counts"][str(row["status"])] = int(row["n"])
        aged: list[dict[str, Any]] = []
        for row in conn.execute(
            "SELECT id, title, status, created_at, started_at, claim_expires FROM tasks "
            "WHERE status IN ('ready', 'running', 'todo') ORDER BY created_at ASC"
        ):
            created = float(row["created_at"] or 0)
            age_h = (as_of.timestamp() - created) / 3600.0
            if age_h >= KANBAN_AGING_HOURS:
                out["aging"]["over_48h"] += 1
            if age_h >= KANBAN_AGING_DAYS * 24:
                out["aging"]["over_7d"] += 1
            aged.append({
                "id": str(row["id"]),
                "status": str(row["status"]),
                "age_hours": round(age_h, 1),
                "title": _short(row["title"], 60),
            })
        out["aging"]["oldest"] = aged[:5]
        for row in conn.execute(
            "SELECT id, claim_expires, worker_pid FROM tasks WHERE status = 'running'"
        ):
            expires = row["claim_expires"]
            if expires is not None and float(expires) < as_of.timestamp():
                out["running_expired_claim"].append(
                    {"id": str(row["id"]), "claim_expires": float(expires), "worker_pid": row["worker_pid"]}
                )
    except sqlite3.Error as exc:
        out["error"] = f"kanban.db: {exc}"
    finally:
        conn.close()
    return out


# ---------------------------------------------------------------- mirror / locks / footprint


def collect_mirror(day: str, now: datetime) -> dict[str, Any]:
    as_of = min(now, day_end(day))
    state = read_json(pull_state_path(), None)
    out: dict[str, Any] = {
        "state_present": isinstance(state, dict),
        "tracked_files": 0,
        "tracked_ids": 0,
        "untracked_files": [],
        "untracked_count": 0,
        "missing_local": 0,
        "pending_files": 0,
        "pending_stale": [],
        "pending_stale_count": 0,
        "last_run_at": None,
        "start_page_token": None,
    }
    tracked: set[str] = set()
    if isinstance(state, dict):
        files = state.get("files") or {}
        if isinstance(files, dict):
            tracked = set(files.keys())
        out["tracked_files"] = len(tracked)
        out["tracked_ids"] = len(state.get("drive_ids") or [])
        out["last_run_at"] = state.get("last_run_at")
        out["start_page_token"] = state.get("startPageToken")
    root = mirror_dir()
    local_files: set[str] = set()
    if root.is_dir():
        for dirpath, _dirnames, filenames in os.walk(root):
            for name in filenames:
                rel = os.path.relpath(os.path.join(dirpath, name), root)
                local_files.add(rel)
    out["local_files"] = len(local_files)
    untracked = sorted(rel for rel in local_files if rel not in tracked)
    out["untracked_count"] = len(untracked)
    out["untracked_files"] = untracked[:8]
    if tracked:
        out["missing_local"] = sum(1 for rel in tracked if rel not in local_files)
    pending_dir = root / "kanban-inbox" / "pending"
    if pending_dir.is_dir():
        for path in sorted(pending_dir.glob("*.md")):
            out["pending_files"] += 1
            try:
                age_h = (as_of.timestamp() - path.stat().st_mtime) / 3600.0
            except OSError:
                continue
            if age_h > PENDING_STALE_HOURS:
                out["pending_stale_count"] += 1
                if len(out["pending_stale"]) < 8:
                    out["pending_stale"].append({"file": path.name, "age_hours": round(age_h, 1)})
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _flock_held(path: str) -> bool:
    """True when another open file description holds an flock on ``path``."""
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def collect_locks(day: str, now: datetime) -> dict[str, Any]:
    """Stale-lock check over ``state/*.lock``, ``cron/.*.lock`` and ``kanban.db.*.lock``.

    Every helper lock in this node is **flock-based** (``drive_common.RunLock``, quota_guard,
    inbox_state): the kernel releases the lock when the holder dies, so a leftover file with a
    dead pid in its metadata is harmless and is NOT reported. A lock is *stale* only when it is
    still **held** and older than the threshold (a wedged holder), which is what can actually
    block the next cron tick.
    """
    as_of = min(now, day_end(day))
    patterns = [
        str(state_dir() / "*.lock"),
        str(cron_dir() / ".*.lock"),
        str(kanban_db().parent / f"{kanban_db().name}.*.lock"),
    ]
    seen: dict[str, dict[str, Any]] = {}
    for pattern in patterns:
        for path in sorted(_glob.glob(pattern)):
            if path in seen:
                continue
            try:
                st = os.stat(path)
                raw = Path(path).read_bytes()[:200]
            except OSError:
                continue
            age = as_of.timestamp() - st.st_mtime
            if age < 0:
                age = 0.0
            token = raw.decode("utf-8", errors="replace").split(None, 1)[0] if raw.strip() else ""
            pid = int(token) if token.isdigit() else None
            held = _flock_held(path)
            seen[path] = {
                "path": path,
                "name": os.path.basename(path),
                "age_seconds": round(age, 1),
                "size": st.st_size,
                "kind": "pid+flock" if pid is not None else "flock",
                "pid": pid,
                "pid_alive": _pid_alive(pid) if pid is not None else None,
                "held": held,
                "stale": bool(held and age > STALE_LOCK_GRACE_SECONDS),
            }
    locks = list(seen.values())
    stale = [l for l in locks if l["stale"]]
    return {
        "total": len(locks),
        "held_count": sum(1 for l in locks if l["held"]),
        "idle_count": sum(1 for l in locks if not l["held"]),
        "stale_count": len(stale),
        "stale": stale,
        "pid_locks": sum(1 for l in locks if l["kind"] == "pid+flock"),
        "flock_locks": sum(1 for l in locks if l["kind"] == "flock"),
        "threshold_seconds": STALE_LOCK_GRACE_SECONDS,
    }


def _dir_size(path: Path) -> tuple[int, int]:
    total = 0
    count = 0
    if not path.is_dir():
        return 0, 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
                count += 1
            except OSError:
                continue
    return total, count


def collect_footprint(prev_snapshot: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    files = {
        "state_db": state_db(),
        "state_db_wal": Path(str(state_db()) + "-wal"),
        "kanban_db": kanban_db(),
        "executions_db": cron_dir() / "executions.db",
        "deliveries_db": cron_dir() / "deliveries.db",
        "usage_audit": cron_dir() / "usage_audit.jsonl",
    }
    out: dict[str, Any] = {"files": {}, "dirs": {}, "growth_bytes": {}, "growth_mb": {}}
    for key, path in files.items():
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        out["files"][key] = {"bytes": size, "mb": _mb(size)}
    for key, path in (("logs", logs_dir()), ("hermes_one_logs", one_logs_dir())):
        total, count = _dir_size(path)
        out["dirs"][key] = {"bytes": total, "mb": _mb(total), "files": count}
    prev_files = ((prev_snapshot or {}).get("footprint") or {}).get("files") or {}
    prev_dirs = ((prev_snapshot or {}).get("footprint") or {}).get("dirs") or {}
    for key, info in out["files"].items():
        prev = (prev_files.get(key) or {}).get("bytes")
        if prev is not None:
            delta = int(info["bytes"]) - int(prev)
            out["growth_bytes"][key] = delta
            out["growth_mb"][key] = _mb(delta)
    for key, info in out["dirs"].items():
        prev = (prev_dirs.get(key) or {}).get("bytes")
        if prev is not None:
            delta = int(info["bytes"]) - int(prev)
            out["growth_bytes"][key] = delta
            out["growth_mb"][key] = _mb(delta)
    return out


# ---------------------------------------------------------------- drift / auth / heartbeat


def _drive_skill_files() -> list[Path]:
    """SKILL.md files that operate the Drive connector: name/description mentions ``drive`` or the
    body references the Google Drive connector (``googledrive`` / ``google drive``)."""
    found: list[Path] = []
    root = skills_dir()
    if not root.is_dir():
        return found
    for path in sorted(root.rglob("SKILL.md")):
        if "drive" in path.parent.name.lower():
            found.append(path)
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if "googledrive" in text or "google drive" in text:
            found.append(path)
    return found


def collect_hashes() -> dict[str, Any]:
    """SHA-256 of config/prompt surfaces (hashes only — never content)."""
    entries: dict[str, dict[str, Any]] = {}
    fixed = {
        "config.yaml": config_path(),
        "cron/jobs.json": cron_dir() / "jobs.json",
        "SOUL.md": soul_path(),
        "memories/MEMORY.md": memory_path(),
    }
    for label, path in fixed.items():
        digest = _sha256_file(path)
        entries[label] = {"sha256": digest, "short": digest[:12] if digest else None, "present": digest is not None}
    for path in _drive_skill_files():
        try:
            rel = str(path.relative_to(skills_dir()))
        except ValueError:
            rel = path.name
        label = f"skills/{rel}"
        digest = _sha256_file(path)
        entries[label] = {"sha256": digest, "short": digest[:12] if digest else None, "present": digest is not None}
    return {"files": entries, "drive_skill_count": sum(1 for k in entries if k.startswith("skills/"))}


def collect_auth(day: str, now: datetime) -> dict[str, Any]:
    """Auth freshness: timestamps + status only. Token values are never read into the output."""
    as_of = min(now, day_end(day))
    out: dict[str, Any] = {
        "present": False,
        "provider": None,
        "auth_method": None,
        "access_expires_at": None,
        "access_expired": None,
        "access_minutes_left": None,
        "refresh_expires_at": None,
        "refresh_days_left": None,
        "grant_obtained_at": None,
        "pool": {},
        "exhausted_credentials": [],
    }
    data = read_json(auth_path(), None)
    if not isinstance(data, dict):
        return out
    out["present"] = True
    out["provider"] = data.get("active_provider")
    provider = str(data.get("active_provider") or "nous")
    nous = ((data.get("providers") or {}).get(provider)) or {}
    out["auth_method"] = nous.get("auth_method")
    out["grant_obtained_at"] = nous.get("grant_obtained_at")
    access = parse_iso(nous.get("expires_at"))
    if access is not None:
        out["access_expires_at"] = _iso(access)
        out["access_expired"] = access <= as_of
        out["access_minutes_left"] = round((access - as_of).total_seconds() / 60.0, 1)
    refresh = parse_iso(nous.get("refresh_expires_at"))
    if refresh is not None:
        out["refresh_expires_at"] = _iso(refresh)
        out["refresh_days_left"] = round((refresh - as_of).total_seconds() / 86400.0, 1)
    pool = data.get("credential_pool") or {}
    if isinstance(pool, dict):
        for name, entries in sorted(pool.items()):
            if not isinstance(entries, list):
                continue
            statuses = Counter(str((e or {}).get("last_status") or "unset") for e in entries if isinstance(e, dict))
            out["pool"][name] = {"entries": len(entries), "statuses": dict(statuses)}
            for e in entries:
                if isinstance(e, dict) and str(e.get("last_status") or "") in ("exhausted", "failed", "invalid"):
                    out["exhausted_credentials"].append(
                        {"provider": name, "status": str(e.get("last_status")), "error_code": e.get("last_error_code")}
                    )
    return out


def _health_scan_module() -> Any:
    """Load hermes_health_scan.py (same dir) without importing it at module import time."""
    import importlib.util

    path = Path(os.environ.get("SYSTEM_REPORT_HEALTH_SCAN_SCRIPT",
                               str(Path(__file__).resolve().parent / "hermes_health_scan.py")))
    spec = importlib.util.spec_from_file_location("hermes_health_scan", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"health scan module not found: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def summarize_health_scan(report: dict[str, Any]) -> dict[str, Any]:
    """Compact the hermes_health_scan.collect_all() report into the snapshot/report shape."""
    tools = report.get("tools") or {}
    binaries = tools.get("binaries") or []
    toolsets = tools.get("cli_toolsets") or []
    skills = report.get("skills") or []
    plugins = report.get("plugins") or []
    scripts = report.get("scripts") or []
    cron = report.get("cron") or {}
    jobs = cron.get("jobs") or []
    connectors = report.get("connectors") or {}
    packages = report.get("packages") or {}
    return {
        "checked_at_utc": report.get("checked_at_utc"),
        "scan_errors": report.get("scan_errors") or {},
        "toolsets_total": len(toolsets),
        "toolsets_enabled": sum(1 for t in toolsets if t.get("configured") == "enabled"),
        "toolsets_disabled": sorted(t.get("name") for t in toolsets if t.get("configured") != "enabled"),
        "binaries_required": sum(1 for b in binaries if not b.get("optional")),
        "binaries_on_path": sum(1 for b in binaries if b.get("on_path") and not b.get("optional")),
        "binaries_missing": sorted(b.get("name") for b in binaries if not b.get("on_path") and not b.get("optional")),
        "binaries_optional_missing": sorted(b.get("name") for b in binaries if not b.get("on_path") and b.get("optional")),
        "install_drift_warning": bool(tools.get("install_drift_warning")),
        "skills_enabled": sum(1 for s in skills if s.get("configured") == "enabled"),
        "skills_disabled": sum(1 for s in skills if s.get("configured") == "disabled"),
        "plugins_enabled": sum(1 for p in plugins if p.get("status") == "enabled"),
        "plugins_not_enabled": sum(1 for p in plugins if p.get("status") != "enabled"),
        "mcp_servers": len(report.get("mcp") or []),
        "scripts_total": len(scripts),
        "script_syntax_failures": sorted(s.get("name") for s in scripts if s.get("syntax") != "ok"),
        "cron_jobs": len(jobs),
        "cron_enabled": sum(1 for j in jobs if j.get("enabled")),
        "cron_last_status": dict(Counter(str(j.get("last_status") or "not-run") for j in jobs)),
        "cron_unverified_delivery": sorted(j.get("id") for j in jobs if j.get("unverified_delivery_targets")),
        "cron_queued_delivery": sorted(j.get("id") for j in jobs if j.get("queued_delivery_targets")),
        "cron_doctor_findings": bool(cron.get("doctor_findings")),
        "connectors_cached": [
            {"name": c.get("name"), "cached_tools": c.get("cached_tools")}
            for c in (connectors.get("catalog_cache") or [])
        ],
        "connectors_observed": connectors.get("observed_last_24h") or [],
        "packages": {
            "python": len(packages.get("python") or []),
            "system": len(packages.get("system") or []),
            "npm_global_overlay": len(packages.get("npm_global_overlay") or []),
        },
    }


def collect_health_scan() -> dict[str, Any]:
    """Run hermes_health_scan.collect_all() in-process and summarize it (local CLI checks only)."""
    if os.environ.get("SYSTEM_REPORT_HEALTH_SCAN", "1") == "0":
        return {"disabled": True}
    report = _health_scan_module().collect_all()
    return summarize_health_scan(report)


def collect_heartbeat(day: str, now: datetime, mode: str) -> dict[str, Any]:
    as_of = min(now, day_end(day)) if mode == "daily" else now
    prev = read_json(heartbeat_path(), {}) or {}
    last_daily = parse_iso(prev.get("last_successful_daily_utc"))
    last_weekly = parse_iso(prev.get("last_successful_weekly_utc"))
    out = {
        "path": str(heartbeat_path()),
        "previous": prev,
        "last_successful_daily_utc": _iso(last_daily) if last_daily else None,
        "last_successful_weekly_utc": _iso(last_weekly) if last_weekly else None,
        "last_daily_day": prev.get("last_daily_day"),
        "daily_gap_hours": max(0.0, round((as_of - last_daily).total_seconds() / 3600.0, 1)) if last_daily else None,
        "weekly_gap_hours": max(0.0, round((as_of - last_weekly).total_seconds() / 3600.0, 1)) if last_weekly else None,
    }
    return out


def write_heartbeat(day: str, now: datetime, mode: str) -> dict[str, Any]:
    prev = read_json(heartbeat_path(), {}) or {}
    data = {
        "schema": HEARTBEAT_SCHEMA,
        "last_successful_daily_utc": prev.get("last_successful_daily_utc"),
        "last_daily_day": prev.get("last_daily_day"),
        "last_successful_weekly_utc": prev.get("last_successful_weekly_utc"),
        "last_weekly_day": prev.get("last_weekly_day"),
        "updated_at_utc": _iso(now),
    }
    if mode == "daily":
        data["last_successful_daily_utc"] = _iso(now)
        data["last_daily_day"] = day
    else:
        data["last_successful_weekly_utc"] = _iso(now)
        data["last_weekly_day"] = day
    atomic_write_json(heartbeat_path(), data, mode=0o600)
    return data


# ---------------------------------------------------------------- issues


def parse_known_issues(text: str) -> dict[str, str]:
    """One ``key reason`` per line (``#`` comments and blank lines ignored).

    Accepted: ``key  # reason``, ``key = reason``, ``key reason``, bare ``key``.
    """
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[1] == "=":
            key = parts[0]
            reason = parts[2] if len(parts) > 2 else ""
        elif "=" in parts[0]:
            key, _, reason = parts[0].partition("=")
        elif len(parts) >= 2 and parts[1].startswith("#"):
            key = parts[0]
            reason = parts[2] if len(parts) > 2 else ""
        else:
            key = parts[0]
            reason = " ".join(parts[1:]) if len(parts) > 1 else ""
        key = key.strip().strip(",").lower()
        reason = reason.strip().lstrip("#").strip()
        if key:
            out[key] = reason
    return out


def load_known_issues() -> dict[str, str]:
    path = known_issues_path()
    try:
        return parse_known_issues(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def _finding(key: str, severity: str, title: str, detail: str) -> dict[str, Any]:
    return {"key": key, "severity": severity, "title": title, "detail": detail}


def build_findings(snap: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive issue findings from a snapshot. Keys are stable (used by known_issues.txt)."""
    f: list[dict[str, Any]] = []
    day = snap["day"]
    quota = snap["quota"]
    circuit = snap["circuit"]
    cron = snap["cron"]
    tokens = snap["tokens"]
    kanban = snap["kanban"]
    mirror = snap["mirror"]
    locks = snap["locks"]
    footprint = snap["footprint"]
    hashes = snap["hashes"]
    auth = snap["auth"]
    heartbeat = snap["heartbeat"]
    errors = quota.get("errors") or {}
    limit = int(quota.get("daily_limit") or 0)
    billable = int(quota.get("billable_calls") or 0)
    pct = float(quota.get("pct_used") or 0.0)

    if errors.get("429") or (limit and billable >= limit):
        unattributed = quota.get("unattributed")
        f.append(_finding(
            "quota_exhausted", "high", "Drive daily quota exhausted",
            f"{errors.get('429', 0)}× 429/DAILY_LIMIT_REACHED; ledger {billable}/{limit} ({pct}%); "
            f"UNATTRIBUTED {unattributed if unattributed is not None else 'n/a'} calls",
        ))
    elif pct >= QUOTA_WARN_PCT:
        f.append(_finding(
            "quota_warn", "medium", "Drive quota above 70%",
            f"{billable}/{limit} ({pct}%) — soft-stop at 85%, trip at 100%",
        ))
    if circuit.get("open"):
        f.append(_finding(
            "quota_circuit_open", "high", "Quota circuit breaker OPEN",
            f"reason={_short(circuit.get('reason'), 60)} open_until_utc={circuit.get('open_until_utc')}",
        ))
    if errors.get("502") or errors.get("5xx_other"):
        f.append(_finding(
            "drive_5xx", "medium", "Drive connector 5xx responses",
            f"502={errors.get('502', 0)} other5xx={errors.get('5xx_other', 0)}",
        ))
    if errors.get("409"):
        f.append(_finding("drive_409_conflict", "low", "Drive 409 conflicts", f"{errors['409']} conflict responses"))

    failed = int((cron.get("executions") or {}).get("failed") or 0)
    if failed:
        sev = "high" if failed >= 2 else "medium"
        sigs = ", ".join(f"{s['job_name']}×{s['count']} ({s['signature']})" for s in (cron.get("failure_samples") or [])[:3])
        f.append(_finding("cron_failures", sev, f"{failed} failed cron execution(s)", sigs or "see executions.db"))
    incidents = cron.get("incidents") or {}
    if incidents.get("open"):
        f.append(_finding(
            "cron_incidents_open", "medium", f"{incidents['open']} open cron incident(s)",
            ", ".join(f"{k}={v}" for k, v in (incidents.get("by_failure_type") or {}).items()),
        ))
    d_failed = int((cron.get("deliveries") or {}).get("failed") or 0)
    if d_failed:
        f.append(_finding("delivery_failures", "medium", f"{d_failed} failed cron deliver(y/ies)",
                          "; ".join(cron.get("delivery_error_samples") or []) or "see deliveries.db"))

    if tokens.get("provider_429"):
        f.append(_finding("provider_429", "medium", "LLM provider 429s", f"{tokens['provider_429']} run(s) rate-limited"))
    total_tokens = int(tokens.get("total_tokens") or 0)
    if total_tokens > TOKEN_DAILY_BUDGET:
        top = (tokens.get("per_job") or [{}])[0]
        f.append(_finding(
            "token_budget", "medium", f"Token spend {total_tokens / 1e6:.1f}M > {TOKEN_DAILY_BUDGET / 1e6:.0f}M/day budget",
            f"top: {top.get('job_name', 'n/a')} {int(top.get('total_tokens') or 0) / 1e6:.2f}M",
        ))
    if tokens.get("model_fallbacks"):
        f.append(_finding("model_fallbacks", "low", "LLM model fallbacks", f"{tokens['model_fallbacks']} run(s) off the modal model"))

    aging = kanban.get("aging") or {}
    if aging.get("over_7d"):
        f.append(_finding("kanban_aging_7d", "medium", f"{aging['over_7d']} ready/running/todo card(s) older than 7d",
                          f">48h={aging.get('over_48h', 0)}"))
    elif aging.get("over_48h"):
        f.append(_finding("kanban_aging_48h", "low", f"{aging['over_48h']} ready/running/todo card(s) older than 48h", ""))
    if kanban.get("running_expired_claim"):
        f.append(_finding("kanban_running_expired_claim", "medium", "Running card with expired claim",
                          ", ".join(str(x.get("id")) for x in kanban["running_expired_claim"][:3])))

    if mirror.get("pending_stale_count"):
        f.append(_finding(
            "stale_pending_mirror", "low", f"{mirror['pending_stale_count']} stale mirror pending/*.md (> {PENDING_STALE_HOURS:.0f}h)",
            ", ".join(x["file"] for x in (mirror.get("pending_stale") or [])[:3]),
        ))
    if mirror.get("untracked_count"):
        f.append(_finding(
            "untracked_mirror_files", "low", f"{mirror['untracked_count']} untracked file(s) in the Drive mirror",
            ", ".join(mirror.get("untracked_files") or [])[:120],
        ))

    for lock in locks.get("stale") or []:
        f.append(_finding(
            f"stale_lock:{lock['name']}", "medium", f"Stale lock {lock['name']}",
            f"held for {lock['age_seconds'] / 3600:.1f}h (holder pid {lock.get('pid') or 'n/a'})",
        ))

    growth = footprint.get("growth_bytes") or {}
    state_db_bytes = int(((footprint.get("files") or {}).get("state_db") or {}).get("bytes") or 0)
    state_growth = int(growth.get("state_db") or 0)
    if state_db_bytes > 500 * 1024 * 1024 or state_growth > 100 * 1024 * 1024:
        f.append(_finding(
            "state_db_growth", "medium", "state.db large / fast-growing",
            f"{_mb(state_db_bytes)} MB, +{_mb(state_growth)} MB vs previous snapshot",
        ))

    prev_hashes = snap.get("_prev_hashes") or {}
    for label, info in (hashes.get("files") or {}).items():
        prev = prev_hashes.get(label)
        if prev and info.get("sha256") and prev != info.get("sha256"):
            key = f"drift:{label}"
            sev = "medium" if label in ("config.yaml", "cron/jobs.json", "SOUL.md", "memories/MEMORY.md") else "low"
            f.append(_finding(key, sev, f"Drift: {label} changed", f"{prev[:12]} → {str(info.get('sha256'))[:12]}"))

    days_left = auth.get("refresh_days_left")
    if days_left is not None and days_left < REFRESH_WARN_DAYS:
        f.append(_finding(
            "auth_refresh_expiring", "high", "Nous refresh token expires within 7 days",
            f"refresh_expires_at={auth.get('refresh_expires_at')} ({days_left:.1f} d left)",
        ))
    for cred in auth.get("exhausted_credentials") or []:
        f.append(_finding(
            f"credential_exhausted:{cred['provider']}", "low",
            f"Credential pool '{cred['provider']}' is {cred['status']}",
            f"error_code={cred.get('error_code')}",
        ))

    gap = heartbeat.get("daily_gap_hours")
    if snap.get("mode") == "daily" and gap is not None and gap > HEARTBEAT_GAP_HOURS and heartbeat.get("last_successful_daily_utc"):
        f.append(_finding(
            "heartbeat_gap", "high", f"No successful daily report for {gap:.1f}h",
            f"last_successful_daily_utc={heartbeat.get('last_successful_daily_utc')}",
        ))

    health = snap.get("health_scan") or {}
    if isinstance(health, dict) and not health.get("disabled") and not health.get("error"):
        missing = health.get("binaries_missing") or []
        if missing:
            more = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
            f.append(_finding(
                "health_binaries_missing", "high", "Required binaries missing from PATH",
                ", ".join(missing[:8]) + more,
            ))
        scan_errors = health.get("scan_errors") or {}
        if scan_errors:
            f.append(_finding(
                "health_scan_errors", "medium", "Health scan checks failed",
                ", ".join(f"{k}: {v}" for k, v in sorted(scan_errors.items())[:4]),
            ))
        syntax = health.get("script_syntax_failures") or []
        if syntax:
            f.append(_finding(
                "health_script_syntax", "medium", "Cron scripts with syntax errors",
                ", ".join(syntax[:8]),
            ))
        if health.get("cron_doctor_findings"):
            unverified = health.get("cron_unverified_delivery") or []
            f.append(_finding(
                "health_cron_doctor", "medium", "Cron doctor reports findings",
                "unverified delivery jobs: " + (", ".join(unverified[:6]) or "n/a"),
            ))
        if health.get("install_drift_warning"):
            f.append(_finding(
                "health_install_drift", "low", "Hermes install drift warning",
                "`hermes tools list` reported 'install out of sync' — rebuild the install artifact",
            ))
    return f


def apply_issue_ledger(day: str, findings: list[dict[str, Any]], known: dict[str, str],
                       state: dict[str, Any], *, update: bool = True) -> tuple[dict[str, Any], dict[str, Any]]:
    """Tag each finding NEW / OPEN (Nw) / REGRESSED / SUPPRESSED and resolve vanished issues."""
    state = state if isinstance(state, dict) else {}
    issues: dict[str, Any] = state.get("issues") if isinstance(state.get("issues"), dict) else {}
    day_dt = day_start(day)
    updated_day = state.get("updated_day")
    can_update = update and (not updated_day or day >= updated_day)
    ledger: dict[str, Any] = {"new": [], "open": [], "regressed": [], "resolved": [], "suppressed": []}
    present: set[str] = set()
    new_issues: dict[str, Any] = {k: dict(v) for k, v in issues.items() if isinstance(v, dict)}

    for finding in findings:
        key = finding["key"]
        present.add(key)
        prev = issues.get(key) if isinstance(issues.get(key), dict) else None
        first_seen = (prev or {}).get("first_seen") or day
        try:
            weeks_open = max(1, int((day_dt - day_start(first_seen)).days // 7) + 1)
        except ValueError:
            weeks_open = 1
        if key in known:
            status = "SUPPRESSED"
        elif prev is None or first_seen == day:
            status = "NEW"
        elif prev.get("resolved_day") and str(prev["resolved_day"]) < day:
            status = "REGRESSED"
        else:
            status = "OPEN"
        record = {
            "key": key,
            "title": finding["title"],
            "detail": finding["detail"],
            "severity": finding["severity"],
            "first_seen": first_seen,
            "last_seen": day,
            "weeks_open": weeks_open,
            "status": status,
            "label": "SUPPRESSED" if status == "SUPPRESSED" else (f"OPEN ({weeks_open}w)" if status == "OPEN" else status),
            "suppressed": status == "SUPPRESSED",
            "suppress_reason": known.get(key, ""),
            "occurrences": int((prev or {}).get("occurrences") or 0) + (1 if (prev or {}).get("last_seen") != day else 0),
            "resolved_day": None if status != "SUPPRESSED" else (prev or {}).get("resolved_day"),
        }
        if prev is None:
            record["occurrences"] = 1
        new_issues[key] = record
        bucket = {"NEW": "new", "OPEN": "open", "REGRESSED": "regressed", "SUPPRESSED": "suppressed"}[status]
        ledger[bucket].append({
            "key": key, "label": record["label"], "severity": finding["severity"],
            "title": finding["title"], "detail": finding["detail"], "weeks_open": weeks_open,
        })

    for key, prev in list(new_issues.items()):
        if key in present:
            continue
        if not isinstance(prev, dict):
            new_issues.pop(key, None)
            continue
        if prev.get("last_seen") == day:
            continue
        if not prev.get("resolved_day"):
            prev = dict(prev)
            prev["resolved_day"] = day
            prev["status"] = "RESOLVED"
            prev["label"] = "RESOLVED"
            new_issues[key] = prev
        resolved_day = parse_iso(prev.get("resolved_day"))
        if resolved_day and (day_dt - resolved_day).days > ISSUE_RESOLVED_KEEP_DAYS:
            new_issues.pop(key, None)
            continue
        if prev.get("resolved_day") == day:
            ledger["resolved"].append({
                "key": key, "label": "RESOLVED", "severity": prev.get("severity", "low"),
                "title": prev.get("title", ""), "detail": prev.get("detail", ""),
                "weeks_open": prev.get("weeks_open", 1),
            })

    out_state = {
        "schema": ISSUE_STATE_SCHEMA,
        "updated_day": day if can_update else updated_day,
        "updated_at_utc": _iso(_now_utc()) if can_update else state.get("updated_at_utc"),
        "issues": new_issues,
    }
    ledger["counts"] = {k: len(v) for k, v in ledger.items() if isinstance(v, list)}
    return ledger, out_state


# ---------------------------------------------------------------- snapshot assembly


def _prev_snapshot(day: str) -> Optional[dict[str, Any]]:
    """Most recent snapshot strictly before ``day``."""
    directory = snapshots_dir()
    if not directory.is_dir():
        return None
    candidates = []
    for path in directory.glob("*.json"):
        stem = path.stem
        if len(stem) != 10 or stem.startswith("weekly_diff_"):
            continue
        try:
            datetime.strptime(stem, "%Y-%m-%d")
        except ValueError:
            continue
        if stem < day:
            candidates.append(stem)
    if not candidates:
        return None
    return read_json(directory / f"{max(candidates)}.json", None)


def _guard(label: str, fn: Callable[[], Any], fallback: Any, errors: list[str]) -> Any:
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 — a broken source must never kill the report
        errors.append(f"{label}: {type(exc).__name__}: {exc}")
        return fallback


def build_anomalies(snap: dict[str, Any]) -> list[str]:
    """Concise threshold breaches (the anomaly line delivered with the daily report)."""
    out: list[str] = []
    quota = snap["quota"]
    circuit = snap["circuit"]
    cron = snap["cron"]
    tokens = snap["tokens"]
    locks = snap["locks"]
    auth = snap["auth"]
    errors = quota.get("errors") or {}
    pct = float(quota.get("pct_used") or 0.0)
    if errors.get("429") or pct >= 100:
        out.append(
            f"quota exhausted ({errors.get('429', 0)}× 429/DAILY_LIMIT_REACHED, ledger "
            f"{quota.get('billable_calls')}/{quota.get('daily_limit')} = {pct}%, "
            f"UNATTRIBUTED {quota.get('unattributed')})"
        )
    elif pct >= QUOTA_WARN_PCT:
        out.append(f"quota {pct}% ≥ {QUOTA_WARN_PCT:.0f}% ({quota.get('billable_calls')}/{quota.get('daily_limit')})")
    if circuit.get("open"):
        out.append(f"circuit tripped (open_until {circuit.get('open_until_utc')})")
    failed = int((cron.get("executions") or {}).get("failed") or 0)
    if failed >= 2:
        out.append(f"{failed} cron failures")
    if locks.get("stale_count"):
        out.append(f"{locks['stale_count']} stale lock(s): " + ", ".join(l["name"] for l in locks["stale"][:3]))
    total_tokens = int(tokens.get("total_tokens") or 0)
    if total_tokens > TOKEN_DAILY_BUDGET:
        out.append(f"tokens {total_tokens / 1e6:.1f}M > {TOKEN_DAILY_BUDGET / 1e6:.0f}M/day")
    days_left = auth.get("refresh_days_left")
    if days_left is not None and days_left < REFRESH_WARN_DAYS:
        out.append(f"Nous refresh token expires in {days_left:.1f}d (< {REFRESH_WARN_DAYS:.0f}d)")
    live = snap.get("live_quota") or {}
    if live and live.get("utc_day") != snap.get("day") and float(live.get("pct_used") or 0.0) >= QUOTA_WARN_PCT:
        out.append(f"live quota {live.get('pct_used')}% today so far ({live.get('billable_calls')}/{live.get('daily_limit')})")
    health = snap.get("health_scan") or {}
    if isinstance(health, dict) and not health.get("disabled") and not health.get("error"):
        missing = health.get("binaries_missing") or []
        if missing:
            out.append(f"missing binaries: {', '.join(missing[:4])}")
        if health.get("scan_errors"):
            out.append("health scan errors: " + ", ".join(sorted(health["scan_errors"])))
        if health.get("script_syntax_failures"):
            out.append("script syntax failures: " + ", ".join(health["script_syntax_failures"][:3]))
        if health.get("cron_doctor_findings"):
            out.append(
                f"cron doctor findings ({len(health.get('cron_unverified_delivery') or [])} unverified delivery)"
            )
    return out


def collect_daily(day: str, *, reconcile: bool = True, now: Optional[datetime] = None,
                  update_state: bool = True) -> dict[str, Any]:
    """Collect one UTC day from local sources. Returns the snapshot dict (with ``_markdown``)."""
    now = now or _now_utc()
    errors: list[str] = []
    reconcile_info: dict[str, Any] = {"ran": False}
    if reconcile:
        def _do_reconcile() -> dict[str, Any]:
            import quota_guard as qg
            res = qg.reconcile_agent_calls(day)
            return {
                "ran": True, "scanned_calls": res.get("scanned_calls"),
                "inserted": res.get("inserted"), "already_present": res.get("already_present"),
                "quota_errors": res.get("quota_errors"),
            }
        reconcile_info = _guard("reconcile", _do_reconcile, {"ran": False}, errors)

    prev = _prev_snapshot(day)
    snap: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": "daily",
        "day": day,
        "generated_at_utc": _iso(now),
        "display_label": display_label(day),
        "reconcile": reconcile_info,
        "quota": _guard("quota", lambda: collect_quota(day), {"error": "collector failed"}, errors),
        "circuit": _guard("circuit", lambda: collect_circuit(day), {"error": "collector failed"}, errors),
        "live_quota": _guard("live_quota", lambda: collect_live_quota(now), {}, errors),
        "cron": _guard("cron", lambda: collect_cron(day), {"error": "collector failed"}, errors),
        "tokens": _guard("tokens", lambda: collect_tokens(day), {"error": "collector failed"}, errors),
        "kanban": _guard("kanban", lambda: collect_kanban(day, now), {"error": "collector failed"}, errors),
        "mirror": _guard("mirror", lambda: collect_mirror(day, now), {"error": "collector failed"}, errors),
        "locks": _guard("locks", lambda: collect_locks(day, now), {"error": "collector failed"}, errors),
        "footprint": _guard("footprint", lambda: collect_footprint(prev), {"error": "collector failed"}, errors),
        "hashes": _guard("hashes", collect_hashes, {"files": {}}, errors),
        "auth": _guard("auth", lambda: collect_auth(day, now), {"present": False}, errors),
        "heartbeat": _guard("heartbeat", lambda: collect_heartbeat(day, now, "daily"), {}, errors),
        "health_scan": _guard("health_scan", collect_health_scan, {"error": "collector failed"}, errors),
        "collector_errors": errors,
    }
    snap["_prev_hashes"] = {
        label: info.get("sha256")
        for label, info in (((prev or {}).get("hashes") or {}).get("files") or {}).items()
        if isinstance(info, dict) and info.get("sha256")
    }
    findings = _guard("findings", lambda: build_findings(snap), [], errors)
    snap["findings"] = findings
    snap["anomalies"] = build_anomalies(snap)

    known = load_known_issues()
    state = read_json(issue_state_path(), {}) or {}
    ledger, new_state = apply_issue_ledger(day, findings, known, state, update=update_state)
    snap["issues"] = ledger
    snap["_issue_state"] = new_state
    snap["_known_issues"] = known
    snap["_markdown"] = render_daily(snap)
    snap.pop("_prev_hashes", None)
    return snap


# ---------------------------------------------------------------- rendering


def _fmt_tokens(n: Any) -> str:
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return "0"
    if n >= 1e6:
        return f"{n / 1e6:.2f}M"
    if n >= 1e3:
        return f"{n / 1e3:.1f}k"
    return str(int(n))


def _fmt_mb(mb: Any) -> str:
    if mb is None:
        return "n/a"
    return f"{float(mb):.1f} MB"


def render_daily(snap: dict[str, Any]) -> str:
    quota = snap.get("quota") or {}
    circuit = snap.get("circuit") or {}
    cron = snap.get("cron") or {}
    tokens = snap.get("tokens") or {}
    kanban = snap.get("kanban") or {}
    mirror = snap.get("mirror") or {}
    locks = snap.get("locks") or {}
    footprint = snap.get("footprint") or {}
    hashes = snap.get("hashes") or {}
    auth = snap.get("auth") or {}
    heartbeat = snap.get("heartbeat") or {}
    issues = snap.get("issues") or {}
    errors = quota.get("errors") or {}
    execs = cron.get("executions") or {}
    deliveries = cron.get("deliveries") or {}
    incidents = cron.get("incidents") or {}
    counts = kanban.get("counts") or {}
    aging = kanban.get("aging") or {}

    lines: list[str] = []
    lines.append(f"### System Report — {snap['display_label']}")
    anomalies = snap.get("anomalies") or []
    if anomalies:
        lines.append("**Anomalies:** ⚠ " + " · ".join(anomalies))
    else:
        lines.append("**Anomalies:** none — all thresholds green")

    limit = quota.get("daily_limit") or 0
    callers = quota.get("callers") or []
    caller_bits = " · ".join(f"{c['label']} {c['calls']}" + (f" ({c['errors']} err)" if c.get("errors") else "") for c in callers[:MAX_CALLER_ROWS])
    if len(callers) > MAX_CALLER_ROWS:
        caller_bits += f" · +{len(callers) - MAX_CALLER_ROWS} more"
    by_type = quota.get("by_caller_type") or {}
    type_bits = " · ".join(f"{k} {v}" for k, v in sorted(by_type.items(), key=lambda kv: -kv[1]))
    lat = quota.get("latency_ms") or {}
    lines.append("")
    lines.append(f"**Drive quota** ({DRIVE_CONNECTOR}, {limit}/day, resets 00:00 UTC)")
    lat_txt = (
        f"p50 {lat.get('p50')} ms · p95 {lat.get('p95')} ms (n={lat.get('samples')})"
        if lat.get("samples") else "latency n/a (no script-side samples)"
    )
    lines.append(
        f"- {quota.get('billable_calls', 0)}/{limit} calls ({quota.get('pct_used', 0)}%) · OK {(quota.get('by_status') or {}).get('OK', 0)} · "
        f"429 {errors.get('429', 0)} · 502 {errors.get('502', 0)} · 409 {errors.get('409', 0)} · "
        f"other {errors.get('5xx_other', 0) + errors.get('other', 0)} · skipped {sum((quota.get('skipped') or {}).values())} · "
        f"retries {quota.get('retries', 0)} · {lat_txt}"
    )
    lines.append(f"- by caller: {caller_bits or 'none'}" + (f" · types: {type_bits}" if type_bits else ""))
    if quota.get("unattributed") is not None:
        lines.append(
            f"- **UNATTRIBUTED**: {quota['unattributed']} calls ({limit} cap − {quota.get('billable_calls', 0)} ledger) — "
            f"{quota.get('unattributed_reason')} → reconcile monthly at portal.nousresearch.com/billing"
        )
    else:
        lines.append(f"- UNATTRIBUTED: n/a — {quota.get('unattributed_reason')}")
    state_txt = "OPEN" if circuit.get("open") else "CLOSED"
    lines.append(
        f"- circuit: {state_txt} · trips today {circuit.get('times_tripped_today', 0)} (all-time {circuit.get('times_tripped_total', 0)}) · "
        f"warns today {circuit.get('warns_today', 0)} · open_until {circuit.get('open_until_utc') or '—'}"
    )
    live = snap.get("live_quota") or {}
    if live.get("utc_day"):
        tag = "live now" if live.get("utc_day") != snap.get("day") else "today so far"
        lines.append(
            f"- {tag} ({live.get('utc_now')}): {live.get('billable_calls')}/{live.get('daily_limit')} "
            f"({live.get('pct_used')}%) · circuit {'OPEN' if live.get('circuit_open') else 'CLOSED'}"
        )

    lines.append("")
    lines.append("**Cron** (executions.db + deliveries.db + usage_audit.jsonl)")
    silent_pct = f"{tokens.get('silent_ratio', 0) * 100:.0f}%" if tokens.get("silent_ratio") is not None else "n/a"
    lines.append(
        f"- completed {execs.get('completed', 0)} · failed {execs.get('failed', 0)} · silent {tokens.get('silent_runs', 0)}/{tokens.get('runs', 0)} ({silent_pct}) · "
        f"skipped/missed {execs.get('skipped', 0)} · deliveries {deliveries.get('delivered', 0)} ok / {deliveries.get('failed', 0)} failed"
    )
    samples = cron.get("failure_samples") or []
    if samples:
        lines.append("- failures: " + " · ".join(f"{s['job_name']}×{s['count']} ({s['signature']})" for s in samples[:4]))
    inc_bits = ", ".join(f"{k} {v}" for k, v in sorted((incidents.get("by_failure_type") or {}).items())) or "none"
    lines.append(
        f"- incidents touched today {incidents.get('touched_today', 0)} (open {incidents.get('open', 0)}, resolved {incidents.get('resolved', 0)}; {inc_bits})"
    )

    lines.append("")
    lines.append(
        f"**Tokens** — {_fmt_tokens(tokens.get('total_tokens'))} total "
        f"(prompt {_fmt_tokens(tokens.get('prompt_tokens'))} / completion {_fmt_tokens(tokens.get('completion_tokens'))}) · "
        f"provider errors {tokens.get('provider_errors', 0)} · provider 429 {tokens.get('provider_429', 0)} · "
        f"model fallbacks {tokens.get('model_fallbacks', 0)} · avg {tokens.get('avg_duration_ms') or 0} ms"
    )
    top_jobs = tokens.get("per_job") or []
    if top_jobs:
        lines.append("- per job: " + " · ".join(f"{j['job_name']} {_fmt_tokens(j['total_tokens'])}" for j in top_jobs[:5]))

    status_bits = " · ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    lines.append("")
    lines.append(
        f"**Kanban** — {status_bits or 'no tasks'} · aging (ready/running/todo, as of {kanban.get('as_of_utc', 'n/a')}): "
        f">48h {aging.get('over_48h', 0)} · >7d {aging.get('over_7d', 0)}"
    )

    files = footprint.get("files") or {}
    dirs = footprint.get("dirs") or {}
    growth = footprint.get("growth_mb") or {}
    state_mb = (files.get("state_db") or {}).get("mb")
    growth_txt = f"{growth['state_db']:+.1f} MB" if "state_db" in growth else "n/a"
    lines.append("")
    lines.append(
        f"**Mirror & hygiene** — tracked {mirror.get('tracked_files', 0)} · untracked {mirror.get('untracked_count', 0)} · "
        f"pending>{PENDING_STALE_HOURS:.0f}h {mirror.get('pending_stale_count', 0)} · stale locks {locks.get('stale_count', 0)} "
        f"({locks.get('held_count', 0)} held / {locks.get('total', 0)} files)"
    )
    lines.append(
        f"- footprint: state.db {_fmt_mb(state_mb)} ({growth_txt} vs prev) · kanban.db {_fmt_mb((files.get('kanban_db') or {}).get('mb'))} · "
        f"executions.db {_fmt_mb((files.get('executions_db') or {}).get('mb'))} · deliveries.db {_fmt_mb((files.get('deliveries_db') or {}).get('mb'))} · "
        f"usage_audit {_fmt_mb((files.get('usage_audit') or {}).get('mb'))} · logs {_fmt_mb((dirs.get('logs') or {}).get('mb'))} "
        f"({(dirs.get('logs') or {}).get('files', 0)} files) · hermes_one/logs {_fmt_mb((dirs.get('hermes_one_logs') or {}).get('mb'))}"
    )

    hash_files = hashes.get("files") or {}
    hash_bits = " · ".join(f"{label.split('/')[-1] if label.startswith('skills/') else label} {info.get('short') or 'missing'}" for label, info in hash_files.items() if not label.startswith("skills/"))
    changed = [k for k in (issues.get("drift_keys") or [])]
    changed_issues = [i["key"][6:] for i in (issues.get("new") or []) + (issues.get("open") or []) if i["key"].startswith("drift:")]
    days_left = auth.get("refresh_days_left")
    auth_bits = "n/a"
    if auth.get("present"):
        acc = "expired" if auth.get("access_expired") else f"valid {auth.get('access_minutes_left')} min"
        ref = f"refresh in {days_left:.1f} d" if days_left is not None else "refresh n/a"
        pool_bits = []
        other_pool = 0
        for name, info in (auth.get("pool") or {}).items():
            statuses = {k: v for k, v in (info.get("statuses") or {}).items() if k != "unset"}
            if statuses:
                pool_bits.append(f"{name} {'/'.join(f'{k}×{v}' for k, v in sorted(statuses.items()))}")
            else:
                other_pool += 1
        pool = ", ".join(pool_bits) + (f" (+{other_pool} unset)" if other_pool else "")
        auth_bits = f"{auth.get('provider')} {auth.get('auth_method')} · access {acc} · {ref} · pool: {pool or 'n/a'}"
    lines.append("")
    lines.append(f"**Drift & auth** — {hash_bits} · drive skills {hashes.get('drive_skill_count', 0)}" + (f" · changed: {', '.join(changed_issues)}" if changed_issues else " · changed: none"))
    lines.append(f"- auth: {auth_bits}")

    health = snap.get("health_scan") or {}
    if isinstance(health, dict) and health:
        lines.append("")
        if health.get("error"):
            lines.append(f"**Health scan** — collector failed: {_short(health.get('error'), 80)}")
        elif health.get("disabled"):
            lines.append("**Health scan** — disabled (SYSTEM_REPORT_HEALTH_SCAN=0)")
        else:
            missing = health.get("binaries_missing") or []
            miss_txt = f" (missing: {', '.join(missing)})" if missing else ""
            lines.append(
                f"**Health scan** — toolsets {health.get('toolsets_enabled', 0)}/{health.get('toolsets_total', 0)} · "
                f"binaries {health.get('binaries_on_path', 0)}/{health.get('binaries_required', 0)} on PATH{miss_txt} · "
                f"skills {health.get('skills_enabled', 0)} · plugins {health.get('plugins_enabled', 0)} enabled/"
                f"{health.get('plugins_not_enabled', 0)} off · MCP {health.get('mcp_servers', 0)} · "
                f"scripts {health.get('scripts_total', 0)} (syntax fail "
                f"{len(health.get('script_syntax_failures') or [])})"
            )
            last_status = health.get("cron_last_status") or {}
            status_txt = " · ".join(f"{k} {v}" for k, v in sorted(last_status.items())) or "n/a"
            unverified = health.get("cron_unverified_delivery") or []
            lines.append(
                f"- cron {health.get('cron_enabled', 0)}/{health.get('cron_jobs', 0)} enabled · "
                f"doctor {'findings' if health.get('cron_doctor_findings') else 'clean'} · "
                f"unverified delivery: {', '.join(unverified) or 'none'} · last statuses: {status_txt}"
            )
            cached = health.get("connectors_cached") or []
            cached_txt = ", ".join(f"{c.get('name')} {c.get('cached_tools')}" for c in cached) or "none"
            bits = []
            for o in (health.get("connectors_observed") or [])[:3]:
                non_ok = o.get("non_ok") or {}
                non_txt = (" (" + ", ".join("%s %s" % (k, v) for k, v in sorted(non_ok.items())) + ")") if non_ok else ""
                bits.append("%s %s/%s OK%s" % (o.get("name"), o.get("ok"), o.get("calls"), non_txt))
            pkg = health.get("packages") or {}
            lines.append(
                f"- connectors cached: {cached_txt}"
                + (f" · last 24h: {'; '.join(bits)}" if bits else "")
                + f" · packages python {pkg.get('python', 0)} / system {pkg.get('system', 0)} / "
                  f"npm {pkg.get('npm_global_overlay', 0)}"
            )

    counts_i = issues.get("counts") or {}
    lines.append("")
    lines.append(
        f"**Issues** — NEW {counts_i.get('new', 0)} · OPEN {counts_i.get('open', 0)} · REGRESSED {counts_i.get('regressed', 0)} · "
        f"RESOLVED {counts_i.get('resolved', 0)} · SUPPRESSED {counts_i.get('suppressed', 0)}"
    )
    issue_rows = (issues.get("new") or []) + (issues.get("regressed") or []) + (issues.get("open") or []) + (issues.get("resolved") or [])
    for item in issue_rows[:6]:
        detail = f" — {_short(item['detail'], 70)}" if item.get("detail") else ""
        lines.append(f"- {item['label']} `{item['key']}` ({item['severity']}): {item['title']}{detail}")
    if len(issue_rows) > 6:
        lines.append(f"- +{len(issue_rows) - 6} more in the snapshot JSON")
    for item in (issues.get("suppressed") or [])[:3]:
        lines.append(f"- SUPPRESSED `{item['key']}`: {item['title']}")

    if snap.get("collector_errors"):
        lines.append("")
        lines.append("**Collector errors:** " + "; ".join(_short(e, 100) for e in snap["collector_errors"]))

    hb_last = heartbeat.get("last_successful_daily_utc")
    lines.append("")
    lines.append(
        f"*Heartbeat: last successful daily {hb_last or 'never'} (gap {heartbeat.get('daily_gap_hours') if heartbeat.get('daily_gap_hours') is not None else 'n/a'}h) · "
        f"weekly {heartbeat.get('last_successful_weekly_utc') or 'never'} · snapshot reports/snapshots/{snap['day']}.json · 0 Drive calls, 0 LLM tokens*"
    )
    lines.append("")
    lines.append("---")
    lines.append(f"**Visibility Boundary:** {VISIBILITY_BOUNDARY}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- daily driver


def run_daily(day: str, *, reconcile: bool = True, dry_run: bool = False,
              now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or _now_utc()
    snap = collect_daily(day, reconcile=reconcile, now=now, update_state=not dry_run)
    markdown = snap.pop("_markdown")
    issue_state = snap.pop("_issue_state", None)
    known = snap.pop("_known_issues", None)
    snap["known_issues"] = sorted(known.keys()) if known else []
    if not dry_run:
        atomic_write_json(snapshots_dir() / f"{day}.json", snap)
        atomic_write_text(daily_dir() / f"daily_system_{day}.md", markdown)
        if issue_state is not None:
            atomic_write_json(issue_state_path(), issue_state, mode=0o600)
        snap["heartbeat_after"] = write_heartbeat(day, now, "daily")
    snap["_markdown"] = markdown
    return snap


# ---------------------------------------------------------------- weekly diff


def _metric(summary: dict[str, Any]) -> dict[str, Any]:
    return summary


def _load_snapshots(days: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for day in days:
        data = read_json(snapshots_dir() / f"{day}.json", None)
        if isinstance(data, dict):
            out[day] = data
    return out


def _delta(cur: Optional[float], base: Optional[float]) -> dict[str, Any]:
    if cur is None:
        return {"current": None, "baseline": base, "delta_pct": None, "trend": "unknown"}
    if base is None:
        return {"current": cur, "baseline": None, "delta_pct": None, "trend": "no-baseline"}
    if base == 0:
        pct = None if cur == 0 else 100.0
        trend = "flat" if cur == 0 else "up"
        return {"current": cur, "baseline": base, "delta_pct": pct, "trend": trend}
    pct = round((cur - base) / base * 100.0, 1)
    trend = "flat" if abs(pct) < 5.0 else ("up" if pct > 0 else "down")
    return {"current": cur, "baseline": base, "delta_pct": pct, "trend": trend}


def _sum_metric(snaps: list[dict[str, Any]], getter: Callable[[dict[str, Any]], Optional[float]]) -> Optional[float]:
    vals = [getter(s) for s in snaps]
    vals = [float(v) for v in vals if v is not None]
    return sum(vals) if vals else None


def _avg_metric(snaps: list[dict[str, Any]], getter: Callable[[dict[str, Any]], Optional[float]]) -> Optional[float]:
    vals = [getter(s) for s in snaps]
    vals = [float(v) for v in vals if v is not None]
    return round(sum(vals) / len(vals), 3) if vals else None


def _last_metric(snaps: list[dict[str, Any]], getter: Callable[[dict[str, Any]], Optional[float]]) -> Optional[float]:
    for snap in reversed(snaps):
        val = getter(snap)
        if val is not None:
            return float(val)
    return None


def _score_color(status: str) -> str:
    return status


def build_weekly_diff(day: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or _now_utc()
    end = day_start(day)
    current_days = [(end - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
    baseline_days = [(end - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(13, 6, -1)]
    current = _load_snapshots(current_days)
    baseline = _load_snapshots(baseline_days)
    cur_snaps = [current[d] for d in current_days if d in current]
    base_snaps = [baseline[d] for d in baseline_days if d in baseline]

    def q_err(code: str) -> Callable[[dict[str, Any]], Optional[float]]:
        return lambda s: (((s.get("quota") or {}).get("errors") or {}).get(code))

    metrics: dict[str, Any] = {}
    specs: dict[str, tuple[str, Callable[[dict[str, Any]], Optional[float]]]] = {
        "drive_calls": ("sum", lambda s: (s.get("quota") or {}).get("billable_calls")),
        "drive_429": ("sum", q_err("429")),
        "drive_502": ("sum", q_err("502")),
        "drive_409": ("sum", q_err("409")),
        "drive_other_errors": ("sum", lambda s: sum(((s.get("quota") or {}).get("errors") or {}).get(k, 0) for k in ("5xx_other", "other"))),
        "skipped_quota": ("sum", lambda s: sum(((s.get("quota") or {}).get("skipped") or {}).values())),
        "drive_pct_max": ("max", lambda s: (s.get("quota") or {}).get("pct_used")),
        "cron_completed": ("sum", lambda s: ((s.get("cron") or {}).get("executions") or {}).get("completed")),
        "cron_failed": ("sum", lambda s: ((s.get("cron") or {}).get("executions") or {}).get("failed")),
        "delivery_failed": ("sum", lambda s: ((s.get("cron") or {}).get("deliveries") or {}).get("failed")),
        "incidents_open": ("max", lambda s: ((s.get("cron") or {}).get("incidents") or {}).get("open")),
        "tokens_total": ("sum", lambda s: (s.get("tokens") or {}).get("total_tokens")),
        "tokens_max_day": ("max", lambda s: (s.get("tokens") or {}).get("total_tokens")),
        "silent_ratio_avg": ("avg", lambda s: (s.get("tokens") or {}).get("silent_ratio")),
        "provider_429": ("sum", lambda s: (s.get("tokens") or {}).get("provider_429")),
        "provider_errors": ("sum", lambda s: (s.get("tokens") or {}).get("provider_errors")),
        "kanban_ready_last": ("last", lambda s: ((s.get("kanban") or {}).get("counts") or {}).get("ready")),
        "kanban_aging_48h_last": ("last", lambda s: ((s.get("kanban") or {}).get("aging") or {}).get("over_48h")),
        "kanban_aging_7d_last": ("last", lambda s: ((s.get("kanban") or {}).get("aging") or {}).get("over_7d")),
        "mirror_pending_stale_last": ("last", lambda s: (s.get("mirror") or {}).get("pending_stale_count")),
        "mirror_untracked_last": ("last", lambda s: (s.get("mirror") or {}).get("untracked_count")),
        "stale_locks_last": ("last", lambda s: (s.get("locks") or {}).get("stale_count")),
        "state_db_mb_last": ("last", lambda s: (((s.get("footprint") or {}).get("files") or {}).get("state_db") or {}).get("mb")),
        "logs_mb_last": ("last", lambda s: (((s.get("footprint") or {}).get("dirs") or {}).get("logs") or {}).get("mb")),
        "auth_refresh_days_left_last": ("last", lambda s: (s.get("auth") or {}).get("refresh_days_left")),
    }
    for name, (kind, getter) in specs.items():
        if kind == "sum":
            cur_v, base_v = _sum_metric(cur_snaps, getter), _sum_metric(base_snaps, getter)
        elif kind == "avg":
            cur_v, base_v = _avg_metric(cur_snaps, getter), _avg_metric(base_snaps, getter)
        elif kind == "max":
            cur_vals = [float(v) for v in (getter(s) for s in cur_snaps) if v is not None]
            base_vals = [float(v) for v in (getter(s) for s in base_snaps) if v is not None]
            cur_v = max(cur_vals) if cur_vals else None
            base_v = max(base_vals) if base_vals else None
        else:
            cur_v, base_v = _last_metric(cur_snaps, getter), _last_metric(base_snaps, getter)
        metrics[name] = _delta(cur_v, base_v)
        metrics[name]["kind"] = kind

    # DB / log growth rates (MB/day) from the current window's snapshots
    growth: dict[str, Any] = {}
    for key in ("state_db", "logs", "hermes_one_logs"):
        def _size(s: dict[str, Any], key: str = key) -> Optional[float]:
            fp = s.get("footprint") or {}
            if key in ("logs", "hermes_one_logs"):
                return ((fp.get("dirs") or {}).get(key) or {}).get("mb")
            return ((fp.get("files") or {}).get(key) or {}).get("mb")
        vals = [(d, _size(current[d])) for d in current_days if d in current and _size(current[d]) is not None]
        if len(vals) >= 2:
            days_span = max(1, (day_start(vals[-1][0]) - day_start(vals[0][0])).days)
            rate = round((vals[-1][1] - vals[0][1]) / days_span, 2)
            growth[key] = {"first_day": vals[0][0], "first_mb": vals[0][1], "last_day": vals[-1][0], "last_mb": vals[-1][1], "mb_per_day": rate}
        elif vals:
            growth[key] = {"first_day": vals[0][0], "first_mb": vals[0][1], "last_day": vals[0][0], "last_mb": vals[0][1], "mb_per_day": None}

    # Config / prompt hash changes across window + baseline
    all_days = baseline_days + current_days
    all_snaps = {**baseline, **current}
    hash_changes: list[dict[str, Any]] = []
    labels: set[str] = set()
    for snap in all_snaps.values():
        labels.update(((snap.get("hashes") or {}).get("files") or {}).keys())
    for label in sorted(labels):
        seen_hash: Optional[str] = None
        for d in all_days:
            snap = all_snaps.get(d)
            if not snap:
                continue
            digest = (((snap.get("hashes") or {}).get("files") or {}).get(label) or {}).get("sha256")
            if digest is None:
                continue
            if seen_hash is None:
                seen_hash = digest
            elif digest != seen_hash:
                hash_changes.append({"file": label, "from": seen_hash[:12], "to": digest[:12], "changed_on": d})
                seen_hash = digest

    # Issue ledger (from issue_state.json, authoritative; fall back to latest snapshot)
    state = read_json(issue_state_path(), {}) or {}
    issues_state = state.get("issues") if isinstance(state.get("issues"), dict) else {}
    if not issues_state and cur_snaps:
        issues_state = (cur_snaps[-1].get("issues") or {}).get("_raw") or {}
    issue_buckets: dict[str, list[dict[str, Any]]] = {"new": [], "open": [], "regressed": [], "resolved": [], "suppressed": []}
    for key, rec in sorted(issues_state.items()):
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or "")
        item = {
            "key": key, "title": rec.get("title", ""), "detail": rec.get("detail", ""),
            "severity": rec.get("severity", "low"), "first_seen": rec.get("first_seen"),
            "last_seen": rec.get("last_seen"), "weeks_open": rec.get("weeks_open", 1),
            "resolved_day": rec.get("resolved_day"), "suppress_reason": rec.get("suppress_reason", ""),
        }
        if status == "NEW":
            issue_buckets["new"].append(item)
        elif status == "REGRESSED":
            issue_buckets["regressed"].append(item)
        elif status == "SUPPRESSED":
            issue_buckets["suppressed"].append(item)
        elif status == "RESOLVED":
            issue_buckets["resolved"].append(item)
        else:
            item["label"] = f"OPEN ({item['weeks_open']}w)"
            issue_buckets["open"].append(item)

    # Scorecard (deterministic inputs + suggested colour)
    m = metrics
    scorecard: dict[str, Any] = {}

    days_exhausted = sum(1 for s in cur_snaps if (((s.get("quota") or {}).get("errors") or {}).get("429") or 0) > 0)
    max_pct = m["drive_pct_max"]["current"] or 0.0
    circuit_trips = sum(int((s.get("circuit") or {}).get("times_tripped_today") or 0) for s in cur_snaps)
    quota_color = "red" if (days_exhausted or circuit_trips or max_pct >= 100) else ("yellow" if max_pct >= QUOTA_WARN_PCT else "green")
    scorecard["quota"] = {
        "status": quota_color,
        "max_pct_used": max_pct, "days_exhausted": int(days_exhausted), "drive_429": int(m["drive_429"]["current"] or 0),
        "circuit_trips": int(circuit_trips),
        "reason": f"max {max_pct}% of daily cap, {int(days_exhausted)} day(s) with 429/DAILY_LIMIT_REACHED, {int(circuit_trips)} circuit trip(s)",
    }

    completed = int(m["cron_completed"]["current"] or 0)
    failed = int(m["cron_failed"]["current"] or 0)
    fail_rate = round(failed / (completed + failed), 4) if (completed + failed) else 0.0
    open_incidents = int(m["incidents_open"]["current"] or 0)
    delivery_failed = int(m["delivery_failed"]["current"] or 0)
    cron_color = "red" if (fail_rate > 0.05 or failed >= 5 or open_incidents > 0 or delivery_failed > 0) else ("yellow" if failed >= 1 else "green")
    scorecard["cron_reliability"] = {
        "status": cron_color,
        "completed": completed, "failed": failed, "failure_rate": fail_rate,
        "open_incidents": open_incidents, "delivery_failed": delivery_failed,
        "reason": f"{failed} failed of {completed + failed} runs ({fail_rate * 100:.1f}%), {open_incidents} open incident(s), {delivery_failed} delivery failure(s)",
    }

    max_day_tokens = int(m["tokens_max_day"]["current"] or 0)
    avg_day_tokens = int((m["tokens_total"]["current"] or 0) / max(1, len(cur_snaps)))
    token_color = "red" if max_day_tokens > 2 * TOKEN_DAILY_BUDGET else ("yellow" if max_day_tokens > TOKEN_DAILY_BUDGET else "green")
    scorecard["token_spend"] = {
        "status": token_color,
        "max_day_tokens": max_day_tokens, "avg_day_tokens": avg_day_tokens,
        "budget_per_day": TOKEN_DAILY_BUDGET,
        "provider_429": int(m["provider_429"]["current"] or 0),
        "reason": f"peak day {max_day_tokens / 1e6:.1f}M vs {TOKEN_DAILY_BUDGET / 1e6:.0f}M budget; avg {avg_day_tokens / 1e6:.1f}M/day",
    }

    pending_stale = int(m["mirror_pending_stale_last"]["current"] or 0)
    untracked = int(m["mirror_untracked_last"]["current"] or 0)
    aging_7d = int(m["kanban_aging_7d_last"]["current"] or 0)
    stale_locks = int(m["stale_locks_last"]["current"] or 0)
    mirror_color = "red" if (stale_locks > 0 or untracked > 20) else ("yellow" if (pending_stale > 0 or untracked > 0 or aging_7d > 10) else "green")
    scorecard["mirror_queue_hygiene"] = {
        "status": mirror_color,
        "pending_stale": pending_stale, "untracked": untracked, "kanban_aging_7d": aging_7d, "stale_locks": stale_locks,
        "reason": f"{pending_stale} stale pending file(s), {untracked} untracked mirror file(s), {aging_7d} card(s) >7d, {stale_locks} stale lock(s)",
    }

    core_drift = [h for h in hash_changes if not h["file"].startswith("skills/")]
    skill_drift = [h for h in hash_changes if h["file"].startswith("skills/")]
    refresh_days = m["auth_refresh_days_left_last"]["current"]
    auth_color = "red" if (refresh_days is not None and refresh_days < REFRESH_WARN_DAYS) else ("yellow" if core_drift else ("yellow" if skill_drift else "green"))
    scorecard["drift_auth"] = {
        "status": auth_color,
        "hash_changes": len(hash_changes), "core_hash_changes": len(core_drift), "skill_hash_changes": len(skill_drift),
        "auth_refresh_days_left": refresh_days,
        "reason": f"{len(core_drift)} core + {len(skill_drift)} skill hash change(s); refresh token {refresh_days if refresh_days is not None else 'n/a'} d left",
    }

    state_mb = m["state_db_mb_last"]["current"] or 0.0
    state_rate = (growth.get("state_db") or {}).get("mb_per_day")
    logs_mb = m["logs_mb_last"]["current"] or 0.0
    disk_color = "red" if (state_mb > 500 or (state_rate is not None and state_rate > 100)) else ("yellow" if ((state_rate is not None and state_rate > 50) or logs_mb > 200) else "green")
    scorecard["disk_logs"] = {
        "status": disk_color,
        "state_db_mb": state_mb, "state_db_mb_per_day": state_rate, "logs_mb": logs_mb,
        "reason": f"state.db {state_mb:.1f} MB ({(state_rate if state_rate is not None else 'n/a')} MB/day), logs {logs_mb:.1f} MB",
    }

    diff: dict[str, Any] = {
        "schema": WEEKLY_SCHEMA,
        "day": day,
        "generated_at_utc": _iso(now),
        "window": {"current": current_days, "baseline": baseline_days},
        "snapshots_found": {"current": len(cur_snaps), "baseline": len(base_snaps)},
        "baseline_available": bool(base_snaps),
        "metrics": metrics,
        "growth_rates": growth,
        "hash_changes": hash_changes,
        "issues": issue_buckets,
        "scorecard": scorecard,
        "known_issues": sorted(load_known_issues().keys()),
        "anomalies": [a for s in cur_snaps for a in (s.get("anomalies") or [])][:20],
        "monthly_checklist_due_hint": "first Monday of the month (UTC day-of-month <= 07 and weekday == Mon)",
        "monthly_checklist": MONTHLY_CHECKLIST,
        "visibility_boundary": VISIBILITY_BOUNDARY,
        "notes": [] if base_snaps else [
            "No baseline snapshots (days -13..-7) exist yet — delta % is null; trends show 'no-baseline'. "
            "Deltas become meaningful after 14 days of daily snapshots."
        ],
    }
    return diff


def run_weekly_diff(day: str, *, dry_run: bool = False, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or _now_utc()
    diff = build_weekly_diff(day, now=now)
    if not dry_run:
        atomic_write_json(snapshots_dir() / f"weekly_diff_{day}.json", diff)
        write_heartbeat(day, now, "weekly")
    return diff


# ---------------------------------------------------------------- CLI


def _print_stdout(text: str) -> None:
    sys.stdout.write(text if text.endswith("\n") else text + "\n")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic system_report collector (0 LLM tokens, 0 connector calls)")
    ap.add_argument("--mode", choices=["daily", "weekly-diff"], default=os.environ.get("SYSTEM_REPORT_MODE", "daily"))
    ap.add_argument("--day", default=None, help="UTC day YYYY-MM-DD (default: today UTC)")
    ap.add_argument("--dry-run", action="store_true", help="print only; write no snapshot/report/heartbeat/state")
    ap.add_argument("--no-reconcile", action="store_true", help="skip quota_guard reconcile-agent-calls")
    ap.add_argument("--json", action="store_true", help="print the snapshot/diff JSON instead of Markdown")
    args = ap.parse_args(argv)

    now = _now_utc()
    if args.day:
        day = args.day
    elif args.mode == "daily":
        # The 09:00 UTC schedule reports the last COMPLETE UTC day (the quota day that just ended).
        day = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        day = now.strftime("%Y-%m-%d")
    try:
        valid_day(day)
    except ValueError:
        ap.error(f"--day must be YYYY-MM-DD (got {day!r})")

    if args.mode == "daily":
        snap = run_daily(day, reconcile=not args.no_reconcile, dry_run=args.dry_run, now=now)
        if args.json:
            _print_stdout(json.dumps(snap, indent=2, sort_keys=True, ensure_ascii=False))
        else:
            _print_stdout(snap["_markdown"])
        return 0

    diff = run_weekly_diff(day, dry_run=args.dry_run, now=now)
    if args.json:
        _print_stdout(json.dumps(diff, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        compact = json.dumps(diff, separators=(",", ":"), ensure_ascii=False)
        if len(compact) > 7000:
            compact = compact[:7000] + "…(truncated — read the file)"
        _print_stdout(
            f"WEEKLY_DIFF_PATH={snapshots_dir() / f'weekly_diff_{day}.json'}\n"
            f"snapshots_found={diff['snapshots_found']}\n"
            f"WEEKLY_DIFF_JSON={compact}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
