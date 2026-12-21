#!/usr/bin/env python3
"""Shared UTC connector-call ledger + quota circuit breaker.

Every outbound connector call (script-side directly, agent-side reconciled from
state.db) is recorded in one UTC-bucketed SQLite ledger so the shared daily
connector quota can be attributed and protected.

Files (override with env vars; tests point these at a temp dir):
  ledger  QUOTA_LEDGER_DB    (default /opt/data/state/connector_ledger.db)
  state   QUOTA_STATE_PATH   (default /opt/data/state/quota_circuit.json)
  config  QUOTA_CONFIG_PATH  (default /opt/data/state/quota_config.json)
  lock    QUOTA_LOCK_PATH    (default /opt/data/state/quota_guard.lock)
  events  QUOTA_EVENT_LOG    (default /opt/data/hermes_one/logs/quota_guard.log)

Thresholds (config file keys, env override in parentheses), default ceiling 1000:
  warn_pct 70      (QUOTA_WARN_PCT)       -> mark WARN; 1 warning per UTC day
  soft_stop_pct 85 (QUOTA_SOFT_STOP_PCT)  -> block low-priority sync only
  hard_stop_pct 100(QUOTA_HARD_STOP_PCT)  -> trip circuit breaker
  jitter_seconds 120 (QUOTA_JITTER_SECONDS)
  retention_days 60  (QUOTA_RETENTION_DAYS)
  max_5xx_retries 1  (QUOTA_MAX_5XX_RETRIES)

Any `429 DAILY_LIMIT_REACHED` response trips the circuit immediately for that
connector until the next 00:00 UTC (+ jitter). While open, `check()` returns
SKIPPED_QUOTA_CIRCUIT_OPEN (or SKIPPED_SOFT_STOP from the soft-stop threshold)
and callers make zero outbound calls. Alerts are deduplicated to one per UTC
day.

Ledger row schema (table `calls`):
  ts_utc, utc_day (YYYY-MM-DD), caller_job_id, caller_type (script|agent|manual),
  connector, op, status (OK|ERR|<http code>|SKIPPED_*), error_code, request_id,
  latency_ms, retry_count, dry_run, warn, source_key (unique, reconcile key)

Never log secrets, OAuth tokens, file contents or prompt payloads here.

CLI:
  quota_guard.py status [--connector googledrive] [--now ISO] [--text]
  quota_guard.py summary [--day YYYY-MM-DD] [--connector ...] [--now ISO]
  quota_guard.py trip --reason "..." [--connector ...] [--job-id ...] [--now ISO]
  quota_guard.py reset [--connector ...] [--clear-dedupe] [--now ISO]
  quota_guard.py reconcile-agent-calls --day YYYY-MM-DD [--db PATH] [--dry-run]
  quota_guard.py purge [--days N] [--now ISO]
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_LEDGER_DB = "/opt/data/state/connector_ledger.db"
DEFAULT_STATE_PATH = "/opt/data/state/quota_circuit.json"
DEFAULT_CONFIG_PATH = "/opt/data/state/quota_config.json"
DEFAULT_LOCK_PATH = "/opt/data/state/quota_guard.lock"
DEFAULT_EVENT_LOG = "/opt/data/hermes_one/logs/quota_guard.log"
DEFAULT_STATE_DB = "/opt/data/state.db"

DEFAULT_CONNECTOR = "googledrive"

DEFAULT_CONFIG: dict[str, Any] = {
    "daily_limit": 1000,
    "warn_pct": 70,
    "soft_stop_pct": 85,
    "hard_stop_pct": 100,
    "jitter_seconds": 120,
    "retention_days": 60,
    "max_5xx_retries": 1,
}

_ENV_CONFIG = {
    "QUOTA_DAILY_LIMIT": ("daily_limit", int),
    "QUOTA_WARN_PCT": ("warn_pct", int),
    "QUOTA_SOFT_STOP_PCT": ("soft_stop_pct", int),
    "QUOTA_HARD_STOP_PCT": ("hard_stop_pct", int),
    "QUOTA_JITTER_SECONDS": ("jitter_seconds", int),
    "QUOTA_RETENTION_DAYS": ("retention_days", int),
    "QUOTA_MAX_5XX_RETRIES": ("max_5xx_retries", int),
}

SKIPPED_QUOTA_CIRCUIT_OPEN = "SKIPPED_QUOTA_CIRCUIT_OPEN"
SKIPPED_CIRCUIT = SKIPPED_QUOTA_CIRCUIT_OPEN  # internal short alias
SKIPPED_SOFT_STOP = "SKIPPED_SOFT_STOP"

SCHEMA = """
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    utc_day TEXT NOT NULL,
    caller_job_id TEXT NOT NULL DEFAULT '',
    caller_type TEXT NOT NULL DEFAULT 'script',
    connector TEXT NOT NULL DEFAULT 'googledrive',
    op TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'OK',
    error_code TEXT,
    request_id TEXT,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    retry_count INTEGER NOT NULL DEFAULT 0,
    dry_run INTEGER NOT NULL DEFAULT 0,
    warn INTEGER NOT NULL DEFAULT 0,
    source_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_calls_day ON calls(utc_day, connector);
CREATE INDEX IF NOT EXISTS idx_calls_ts ON calls(ts_utc);
"""


# ---------------------------------------------------------------- paths / config

def ledger_db_path() -> Path:
    return Path(os.environ.get("QUOTA_LEDGER_DB", DEFAULT_LEDGER_DB))


def state_path() -> Path:
    return Path(os.environ.get("QUOTA_STATE_PATH", DEFAULT_STATE_PATH))


def config_path() -> Path:
    return Path(os.environ.get("QUOTA_CONFIG_PATH", DEFAULT_CONFIG_PATH))


def lock_path() -> Path:
    return Path(os.environ.get("QUOTA_LOCK_PATH", DEFAULT_LOCK_PATH))


def event_log_path() -> Path:
    return Path(os.environ.get("QUOTA_EVENT_LOG", DEFAULT_EVENT_LOG))


def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(config_path().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in DEFAULT_CONFIG:
                if key in data:
                    cfg[key] = data[key]
    except (OSError, ValueError):
        pass
    for env_name, (key, cast) in _ENV_CONFIG.items():
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        try:
            cfg[key] = cast(raw)
        except (TypeError, ValueError):
            pass
    for key in ("daily_limit", "warn_pct", "soft_stop_pct", "hard_stop_pct"):
        try:
            cfg[key] = int(cfg[key])
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]
    for key in ("jitter_seconds", "retention_days", "max_5xx_retries"):
        try:
            cfg[key] = max(0, int(cfg[key]))
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]
    if cfg["daily_limit"] <= 0:
        cfg["daily_limit"] = DEFAULT_CONFIG["daily_limit"]
    return cfg


def max_5xx_retries() -> int:
    try:
        return int(load_config().get("max_5xx_retries", 1))
    except Exception:  # noqa: BLE001
        return 1


def _limits(cfg: dict[str, Any]) -> tuple[int, int, int, int]:
    limit = int(cfg["daily_limit"])
    warn = int(limit * int(cfg["warn_pct"]) / 100)
    soft = int(limit * int(cfg["soft_stop_pct"]) / 100)
    hard = int(limit * int(cfg["hard_stop_pct"]) / 100)
    return limit, warn, soft, hard


# ---------------------------------------------------------------- time helpers

def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _now(now: Any = None) -> datetime:
    dt = _parse_dt(now) if now is not None else None
    return dt or datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_day(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).date().isoformat()


def _day_bounds(day: str) -> tuple[float, float]:
    d = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return d.timestamp(), (d + timedelta(days=1)).timestamp()


def next_reset_utc(now_dt: datetime, jitter_seconds: int = 120) -> datetime:
    d = now_dt.astimezone(timezone.utc).date() + timedelta(days=1)
    midnight = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    return midnight + timedelta(seconds=max(0, int(jitter_seconds)))


# ---------------------------------------------------------------- locking / state

class _Lock:
    """Exclusive advisory lock around ledger writes and circuit-state updates."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else lock_path()
        self._fh: Any = None

    def __enter__(self) -> "_Lock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+")
        fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def _fresh_state() -> dict[str, Any]:
    return {"version": 1, "connectors": {}}


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _fresh_state()
    if not isinstance(data, dict):
        return _fresh_state()
    if not isinstance(data.get("connectors"), dict):
        data["connectors"] = {}
    data.setdefault("version", 1)
    return data


def _save_state(state: dict[str, Any]) -> None:
    _atomic_write_json(state_path(), state)


def _conn_state(state: dict[str, Any], connector: str) -> dict[str, Any]:
    connectors = state.setdefault("connectors", {})
    entry = connectors.setdefault(connector, {})
    if not isinstance(entry, dict):
        entry = {}
        connectors[connector] = entry
    defaults = {
        "open": False,
        "opened_at_utc": None,
        "open_until_utc": None,
        "reason": None,
        "triggered_by": None,
        "closed_at_utc": None,
        "closed_reason": None,
        "warned_day": None,
        "alert_sent_day": None,
    }
    for key, value in defaults.items():
        entry.setdefault(key, value)
    return entry


def _log_event(line: str, now_dt: datetime) -> None:
    try:
        path = event_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:  # size-based rotation (2 MB x 5 gzip backups)
            import rotate_logs

            rotate_logs.maybe_rotate(path)
        except Exception:
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{_iso(now_dt)} {line}\n")
    except OSError:
        pass


def _sanitize(text: Any, limit: int = 160) -> str:
    s = " ".join(str(text or "").split())
    return s[:limit]


# ---------------------------------------------------------------- ledger DB

def _connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else ledger_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    return conn


def _count_calls(conn: sqlite3.Connection, day: str, connector: Optional[str] = None) -> int:
    sql = "SELECT COUNT(*) FROM calls WHERE utc_day = ? AND status NOT LIKE 'SKIPPED%'"
    params: list[Any] = [day]
    if connector:
        sql += " AND connector = ?"
        params.append(connector)
    return int(conn.execute(sql, params).fetchone()[0])


def _insert_skip(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    connector: str,
    op: Optional[str],
    decision: str,
    job_id: str,
    caller_type: str,
    error_code: Optional[str],
    dry_run: bool,
) -> None:
    conn.execute(
        "INSERT INTO calls (ts_utc, utc_day, caller_job_id, caller_type, connector, op, status, "
        "error_code, request_id, latency_ms, retry_count, dry_run, warn, source_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 0, ?, 0, NULL)",
        (
            _iso(now_dt),
            utc_day(now_dt),
            job_id or "",
            caller_type or "script",
            connector,
            op or "CHECK",
            decision,
            _sanitize(error_code, 120) if error_code else None,
            1 if dry_run else 0,
        ),
    )
    conn.commit()


def _is_daily_limit(*parts: Any) -> bool:
    blob = " ".join(str(p or "") for p in parts).upper()
    return "DAILY_LIMIT_REACHED" in blob or "DAILY_LIMIT" in blob


def _priority_rank(priority: Any) -> int:
    if isinstance(priority, (int, float)):
        return 0 if priority <= 20 else (2 if priority >= 80 else 1)
    text = str(priority or "").strip().lower()
    if text in ("low", "bulk", "background", "sync"):
        return 0
    if text in ("high", "critical", "urgent"):
        return 2
    return 1


# ---------------------------------------------------------------- results

@dataclass
class CheckResult:
    allowed: bool
    decision: str
    connector: str
    job_id: str
    priority: str
    utc_day: str
    calls_today: int
    daily_limit: int
    warn_threshold: int
    soft_stop_threshold: int
    hard_stop_threshold: int
    warning: bool = False
    alert: bool = False
    reason: str = ""
    open_until_utc: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecordResult:
    id: Optional[int]
    duplicate: bool
    connector: str
    op: str
    status: str
    utc_day: str
    calls_today: int
    daily_limit: int
    warn_threshold: int
    warning: bool = False
    circuit_tripped: bool = False
    alert: bool = False
    open_until_utc: Optional[str] = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class QuotaBlocked(Exception):
    """Raised by wrappers when quota_guard refuses an outbound connector call."""

    def __init__(
        self,
        decision: str,
        reason: str = "",
        *,
        day_count: int = 0,
        open_until_utc: Optional[str] = None,
        connector: str = DEFAULT_CONNECTOR,
    ) -> None:
        super().__init__(f"{decision}: {reason}" if reason else decision)
        self.decision = decision
        self.reason = reason
        self.day_count = day_count
        self.open_until_utc = open_until_utc
        self.connector = connector

    @property
    def status(self) -> str:
        return self.decision


# ---------------------------------------------------------------- circuit helpers (lock held)

def _maybe_close_locked(state: dict[str, Any], connector: str, now_dt: datetime) -> bool:
    c = _conn_state(state, connector)
    if not c.get("open"):
        return False
    until = _parse_dt(c.get("open_until_utc"))
    if until is None or now_dt >= until:
        c["open"] = False
        c["open_until_utc"] = None
        c["closed_at_utc"] = _iso(now_dt)
        c["closed_reason"] = "auto_reset"
        _save_state(state)
        _log_event(f"QUOTA_CIRCUIT_CLOSED connector={connector} reason=auto_reset", now_dt)
        return True
    return False


def _trip_locked(
    state: dict[str, Any],
    cfg: dict[str, Any],
    connector: str,
    reason: str,
    job_id: str,
    now_dt: datetime,
) -> dict[str, Any]:
    c = _conn_state(state, connector)
    day = utc_day(now_dt)
    until = next_reset_utc(now_dt, int(cfg.get("jitter_seconds", 120)))
    was_open = bool(c.get("open")) and c.get("opened_at_utc")
    c["open"] = True
    c["opened_at_utc"] = c.get("opened_at_utc") if was_open else _iso(now_dt)
    c["open_until_utc"] = _iso(until)
    c["reason"] = _sanitize(reason)
    c["triggered_by"] = job_id or "unknown"
    c["closed_at_utc"] = None
    c["closed_reason"] = None
    alert = c.get("alert_sent_day") != day
    if alert:
        c["alert_sent_day"] = day
    _save_state(state)
    if alert:
        _log_event(
            f"QUOTA_ALERT connector={connector} decision=TRIPPED reason={_sanitize(reason)} "
            f"job_id={job_id or 'unknown'} open_until_utc={_iso(until)}",
            now_dt,
        )
    return {
        "open_until_utc": _iso(until),
        "opened_at_utc": c["opened_at_utc"],
        "alert": alert,
        "reason": c["reason"],
        "triggered_by": c["triggered_by"],
    }


def _maybe_warn_locked(
    state: dict[str, Any],
    connector: str,
    count: int,
    warn_limit: int,
    daily_limit: int,
    job_id: str,
    now_dt: datetime,
) -> bool:
    if count < warn_limit:
        return False
    c = _conn_state(state, connector)
    day = utc_day(now_dt)
    if c.get("warned_day") == day:
        return False
    c["warned_day"] = day
    _save_state(state)
    _log_event(
        f"QUOTA_WARN connector={connector} calls_today={count} daily_limit={daily_limit} "
        f"threshold={warn_limit} job_id={job_id or 'unknown'}",
        now_dt,
    )
    return True


# ---------------------------------------------------------------- public API

def check(
    connector: str = DEFAULT_CONNECTOR,
    job_id: str = "unknown",
    priority: Any = "normal",
    *,
    op: Optional[str] = None,
    now: Any = None,
    caller_type: str = "script",
    dry_run: bool = False,
    record_skip: bool = True,
) -> CheckResult:
    """Decide whether one outbound connector call may proceed."""
    cfg = load_config()
    limit, warn_limit, soft_limit, hard_limit = _limits(cfg)
    now_dt = _now(now)
    day = utc_day(now_dt)

    with _Lock():
        state = _load_state()
        _maybe_close_locked(state, connector, now_dt)
        conn = _connect()
        try:
            count = _count_calls(conn, day, connector)
            c = _conn_state(state, connector)
            base = dict(
                connector=connector,
                job_id=job_id,
                priority=str(priority),
                utc_day=day,
                calls_today=count,
                daily_limit=limit,
                warn_threshold=warn_limit,
                soft_stop_threshold=soft_limit,
                hard_stop_threshold=hard_limit,
            )
            if c.get("open"):
                if record_skip:
                    _insert_skip(
                        conn, now_dt=now_dt, connector=connector, op=op, decision=SKIPPED_CIRCUIT,
                        job_id=job_id, caller_type=caller_type, error_code="CIRCUIT_OPEN", dry_run=dry_run,
                    )
                return CheckResult(
                    allowed=False, decision=SKIPPED_CIRCUIT,
                    reason=c.get("reason") or "circuit_open",
                    open_until_utc=c.get("open_until_utc"), **base,
                )
            if count >= hard_limit:
                info = _trip_locked(
                    state, cfg, connector, f"HARD_STOP daily limit reached ({count}/{hard_limit})",
                    job_id, now_dt,
                )
                if record_skip:
                    _insert_skip(
                        conn, now_dt=now_dt, connector=connector, op=op, decision=SKIPPED_CIRCUIT,
                        job_id=job_id, caller_type=caller_type, error_code="HARD_STOP_PCT", dry_run=dry_run,
                    )
                return CheckResult(
                    allowed=False, decision=SKIPPED_CIRCUIT, reason=info["reason"],
                    alert=info["alert"], open_until_utc=info["open_until_utc"], **base,
                )
            if _priority_rank(priority) == 0 and count >= soft_limit:
                if record_skip:
                    _insert_skip(
                        conn, now_dt=now_dt, connector=connector, op=op, decision=SKIPPED_SOFT_STOP,
                        job_id=job_id, caller_type=caller_type, error_code="SOFT_STOP_PCT", dry_run=dry_run,
                    )
                return CheckResult(
                    allowed=False, decision=SKIPPED_SOFT_STOP,
                    reason=f"SOFT_STOP low-priority call blocked ({count}/{soft_limit})",
                    **base,
                )
            warning = _maybe_warn_locked(state, connector, count, warn_limit, limit, job_id, now_dt)
            return CheckResult(allowed=True, decision="ALLOW", warning=warning, **base)
        finally:
            conn.close()


def record(
    *,
    connector: str = DEFAULT_CONNECTOR,
    op: str,
    status: Any = "OK",
    job_id: str = "unknown",
    caller_type: str = "script",
    error_code: Optional[str] = None,
    request_id: Optional[str] = None,
    latency_ms: int = 0,
    retry_count: int = 0,
    dry_run: bool = False,
    now: Any = None,
    source_key: Optional[str] = None,
) -> RecordResult:
    """Record one outbound connector call and update quota state."""
    cfg = load_config()
    limit, warn_limit, _soft_limit, hard_limit = _limits(cfg)
    now_dt = _now(now)
    day = utc_day(now_dt)
    status_text = str(status if status is not None else "OK")[:40] or "OK"
    err_text = _sanitize(error_code, 120) if error_code else None
    req_text = _sanitize(request_id, 120) if request_id else None

    with _Lock():
        state = _load_state()
        _maybe_close_locked(state, connector, now_dt)
        conn = _connect()
        try:
            if source_key:
                existing = conn.execute("SELECT id FROM calls WHERE source_key = ?", (source_key,)).fetchone()
                if existing is not None:
                    count = _count_calls(conn, day, connector)
                    return RecordResult(
                        id=int(existing["id"]), duplicate=True, connector=connector, op=op,
                        status=status_text, utc_day=day, calls_today=count, daily_limit=limit,
                        warn_threshold=warn_limit,
                    )
            cur = conn.execute(
                "INSERT INTO calls (ts_utc, utc_day, caller_job_id, caller_type, connector, op, status, "
                "error_code, request_id, latency_ms, retry_count, dry_run, warn, source_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    _iso(now_dt), day, job_id or "", caller_type or "script", connector, op or "",
                    status_text, err_text, req_text, max(0, int(latency_ms or 0)),
                    max(0, int(retry_count or 0)), 1 if dry_run else 0, source_key,
                ),
            )
            row_id = cur.lastrowid
            count = _count_calls(conn, day, connector)
            if count >= warn_limit:
                conn.execute("UPDATE calls SET warn = 1 WHERE id = ?", (row_id,))
            conn.commit()
            warning = _maybe_warn_locked(state, connector, count, warn_limit, limit, job_id, now_dt)
            c = _conn_state(state, connector)
            tripped = False
            alert = False
            open_until = None
            reason = ""
            if _is_daily_limit(status_text, err_text):
                info = _trip_locked(
                    state, cfg, connector,
                    f"DAILY_LIMIT_REACHED ({err_text or status_text}) caller_job_id={job_id or 'unknown'}",
                    job_id, now_dt,
                )
                tripped, alert, open_until, reason = True, info["alert"], info["open_until_utc"], info["reason"]
            elif count >= hard_limit and not c.get("open"):
                info = _trip_locked(
                    state, cfg, connector, f"HARD_STOP daily limit reached ({count}/{hard_limit})",
                    job_id, now_dt,
                )
                tripped, alert, open_until, reason = True, info["alert"], info["open_until_utc"], info["reason"]
            return RecordResult(
                id=int(row_id) if row_id is not None else None, duplicate=False, connector=connector,
                op=op, status=status_text, utc_day=day, calls_today=count, daily_limit=limit,
                warn_threshold=warn_limit, warning=warning, circuit_tripped=tripped, alert=alert,
                open_until_utc=open_until, reason=reason,
            )
        finally:
            conn.close()


def trip(
    reason: str,
    *,
    connector: str = DEFAULT_CONNECTOR,
    job_id: str = "manual",
    now: Any = None,
) -> dict[str, Any]:
    """Force the circuit breaker open (CLI/tests and hard-stop handling)."""
    cfg = load_config()
    now_dt = _now(now)
    with _Lock():
        state = _load_state()
        info = _trip_locked(state, cfg, connector, reason or "manual_trip", job_id, now_dt)
    info.update({"connector": connector, "open": True})
    return info


def reset(
    *,
    connector: str = DEFAULT_CONNECTOR,
    now: Any = None,
    clear_dedupe: bool = False,
) -> dict[str, Any]:
    """Manually close the circuit breaker (optionally clearing same-day dedupe)."""
    now_dt = _now(now)
    with _Lock():
        state = _load_state()
        c = _conn_state(state, connector)
        c["open"] = False
        c["closed_at_utc"] = _iso(now_dt)
        c["closed_reason"] = "manual_reset"
        c["open_until_utc"] = None
        c["reason"] = None
        c["triggered_by"] = None
        if clear_dedupe:
            c["warned_day"] = None
            c["alert_sent_day"] = None
        _save_state(state)
        _log_event(f"QUOTA_CIRCUIT_CLOSED connector={connector} reason=manual_reset", now_dt)
    return {"connector": connector, "open": False, "closed_at_utc": _iso(now_dt), "closed_reason": "manual_reset"}


def get_status(connector: str = DEFAULT_CONNECTOR, *, now: Any = None) -> dict[str, Any]:
    """Current day quota usage + circuit state for one connector."""
    cfg = load_config()
    limit, warn_limit, soft_limit, hard_limit = _limits(cfg)
    now_dt = _now(now)
    day = utc_day(now_dt)
    with _Lock():
        state = _load_state()
        _maybe_close_locked(state, connector, now_dt)
        c = _conn_state(state, connector)
        conn = _connect()
        try:
            count = _count_calls(conn, day, connector)
            skipped = {
                row["status"]: int(row["n"])
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS n FROM calls WHERE utc_day = ? AND connector = ? "
                    "AND status LIKE 'SKIPPED%' GROUP BY status",
                    (day, connector),
                )
            }
            errors = int(
                conn.execute(
                    "SELECT COUNT(*) FROM calls WHERE utc_day = ? AND connector = ? "
                    "AND status NOT LIKE 'SKIPPED%' AND status != 'OK'",
                    (day, connector),
                ).fetchone()[0]
            )
            retries = int(
                conn.execute(
                    "SELECT COALESCE(SUM(retry_count), 0) FROM calls WHERE utc_day = ? AND connector = ?",
                    (day, connector),
                ).fetchone()[0]
            )
            by_caller = {
                row["caller_type"]: int(row["n"])
                for row in conn.execute(
                    "SELECT caller_type, COUNT(*) AS n FROM calls WHERE utc_day = ? AND connector = ? "
                    "AND status NOT LIKE 'SKIPPED%' GROUP BY caller_type",
                    (day, connector),
                )
            }
        finally:
            conn.close()
    circuit = {
        "open": bool(c.get("open")),
        "opened_at_utc": c.get("opened_at_utc"),
        "open_until_utc": c.get("open_until_utc"),
        "reason": c.get("reason"),
        "triggered_by": c.get("triggered_by"),
        "closed_at_utc": c.get("closed_at_utc"),
        "closed_reason": c.get("closed_reason"),
    }
    return {
        "utc_now": _iso(now_dt),
        "utc_day": day,
        "connector": connector,
        "calls_today": count,
        "daily_limit": limit,
        "pct_used": round((100.0 * count / limit), 1) if limit else 0.0,
        "warn_threshold": warn_limit,
        "soft_stop_threshold": soft_limit,
        "hard_stop_threshold": hard_limit,
        "warned_today": c.get("warned_day") == day,
        "alert_sent_today": c.get("alert_sent_day") == day,
        "circuit_open": bool(c.get("open")),
        "circuit": circuit,
        "skipped_today": skipped,
        "errors_today": errors,
        "retries_today": retries,
        "calls_by_caller_type": by_caller,
        "ledger": str(ledger_db_path()),
        "state_file": str(state_path()),
    }


def day_summary(day: Optional[str] = None, *, connector: Optional[str] = None, now: Any = None) -> dict[str, Any]:
    """Per-day rollup from the ledger."""
    cfg = load_config()
    limit, warn_limit, soft_limit, hard_limit = _limits(cfg)
    now_dt = _now(now)
    day = day or utc_day(now_dt)
    where = "utc_day = ?"
    params: list[Any] = [day]
    if connector:
        where += " AND connector = ?"
        params.append(connector)
    conn = _connect()
    try:
        total_rows = int(conn.execute(f"SELECT COUNT(*) FROM calls WHERE {where}", params).fetchone()[0])
        billable = int(
            conn.execute(f"SELECT COUNT(*) FROM calls WHERE {where} AND status NOT LIKE 'SKIPPED%'", params).fetchone()[0]
        )
        by_status = {
            row["status"]: int(row["n"])
            for row in conn.execute(
                f"SELECT status, COUNT(*) AS n FROM calls WHERE {where} GROUP BY status ORDER BY n DESC",
                params,
            )
        }
        by_caller_type = {
            row["caller_type"]: int(row["n"])
            for row in conn.execute(
                f"SELECT caller_type, COUNT(*) AS n FROM calls WHERE {where} AND status NOT LIKE 'SKIPPED%' "
                "GROUP BY caller_type ORDER BY n DESC",
                params,
            )
        }
        by_connector = {
            row["connector"]: int(row["n"])
            for row in conn.execute(
                f"SELECT connector, COUNT(*) AS n FROM calls WHERE {where} AND status NOT LIKE 'SKIPPED%' "
                "GROUP BY connector ORDER BY n DESC",
                params,
            )
        }
        by_op = [
            {"op": row["op"], "calls": int(row["n"])}
            for row in conn.execute(
                f"SELECT op, COUNT(*) AS n FROM calls WHERE {where} AND status NOT LIKE 'SKIPPED%' "
                "GROUP BY op ORDER BY n DESC",
                params,
            )
        ]
        error_codes = [
            {"error_code": row["error_code"], "calls": int(row["n"])}
            for row in conn.execute(
                f"SELECT error_code, COUNT(*) AS n FROM calls WHERE {where} AND error_code IS NOT NULL "
                "GROUP BY error_code ORDER BY n DESC",
                params,
            )
        ]
        skipped = {
            row["status"]: int(row["n"])
            for row in conn.execute(
                f"SELECT status, COUNT(*) AS n FROM calls WHERE {where} AND status LIKE 'SKIPPED%' "
                "GROUP BY status ORDER BY n DESC",
                params,
            )
        }
        agg = conn.execute(
            f"SELECT MIN(ts_utc) AS first_ts, MAX(ts_utc) AS last_ts, "
            f"COALESCE(SUM(retry_count), 0) AS retries, COALESCE(SUM(dry_run), 0) AS dry_runs, "
            f"COALESCE(SUM(warn), 0) AS warn_rows FROM calls WHERE {where}",
            params,
        ).fetchone()
    finally:
        conn.close()
    return {
        "day": day,
        "connector": connector or "all",
        "total_rows": total_rows,
        "billable_calls": billable,
        "daily_limit": limit,
        "pct_used": round((100.0 * billable / limit), 1) if limit else 0.0,
        "thresholds": {"warn": warn_limit, "soft_stop": soft_limit, "hard_stop": hard_limit},
        "by_status": by_status,
        "by_caller_type": by_caller_type,
        "by_connector": by_connector,
        "by_op": by_op,
        "error_codes": error_codes,
        "skipped": skipped,
        "retries": int(agg["retries"] or 0),
        "dry_run_calls": int(agg["dry_runs"] or 0),
        "warn_rows": int(agg["warn_rows"] or 0),
        "first_ts_utc": agg["first_ts"],
        "last_ts_utc": agg["last_ts"],
    }


def purge_old(*, days: Optional[int] = None, now: Any = None) -> dict[str, Any]:
    """Delete ledger rows older than the retention window (default 60 days)."""
    cfg = load_config()
    keep = int(days) if days is not None else int(cfg.get("retention_days", 60))
    keep = max(1, keep)
    now_dt = _now(now)
    cutoff = (now_dt.date() - timedelta(days=keep)).isoformat()
    with _Lock():
        conn = _connect()
        try:
            cur = conn.execute("DELETE FROM calls WHERE utc_day < ?", (cutoff,))
            deleted = int(cur.rowcount or 0)
            conn.commit()
        finally:
            conn.close()
    return {"deleted": deleted, "cutoff_day": cutoff, "retention_days": keep, "utc_now": _iso(now_dt)}


# ---------------------------------------------------------------- agent reconcile

def _connector_parts(full_name: str) -> tuple[str, str]:
    parts = full_name.split("__")
    if len(parts) >= 3:
        return parts[1] or "unknown", "__".join(parts[2:]) or "UNKNOWN"
    if len(parts) == 2:
        return parts[1] or "unknown", "UNKNOWN"
    return "unknown", full_name or "UNKNOWN"


def _classify_agent_result(content: Any) -> dict[int, dict[str, Any]]:
    """Map result index -> {status, error_code, request_id} from a tool message."""
    out: dict[int, dict[str, Any]] = {}
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            return out
    if not isinstance(content, dict):
        return out

    def _from_error(err: Any) -> dict[str, Any]:
        if not isinstance(err, dict):
            return {"status": "ERR", "error_code": "AGENT_TOOL_ERROR", "request_id": None}
        code = str(err.get("code") or err.get("status") or "AGENT_TOOL_ERROR")[:120]
        blob = f"{code} {err.get('message') or ''}".upper()
        status = "429" if ("DAILY_LIMIT_REACHED" in blob or "RATE_LIMIT" in blob) else "ERR"
        return {
            "status": status,
            "error_code": code,
            "request_id": str(err.get("request_id") or err.get("requestId") or "")[:120] or None,
        }

    results = content.get("results")
    if isinstance(results, list):
        for pos, res in enumerate(results):
            if not isinstance(res, dict):
                continue
            idx = res.get("index", pos)
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = pos
            err = res.get("error")
            resp = res.get("response")
            if err is None and isinstance(resp, dict):
                if resp.get("successful") is False:
                    err = resp.get("error") or {}
                elif resp.get("successful") is True and isinstance(resp.get("data"), dict) and resp["data"].get("error"):
                    err = resp["data"]["error"]
            out[idx] = _from_error(err) if err is not None else {"status": "OK", "error_code": None, "request_id": None}
        return out
    if content.get("error") is not None:
        out[-1] = _from_error(content.get("error"))
    return out


def _iter_agent_calls(messages: list[sqlite3.Row]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for msg in messages:
        raw = msg["tool_calls"]
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(parsed, list):
            continue
        ts = datetime.fromtimestamp(float(msg["timestamp"]), timezone.utc)
        for tc in parsed:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            name = str(fn.get("name") or tc.get("name") or "")
            tc_id = str(tc.get("call_id") or tc.get("id") or "")
            args_raw = fn.get("arguments")
            if name == "tool_call":
                try:
                    args = json.loads(args_raw) if isinstance(args_raw, str) else (args_raw or {})
                except ValueError:
                    continue
                sub_calls = args.get("calls") if isinstance(args, dict) else None
                for idx, sub in enumerate(sub_calls or []):
                    if not isinstance(sub, dict):
                        continue
                    sub_name = str(sub.get("name") or "")
                    if not sub_name.startswith("connectors__"):
                        continue
                    calls.append(
                        {
                            "msg_id": int(msg["id"]),
                            "session_id": msg["session_id"] or "",
                            "ts": ts,
                            "call_id": tc_id,
                            "index": idx,
                            "name": sub_name,
                        }
                    )
            elif name.startswith("connectors__"):
                calls.append(
                    {
                        "msg_id": int(msg["id"]),
                        "session_id": msg["session_id"] or "",
                        "ts": ts,
                        "call_id": tc_id,
                        "index": 0,
                        "name": name,
                    }
                )
    return calls


def reconcile_agent_calls(
    day: Optional[str] = None,
    *,
    db_path: Optional[str] = None,
    connector: Optional[str] = None,
    dry_run: bool = False,
    now: Any = None,
) -> dict[str, Any]:
    """Import agent-side connector calls from state.db messages.tool_calls (idempotent)."""
    now_dt = _now(now)
    day = day or utc_day(now_dt)
    src = Path(db_path or os.environ.get("STATE_DB_PATH", DEFAULT_STATE_DB))
    if not src.is_file():
        raise FileNotFoundError(f"state.db not found: {src}")
    start, end = _day_bounds(day)
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=10.0)
    src_conn.row_factory = sqlite3.Row
    try:
        messages = src_conn.execute(
            "SELECT id, session_id, role, tool_calls, timestamp FROM messages "
            "WHERE timestamp >= ? AND timestamp < ? AND tool_calls LIKE '%connectors__%' "
            "ORDER BY timestamp ASC, id ASC",
            (start, end),
        ).fetchall()
        calls = _iter_agent_calls(messages)
        result_rows: dict[tuple[str, int], dict[str, Any]] = {}
        if calls:
            tool_rows = src_conn.execute(
                "SELECT tool_call_id, content FROM messages WHERE role = 'tool' "
                "AND timestamp >= ? AND timestamp < ? AND tool_call_id IS NOT NULL",
                (start, end),
            ).fetchall()
            for row in tool_rows:
                classified = _classify_agent_result(row["content"])
                if not classified:
                    continue
                tcid = str(row["tool_call_id"] or "")
                for idx, info in classified.items():
                    result_rows[(tcid, idx)] = info
    finally:
        src_conn.close()

    by_connector: dict[str, int] = {}
    by_op: dict[str, int] = {}
    errors = 0
    quota_errors = 0
    records: list[dict[str, Any]] = []
    for call in calls:
        conn_name, op = _connector_parts(call["name"])
        if connector and conn_name != connector:
            continue
        info = result_rows.get((call["call_id"], call["index"])) or result_rows.get((call["call_id"], -1)) or {
            "status": "OK", "error_code": None, "request_id": None,
        }
        if info["status"] != "OK":
            errors += 1
        if info["status"] == "429" or (info["error_code"] and "DAILY_LIMIT" in str(info["error_code"]).upper()):
            quota_errors += 1
        by_connector[conn_name] = by_connector.get(conn_name, 0) + 1
        by_op[op] = by_op.get(op, 0) + 1
        ts = call["ts"].astimezone(timezone.utc)
        records.append(
            {
                "ts_utc": _iso(ts),
                "utc_day": day,
                "caller_job_id": call["session_id"],
                "caller_type": "agent",
                "connector": conn_name,
                "op": op,
                "status": info["status"],
                "error_code": info["error_code"],
                "request_id": info["request_id"] or (call["call_id"] or None),
                "latency_ms": 0,
                "retry_count": 0,
                "dry_run": 0,
                "source_key": f"agent:{call['msg_id']}:{call['call_id']}:{call['index']}",
            }
        )

    inserted = 0
    already = 0
    if not dry_run and records:
        with _Lock():
            conn = _connect()
            try:
                for rec in records:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO calls (ts_utc, utc_day, caller_job_id, caller_type, connector, "
                        "op, status, error_code, request_id, latency_ms, retry_count, dry_run, warn, source_key) "
                        "VALUES (:ts_utc, :utc_day, :caller_job_id, :caller_type, :connector, :op, :status, "
                        ":error_code, :request_id, :latency_ms, :retry_count, :dry_run, 0, :source_key)",
                        rec,
                    )
                    if cur.rowcount:
                        inserted += 1
                    else:
                        already += 1
                conn.commit()
            finally:
                conn.close()
    conn = _connect()
    try:
        ledger_agent_rows = int(
            conn.execute(
                "SELECT COUNT(*) FROM calls WHERE utc_day = ? AND caller_type = 'agent'",
                (day,),
            ).fetchone()[0]
        )
    finally:
        conn.close()
    return {
        "day": day,
        "state_db": str(src),
        "scanned_calls": len(calls),
        "matched_filter": len(records),
        "inserted": inserted,
        "already_present": already if not dry_run else None,
        "duplicate": (len(records) - inserted) if not dry_run else None,
        "errors": errors,
        "quota_errors": quota_errors,
        "by_connector": dict(sorted(by_connector.items())),
        "by_op": dict(sorted(by_op.items())),
        "ledger_agent_rows_for_day": ledger_agent_rows,
        "dry_run": dry_run,
    }


# ---------------------------------------------------------------- CLI

def _status_text(data: dict[str, Any]) -> str:
    state = "OPEN" if data["circuit_open"] else "CLOSED"
    until = data["circuit"].get("open_until_utc") or "-"
    return (
        f"quota_guard: connector={data['connector']} utc_day={data['utc_day']} "
        f"calls_today={data['calls_today']}/{data['daily_limit']} ({data['pct_used']}%) "
        f"warn={data['warn_threshold']} soft_stop={data['soft_stop_threshold']} "
        f"hard_stop={data['hard_stop_threshold']} circuit={state} open_until_utc={until}"
    )


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="UTC connector-call ledger + quota circuit breaker")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status", help="current day usage + circuit state")
    p.add_argument("--connector", default=DEFAULT_CONNECTOR)
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)
    p.add_argument("--text", action="store_true", help="one-line human summary instead of JSON")

    p = sub.add_parser("summary", help="ledger rollup for one UTC day")
    p.add_argument("--day", default=None)
    p.add_argument("--connector", default=None)
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("trip", help="force the circuit breaker open")
    p.add_argument("--reason", required=True)
    p.add_argument("--connector", default=DEFAULT_CONNECTOR)
    p.add_argument("--job-id", default="manual")
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("reset", help="close the circuit breaker manually")
    p.add_argument("--connector", default=DEFAULT_CONNECTOR)
    p.add_argument("--clear-dedupe", action="store_true")
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("reconcile-agent-calls", help="import agent connector calls from state.db")
    p.add_argument("--day", default=None)
    p.add_argument("--db", default=None)
    p.add_argument("--connector", default=None)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser("purge", help="delete ledger rows older than the retention window")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--now", default=None, help=argparse.SUPPRESS)

    args = ap.parse_args(argv)
    if args.cmd == "status":
        data = get_status(args.connector, now=args.now)
        print(_status_text(data) if args.text else json.dumps(data, indent=2))
    elif args.cmd == "summary":
        print(json.dumps(day_summary(args.day, connector=args.connector, now=args.now), indent=2))
    elif args.cmd == "trip":
        print(json.dumps(trip(args.reason, connector=args.connector, job_id=args.job_id, now=args.now), indent=2))
    elif args.cmd == "reset":
        print(json.dumps(reset(connector=args.connector, now=args.now, clear_dedupe=args.clear_dedupe), indent=2))
    elif args.cmd == "reconcile-agent-calls":
        print(
            json.dumps(
                reconcile_agent_calls(
                    args.day, db_path=args.db, connector=args.connector, dry_run=args.dry_run, now=args.now,
                ),
                indent=2,
            )
        )
    elif args.cmd == "purge":
        print(json.dumps(purge_old(days=args.days, now=args.now), indent=2))
    else:  # pragma: no cover
        ap.error(f"unknown command: {args.cmd}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
