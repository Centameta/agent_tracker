#!/usr/bin/env python3
"""Deterministic Director wake gate and wake runner (free to decide, paid only on a trigger).

Runs from Hermes cron every 10 minutes as a no-agent script (deliver local).
Reads the Kanban board (read-only kanban.db), local repo state and open PR
state with plain scripts only -- no LLM call to decide. Only when a trigger
fires does it invoke the Director profile as one bounded one-shot
``hermes -p director chat`` run. No trigger -> exit 0 quietly with zero LLM
cost and no stdout.

Triggers (any one fires a wake):
  board_empty          nothing in triage/todo/ready/running/blocked/review
  card_stuck           running card whose heartbeat is older than stale_running_seconds
  card_failing         active card with consecutive_failures > 0 or last_failure_error
  repo_conflict        unmerged git index paths in a shared checkout, or an open PR CONFLICTING
  repo_checks_failing  open PR with a failing check
  review_batch         review_batch_min done cards since the last wake, or one older than review_max_age_seconds
  decision_needed      blocked card waiting for a decision

Spending guard: at most ``daily_cap`` wakes per UTC day (config
helpers/config/director_wake.json; the starting value is provisional until the
owner sets the final cap in card t_4b33f188). The count lives in
/opt/data/state/director-wake.json and is persisted BEFORE the paid call, so a
crash or timeout cannot lose it. Event-style triggers are woken once per
signature per seen_ttl_seconds (24 h), so a persistent condition does not wake
every tick. Exceeding the cap suppresses the wake and logs
``suppressed reason=daily_cap``.

Covering mode (Director unavailable): when the Director's paid call fails with a
usage or rate-limit error (``cover_error_kinds``, default ``rate_limit``), the
failure is recorded and the script hands the Director role to the default agent
in light mode only. The covering instruction set is docs/director-covering-mode.md;
the default agent may keep the board moving with small, safe tasks but must not
change priorities or the plan (the decision logger refuses priority_changed and
plan_changed while covering, and strategy triggers in ``cover_refused_triggers``
are never routed to the cover agent). Every handover is logged with timestamp
and reason (``handover to=default ...`` / ``handover to=director ...``). While
covering, the script retries the Director every ``cover_retry_seconds`` (10 min,
one bounded ``hermes -p default chat`` covering run per tick when a trigger
fired); as soon as a Director call succeeds it logs the handover back and
normal operation resumes. A failed rate-limit retry does not consume the daily
wake cap (it spent nothing); a successful retry counts as a wake.

State: /opt/data/state/director-wake.json
Log:   /opt/data/hermes_one/logs/director_wake.log
Lock:  /opt/data/state/director-wake.lock (non-blocking flock; an overlapping tick skips)

Flags:
  --dry-run       print which trigger(s) fired and why; never invoke or write
  --json          machine-readable output (works with --dry-run and live mode)
  --print-prompt  with --dry-run: also print the Director wake prompt
  --now ISO       freeze the clock (tests)
  --config PATH   config override (default helpers/config/director_wake.json)
  --state PATH    state override
  --log PATH      log override
  --db PATH       kanban.db override
  --no-github     skip gh PR checks (offline)
  --self-test     built-in offline smoke test
  --version
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

VERSION = "1.0.0"
STATE_VERSION = 1

HERMES_HOME = Path(os.environ.get("HERMES_HOME", "/opt/data"))
DEFAULT_DB = HERMES_HOME / "kanban.db"
DEFAULT_STATE = HERMES_HOME / "state" / "director-wake.json"
DEFAULT_LOG = HERMES_HOME / "hermes_one" / "logs" / "director_wake.log"
DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "director_wake.json"
DEFAULT_HERMES_BIN = "/opt/hermes/bin/hermes"

TASK_COLUMNS = (
    "id", "title", "status", "assignee", "priority", "created_at", "started_at",
    "completed_at", "last_heartbeat_at", "consecutive_failures", "block_kind",
    "block_recurrences", "last_failure_error", "max_runtime_seconds", "current_run_id",
)

REQUIRED_CONFIG_KEYS = (
    "daily_cap", "active_statuses", "stale_running_seconds", "review_batch_min",
    "review_max_age_seconds", "seen_ttl_seconds", "director_profile",
    "director_timeout_seconds", "director_max_turns", "workspace", "workdir",
    "rules_doc", "onboarding_doc", "repos", "github_org",
)

COVER_RETRY_JITTER_SECONDS = 60
COVER_DEFAULTS: dict[str, Any] = {
    "cover_profile": "default",
    "cover_max_turns": 25,
    "cover_timeout_seconds": 600,
    "cover_retry_seconds": 600,
    "cover_doc": "/workspace/agent_tracker/docs/director-covering-mode.md",
    "cover_error_kinds": ["rate_limit"],
    "cover_refused_triggers": ["review_batch"],
}

FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR", "ACTION_REQUIRED"}
FAILING_STATES = {"FAILURE", "ERROR"}
RATE_LIMIT_RE = re.compile(
    r"(?i)(\b429\b|rate[ _-]?limit|usage limit|quota|too many requests|"
    r"credit balance|insufficient[_ ]quota|overloaded)"
)


class ConfigError(ValueError):
    """The wake config file is missing, unreadable or invalid."""


# ---------------------------------------------------------------- time helpers


def utcnow() -> float:
    return time.time()


def iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day_of(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d")


def parse_now(value: str) -> Optional[float]:
    """Accept an ISO 8601 timestamp (Z or offset) or an epoch number."""
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


# ---------------------------------------------------------------- config


def _require(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def validate_config(raw: Any) -> dict[str, Any]:
    _require(isinstance(raw, dict), "config must be a JSON object")
    for key in REQUIRED_CONFIG_KEYS:
        _require(key in raw, f"missing required key: {key}")
    cfg = dict(raw)
    for key in ("daily_cap", "stale_running_seconds", "review_batch_min",
                "review_max_age_seconds", "seen_ttl_seconds",
                "director_timeout_seconds", "director_max_turns"):
        _require(isinstance(cfg[key], int) and not isinstance(cfg[key], bool),
                 f"{key} must be an integer")
    _require(cfg["daily_cap"] >= 0, "daily_cap must be >= 0 (0 suppresses every wake)")
    _require(cfg["stale_running_seconds"] > 0, "stale_running_seconds must be > 0")
    _require(cfg["review_batch_min"] >= 1, "review_batch_min must be >= 1")
    _require(cfg["review_max_age_seconds"] > 0, "review_max_age_seconds must be > 0")
    _require(cfg["seen_ttl_seconds"] >= 0, "seen_ttl_seconds must be >= 0")
    _require(cfg["director_timeout_seconds"] >= 1, "director_timeout_seconds must be >= 1")
    _require(cfg["director_max_turns"] >= 1, "director_max_turns must be >= 1")
    _require(isinstance(cfg["active_statuses"], list) and cfg["active_statuses"]
             and all(isinstance(s, str) and s.strip() for s in cfg["active_statuses"]),
             "active_statuses must be a non-empty list of status names")
    _require(isinstance(cfg["repos"], list)
             and all(isinstance(s, str) and s.strip() for s in cfg["repos"]),
             "repos must be a list of repository names")
    for key in ("director_profile", "workspace", "workdir", "rules_doc", "onboarding_doc", "github_org"):
        _require(isinstance(cfg[key], str) and bool(cfg[key].strip()), f"{key} must be a non-empty string")
    cfg.setdefault("github_enabled", True)
    cfg.setdefault("gh_timeout_seconds", 20)
    cfg.setdefault("hermes_bin", DEFAULT_HERMES_BIN)
    cfg.setdefault("daily_cap_provisional", False)
    for key, value in COVER_DEFAULTS.items():
        cfg.setdefault(key, value)
    _require(isinstance(cfg["github_enabled"], bool), "github_enabled must be a boolean")
    _require(isinstance(cfg["gh_timeout_seconds"], int) and cfg["gh_timeout_seconds"] > 0,
             "gh_timeout_seconds must be an integer > 0")
    for key in ("cover_profile", "cover_doc"):
        _require(isinstance(cfg[key], str) and bool(cfg[key].strip()), f"{key} must be a non-empty string")
    for key in ("cover_max_turns", "cover_timeout_seconds", "cover_retry_seconds"):
        _require(isinstance(cfg[key], int) and not isinstance(cfg[key], bool) and cfg[key] >= 1,
                 f"{key} must be an integer >= 1")
    for key in ("cover_error_kinds", "cover_refused_triggers"):
        _require(isinstance(cfg[key], list)
                 and all(isinstance(s, str) and s.strip() for s in cfg[key]),
                 f"{key} must be a list of non-empty strings")
    return cfg


def load_config(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {p}: {exc}") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"invalid JSON in config {p}: {exc}") from exc
    return validate_config(raw)


def default_config_path() -> Path:
    return Path(os.environ.get("DIRECTOR_WAKE_CONFIG") or DEFAULT_CONFIG)


# ---------------------------------------------------------------- state / log


def fresh_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "day": None,
        "wakes_today": 0,
        "last_attempt_ts": None,
        "last_wake_ts": None,
        "last_wake_rc": None,
        "last_wake_result": None,
        "last_duration_s": None,
        "last_error_kind": None,
        "last_error": None,
        "last_ok_ts": None,
        "last_review_ts": None,
        "cover_active": False,
        "cover_since_ts": None,
        "cover_reason": None,
        "cover_error_kind": None,
        "last_director_retry_ts": None,
        "last_director_retry_rc": None,
        "last_director_retry_result": None,
        "last_cover_ts": None,
        "last_cover_rc": None,
        "last_cover_result": None,
        "last_cover_duration_s": None,
        "last_cover_error": None,
        "cover_runs": 0,
        "handovers": [],
        "seen": {},
    }


def load_state(path: Path | str) -> dict[str, Any]:
    p = Path(path)
    state = fresh_state()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return state
    if isinstance(raw, dict):
        state.update(raw)
    if not isinstance(state.get("seen"), dict):
        state["seen"] = {}
    if not isinstance(state.get("handovers"), list):
        state["handovers"] = []
    return state


def save_state(path: Path | str, state: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, p)


def log_line(path: Path | str, text: str, ts: Optional[float] = None) -> None:
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            import rotate_logs  # type: ignore

            rotate_logs.maybe_rotate(p)
        except Exception:
            pass
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{iso(ts if ts is not None else utcnow())} {text}\n")
    except OSError:
        pass


def sanitize(text: str, limit: int = 300) -> str:
    flat = " ".join(str(text).split())
    return flat[:limit]


# ---------------------------------------------------------------- kanban db


def connect_db(path: Path | str) -> sqlite3.Connection:
    p = Path(path)
    if not p.is_file():
        raise sqlite3.OperationalError(f"kanban database not found: {p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def read_tasks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    cols = ", ".join(TASK_COLUMNS)
    return [dict(r) for r in conn.execute(f"SELECT {cols} FROM tasks")]


# ---------------------------------------------------------------- triggers


def _run(run_cmd: Optional[Callable[..., Any]], cmd: list[str], timeout: int) -> Any:
    runner = run_cmd or (lambda c, timeout: subprocess.run(
        c, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
    ))
    try:
        return runner(cmd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(cmd, 127, "", str(exc))


def failing_checks(rollup: Any) -> list[str]:
    names: list[str] = []
    if not isinstance(rollup, list):
        return names
    for item in rollup:
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or "").upper()
        state = str(item.get("state") or "").upper()
        if conclusion in FAILING_CONCLUSIONS or state in FAILING_STATES:
            names.append(str(item.get("name") or item.get("context") or "check"))
    return sorted(set(names))


def check_repos(config: dict[str, Any], now: float, *, run_cmd: Optional[Callable[..., Any]] = None,
                github: bool = True, notes: Optional[list[str]] = None) -> list[dict[str, Any]]:
    """Repo-state triggers: unmerged index paths, conflicting PRs, failing PR checks.

    Fetch failures are recorded in *notes* and never wake the Director or crash.
    """
    triggers: list[dict[str, Any]] = []
    note = notes if notes is not None else []
    workspace = Path(config["workspace"])
    for repo in config["repos"]:
        repo_path = workspace / repo
        if (repo_path / ".git").exists():
            proc = _run(run_cmd, ["git", "-C", str(repo_path), "ls-files", "-u"], 15)
            if getattr(proc, "returncode", 1) == 0:
                paths = sorted({
                    line.split("\t")[-1]
                    for line in (proc.stdout or "").splitlines()
                    if line.strip()
                })
                if paths:
                    digest = hashlib.sha1("|".join(paths).encode("utf-8")).hexdigest()[:12]
                    triggers.append({
                        "trigger": "repo_conflict",
                        "why": f"{repo} shared checkout has {len(paths)} unmerged path(s)",
                        "signature": f"repo_conflict:{repo}:unmerged:{digest}",
                        "dedupe": True,
                        "evidence": paths[:10],
                    })
            else:
                note.append(f"git_unmerged_failed:{repo}")
    if github and config.get("github_enabled", True):
        org = config["github_org"]
        for repo in config["repos"]:
            proc = _run(run_cmd, [
                "gh", "pr", "list", "-R", f"{org}/{repo}", "--state", "open", "--limit", "50",
                "--json", "number,title,headRefOid,mergeable,statusCheckRollup",
            ], config["gh_timeout_seconds"])
            if getattr(proc, "returncode", 1) != 0:
                note.append(f"gh_failed:{repo}")
                continue
            try:
                prs = json.loads(proc.stdout or "[]")
            except ValueError:
                note.append(f"gh_bad_json:{repo}")
                continue
            if not isinstance(prs, list):
                note.append(f"gh_bad_json:{repo}")
                continue
            for pr in prs:
                if not isinstance(pr, dict):
                    continue
                number = pr.get("number")
                head = str(pr.get("headRefOid") or "?")
                title = str(pr.get("title") or "")
                if str(pr.get("mergeable") or "").upper() == "CONFLICTING":
                    triggers.append({
                        "trigger": "repo_conflict",
                        "why": f"open PR {repo}#{number} is CONFLICTING",
                        "signature": f"repo_conflict:{repo}#{number}:{head}",
                        "dedupe": True,
                        "evidence": [f"{repo}#{number} {title}".strip()],
                    })
                failing = failing_checks(pr.get("statusCheckRollup"))
                if failing:
                    digest = hashlib.sha1(",".join(failing).encode("utf-8")).hexdigest()[:8]
                    triggers.append({
                        "trigger": "repo_checks_failing",
                        "why": f"open PR {repo}#{number} has failing checks: {', '.join(failing)}",
                        "signature": f"repo_checks_failing:{repo}#{number}:{head}:{digest}",
                        "dedupe": True,
                        "evidence": [f"{repo}#{number} {title}".strip()],
                    })
    return triggers


def evaluate(conn: sqlite3.Connection, config: dict[str, Any], state: dict[str, Any], now: float,
             *, run_cmd: Optional[Callable[..., Any]] = None, github: bool = True) -> dict[str, Any]:
    rows = read_tasks(conn)
    counts: dict[str, int] = {}
    for row in rows:
        status = str(row["status"])
        counts[status] = counts.get(status, 0) + 1
    active_statuses = list(config["active_statuses"])
    active = [r for r in rows if r["status"] in active_statuses]
    triggers: list[dict[str, Any]] = []
    notes: list[str] = []

    # (a) board empty across the active statuses
    if not active:
        detail = ", ".join(f"{s}={counts.get(s, 0)}" for s in active_statuses)
        triggers.append({
            "trigger": "board_empty",
            "why": (f"no cards in {'/'.join(active_statuses)} ({detail}); "
                    f"scheduled={counts.get('scheduled', 0)}, done={counts.get('done', 0)}"),
            "signature": "board_empty",
            "dedupe": False,
            "evidence": [],
        })

    # (b) stuck or failing cards
    stale_s = config["stale_running_seconds"]
    for row in active:
        tid = row["id"]
        title = row["title"] or ""
        status = row["status"]
        if status == "running":
            hb = row["last_heartbeat_at"] or row["started_at"] or row["created_at"]
            if hb is not None and (now - float(hb)) > stale_s:
                age = int(now - float(hb))
                triggers.append({
                    "trigger": "card_stuck",
                    "why": f"{tid} is running with no heartbeat for {age}s (limit {stale_s}s)",
                    "signature": f"card_stuck:{tid}:running:{row['current_run_id'] or 0}:{hb}",
                    "dedupe": True,
                    "evidence": [
                        f"{tid} {title} (assignee={row['assignee']}, started={iso(row['started_at'])}, "
                        f"run={row['current_run_id']})"
                    ],
                })
        failures = row["consecutive_failures"] or 0
        err = str(row["last_failure_error"] or "").strip()
        if failures > 0 or err:
            why = (f"{tid} is failing ({failures} consecutive failure(s))" if failures
                   else f"{tid} has a recorded failure error")
            evidence = f"{tid} {title} (status={status}, consecutive_failures={failures})"
            if err:
                evidence += f" last_failure_error={err[:160]!r}"
            triggers.append({
                "trigger": "card_failing",
                "why": why,
                "signature": f"card_failing:{tid}:{status}:{failures}",
                "dedupe": True,
                "evidence": [evidence],
            })

    # (d) waiting cards that need a decision (blocked cards)
    for row in active:
        if row["status"] != "blocked":
            continue
        kind = row["block_kind"] or "legacy"
        recurrences = row["block_recurrences"] or 0
        triggers.append({
            "trigger": "decision_needed",
            "why": f"{row['id']} is blocked waiting for a decision (block_kind={kind}, recurrences={recurrences})",
            "signature": f"decision_needed:{row['id']}:{kind}:{recurrences}",
            "dedupe": True,
            "evidence": [f"{row['id']} {row['title'] or ''} (assignee={row['assignee']})".strip()],
        })

    # (c) finished work needing review against goals
    baseline = state.get("last_review_ts") or now
    done_new = [
        r for r in rows
        if r["status"] == "done" and r["completed_at"] is not None and float(r["completed_at"]) > float(baseline)
    ]
    if done_new:
        oldest = min(float(r["completed_at"]) for r in done_new)
        age = int(now - oldest)
        if len(done_new) >= config["review_batch_min"] or age >= config["review_max_age_seconds"]:
            why = f"{len(done_new)} card(s) finished since the last Director wake"
            if len(done_new) < config["review_batch_min"]:
                why += (f" and the oldest has waited {age}s "
                        f"(max {config['review_max_age_seconds']}s)")
            ordered = sorted(done_new, key=lambda r: float(r["completed_at"]))
            triggers.append({
                "trigger": "review_batch",
                "why": why,
                "signature": f"review_batch:{len(done_new)}:{int(oldest)}",
                "dedupe": False,
                "evidence": [f"{r['id']} {r['title'] or ''} done {iso(r['completed_at'])}" for r in ordered[:10]],
            })

    # (b) repo state: conflicts and failing checks
    triggers.extend(check_repos(config, now, run_cmd=run_cmd, github=github, notes=notes))

    return {"triggers": triggers, "board": counts, "active": len(active), "notes": notes}


def active_triggers(triggers: list[dict[str, Any]], state: dict[str, Any], now: float, ttl: int) -> list[dict[str, Any]]:
    seen = state.get("seen") or {}
    out: list[dict[str, Any]] = []
    for trig in triggers:
        if trig.get("dedupe"):
            ts = seen.get(trig["signature"])
            if ts is not None and ttl > 0 and (now - float(ts)) < ttl:
                continue
        out.append(trig)
    return out


# ---------------------------------------------------------------- Director invocation


def hermes_bin(config: dict[str, Any]) -> str:
    override = os.environ.get("DIRECTOR_WAKE_HERMES_BIN")
    if override:
        return override
    configured = str(config.get("hermes_bin") or "").strip()
    if configured and Path(configured).exists():
        return configured
    return shutil.which("hermes") or configured or DEFAULT_HERMES_BIN


def _profile_command(config: dict[str, Any], profile: str, prompt_path: Path,
                     max_turns: int, timeout_seconds: int) -> list[str]:
    return [
        hermes_bin(config),
        "-p", profile,
        "chat",
        "--query-file", str(prompt_path),
        "--oneshot",
        "-Q",
        "--format", "text",
        "--in", config["workdir"],
        "--max-turns", str(max_turns),
        "--run-budget", str(timeout_seconds),
    ]


def director_command(config: dict[str, Any], prompt_path: Path) -> list[str]:
    return _profile_command(config, config["director_profile"], prompt_path,
                            int(config["director_max_turns"]), int(config["director_timeout_seconds"]))


def cover_command(config: dict[str, Any], prompt_path: Path) -> list[str]:
    return _profile_command(config, config["cover_profile"], prompt_path,
                            int(config["cover_max_turns"]), int(config["cover_timeout_seconds"]))


def classify_error(output: str) -> str:
    if RATE_LIMIT_RE.search(output or ""):
        return "rate_limit"
    return "error"


def invoke_profile(cmd: list[str], timeout: int, *, workdir: Optional[str] = None,
                   run_cmd: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    started = time.monotonic()
    output = ""
    if run_cmd is not None:
        try:
            proc = run_cmd(cmd, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return _invocation(cmd, 124, "timeout", started, str(exc), "timeout")
        rc = int(getattr(proc, "returncode", 1))
        output = (getattr(proc, "stdout", "") or "") + "\n" + (getattr(proc, "stderr", "") or "")
    else:
        cwd = workdir if workdir and os.path.isdir(workdir) else None
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            partial = ""
            if exc.stdout:
                partial += exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
            if exc.stderr:
                partial += exc.stderr if isinstance(exc.stderr, str) else exc.stderr.decode("utf-8", "replace")
            return _invocation(cmd, 124, "timeout", started, partial or str(exc), "timeout")
        except OSError as exc:
            return _invocation(cmd, 127, "failed", started, str(exc), "error")
        rc = proc.returncode
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    result = "ok" if rc == 0 else "failed"
    kind = None if rc == 0 else classify_error(output)
    return _invocation(cmd, rc, result, started, output, kind)


def invoke_director(config: dict[str, Any], prompt_path: Path, *, run_cmd: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    cmd = director_command(config, prompt_path)
    timeout = int(config["director_timeout_seconds"]) + 60
    return invoke_profile(cmd, timeout, workdir=config["workdir"], run_cmd=run_cmd)


def invoke_cover(config: dict[str, Any], prompt_path: Path, *, run_cmd: Optional[Callable[..., Any]] = None) -> dict[str, Any]:
    cmd = cover_command(config, prompt_path)
    timeout = int(config["cover_timeout_seconds"]) + 60
    return invoke_profile(cmd, timeout, workdir=config["workdir"], run_cmd=run_cmd)


def _invocation(cmd: list[str], rc: int, result: str, started: float, output: str,
                kind: Optional[str]) -> dict[str, Any]:
    duration = round(time.monotonic() - started, 1)
    tail = sanitize(output, 400) if rc != 0 else None
    return {
        "cmd": cmd,
        "rc": rc,
        "result": result,
        "duration_s": duration,
        "error_kind": kind,
        "error": tail,
    }


def build_prompt(config: dict[str, Any], triggers: list[dict[str, Any]], board: dict[str, int],
                 now: float, used: int, cap: int,
                 covering_since: Optional[float] = None, recovery: bool = False) -> str:
    lines = [
        "You are the Director. This is an automated wake-up from director_wake.py "
        "(a deterministic trigger, not a message from a human).",
    ]
    if recovery and covering_since is not None:
        lines.extend([
            "",
            f"RECOVERY: covering mode was active from {iso(covering_since)} to {iso(now)} because your "
            "paid model call failed with a usage or rate limit. The default agent covered the Director "
            "role in light mode only (no priority or plan changes). Control has just returned to you: "
            "check what the covering runs did and resume normal operation.",
        ])
    lines.extend([
        "",
        "Read these first, in this order:",
        f"1. {config['rules_doc']} - normative operating rules (authority, hard limits, "
        "document priority, goals source, worktree isolation).",
        f"2. {config['onboarding_doc']} - system map and board mechanics.",
        "",
        "Then act on the wake trigger(s) below: plan, delegate to the default worker via "
        "the Kanban board, review finished work against the owner's goals, and adjust "
        "priorities. Log every decision (task created, priority changed, plan changed) with "
        "/opt/data/scripts/director_log_decision.py.",
        "",
        f"Wake trigger(s) at {iso(now)}:",
    ])
    if not triggers:
        lines.append("- [recovery] no trigger is currently firing; this wake restores Director control.")
    for trig in triggers:
        lines.append(f"- [{trig['trigger']}] {trig['why']}")
        for item in (trig.get("evidence") or [])[:8]:
            lines.append(f"    - {item}")
    board_line = " ".join(f"{k}={v}" for k, v in sorted(board.items()))
    lines.extend([
        "",
        f"Board snapshot ({iso(now)}): {board_line}",
        f"Daily wake-ups: {used} of {cap} used today"
        + (" (cap is provisional until the owner sets it in card t_4b33f188)." if config.get("daily_cap_provisional") else "."),
        "",
        "Finish this wake-up with a short summary of what you did. Do not edit SOUL.md; "
        "obey the operating rules.",
    ])
    return "\n".join(lines) + "\n"


def build_cover_prompt(config: dict[str, Any], triggers: list[dict[str, Any]],
                       deferred: list[dict[str, Any]], board: dict[str, int], now: float,
                       covering_since: Optional[float], reason: Optional[str],
                       cover_runs: int, used: int, cap: int) -> str:
    """Prompt for the default agent covering the Director role in light mode only."""
    lines = [
        "You are the default agent covering the Director role in COVERING MODE (light mode only). "
        "This is an automated call from director_wake.py: the Director's paid model call failed "
        "with a usage or rate limit, so control was handed to you until it recovers.",
        "",
        "Read these first, in this order:",
        f"1. {config['cover_doc']} - covering-mode instruction set (what you may do and what is refused).",
        f"2. {config['rules_doc']} - Director operating rules (authority, hard limits, document priority).",
        f"3. {config['onboarding_doc']} - system map and board mechanics.",
        "",
        "COVERING MODE IS LIGHT MODE ONLY: keep the Kanban board moving and do small, safe tasks.",
        "Allowed: comment on cards, run or close small safe tasks already on the board, reclaim or "
        "retry stuck/failed runs, close no-op cards, create small follow-up cards for obvious small "
        "fixes, routine merges that already passed review with green checks per SOUL.md.",
        "REFUSED in covering mode (do not attempt):",
        "- priority changes: no `hermes kanban edit --priority`, no reprioritising or reordering;",
        "- plan changes: do not edit roadmap, plan, goal or strategy documents (or any docs/director-*.md);",
        "- big strategy calls: no new epics, no archiving or deleting cards, no config/cron changes;",
        "- do not log decisions as actor=director; log covering decisions with "
        "`director_log_decision.py --actor default` (action task_created or other); "
        "the logger refuses priority_changed and plan_changed while covering;",
        "- never edit SOUL.md and never remove or weaken approvals.deny.",
        "If a card needs a priority or plan decision, leave it for the Director: comment "
        "`covering: deferred to Director - <reason>` and move on.",
        "",
        f"Covering mode active since {iso(covering_since)} (handover reason={reason or 'director_rate_limit'}); "
        f"this is covering run #{cover_runs}.",
        f"Covering trigger(s) at {iso(now)}:",
    ]
    for trig in triggers:
        lines.append(f"- [{trig['trigger']}] {trig['why']}")
        for item in (trig.get("evidence") or [])[:8]:
            lines.append(f"    - {item}")
    if deferred:
        lines.append("")
        lines.append("Deferred to the Director when it returns (refused in covering mode, do not act on these):")
        for trig in deferred:
            lines.append(f"- [{trig['trigger']}] {trig['why']}")
    board_line = " ".join(f"{k}={v}" for k, v in sorted(board.items()))
    lines.extend([
        "",
        f"Board snapshot ({iso(now)}): {board_line}",
        f"Director wake-ups today: {used} of {cap} used. The script retries the Director every "
        "10 minutes and returns control as soon as a call succeeds; do not change covering state.",
        "",
        "Finish this covering run with a short summary of what you did. Do not change priorities "
        "or the plan; keep it small and safe.",
    ])
    return "\n".join(lines) + "\n"


def split_cover_triggers(triggers: list[dict[str, Any]], config: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split firing triggers into (allowed in covering mode, deferred to the Director)."""
    refused = set(config.get("cover_refused_triggers") or [])
    allowed = [t for t in triggers if t["trigger"] not in refused]
    deferred = [t for t in triggers if t["trigger"] in refused]
    return allowed, deferred


def cover_retry_due(state: dict[str, Any], now: float, retry_seconds: int) -> bool:
    """True when the Director recovery probe is due (60 s jitter tolerance for the 10-min cron)."""
    last = state.get("last_director_retry_ts")
    if last is None:
        return True
    return (now - float(last)) >= max(1, int(retry_seconds) - COVER_RETRY_JITTER_SECONDS)


def mark_seen(state: dict[str, Any], triggers: list[dict[str, Any]], now: float, ttl: int) -> None:
    seen = dict(state.get("seen") or {})
    for trig in triggers:
        if trig.get("dedupe"):
            seen[trig["signature"]] = int(now)
    state["seen"] = {sig: ts for sig, ts in seen.items() if ttl <= 0 or (now - float(ts)) < ttl}


def record_handover(state: dict[str, Any], log_path: Path | str, now: float, *, to: str,
                    reason: str, triggers: Optional[list[str]] = None,
                    extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Append one handover entry (state + log line with timestamp and reason)."""
    entry: dict[str, Any] = {
        "ts": int(now),
        "at": iso(now),
        "to": to,
        "reason": reason,
        "triggers": list(triggers or []),
    }
    if extra:
        entry.update(extra)
    handovers = list(state.get("handovers") or [])
    handovers.append(entry)
    state["handovers"] = handovers[-50:]
    parts = [f"handover to={to} reason={reason}"]
    if entry["triggers"]:
        parts.append("triggers=" + ",".join(entry["triggers"]))
    for key in ("covering_since", "covered_for_s", "cover_runs", "director_rc", "error"):
        if entry.get(key) is not None:
            value = entry[key]
            parts.append(f"{key}={value!r}" if key == "error" else f"{key}={value}")
    log_line(log_path, " ".join(parts), ts=now)
    return entry


# ---------------------------------------------------------------- locking


def acquire_lock(path: Path | str):
    p = Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = p.open("a+", encoding="utf-8")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except OSError:
        return None


def release_lock(fh) -> None:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- one tick


def _invoke_cover(config: dict[str, Any], state: dict[str, Any], state_path: Path | str,
                  log_path: Path | str, now: float, triggers: list[dict[str, Any]],
                  deferred: list[dict[str, Any]], board: dict[str, int], used: int, cap: int,
                  run_cmd: Optional[Callable[..., Any]] = None) -> Optional[dict[str, Any]]:
    """Invoke the default agent in covering mode for the triggers allowed in light mode."""
    if not triggers:
        return None
    cover_runs = int(state.get("cover_runs") or 0) + 1
    prompt = build_cover_prompt(config, triggers, deferred, board, now, state.get("cover_since_ts"),
                                state.get("cover_reason"), cover_runs, used, cap)
    prompt_path = Path(state_path).parent / "director-cover-prompt.md"
    write_private(prompt_path, prompt)
    cov = invoke_cover(config, prompt_path, run_cmd=run_cmd)
    state["cover_runs"] = cover_runs
    state["last_cover_ts"] = int(now)
    state["last_cover_rc"] = cov["rc"]
    state["last_cover_result"] = cov["result"]
    state["last_cover_duration_s"] = cov["duration_s"]
    state["last_cover_error"] = cov["error"]
    if cov["rc"] == 0:
        mark_seen(state, triggers, now, int(config["seen_ttl_seconds"]))
    save_state(state_path, state)
    names = ",".join(t["trigger"] for t in triggers)
    deferred_names = ",".join(t["trigger"] for t in deferred) or "none"
    log_line(log_path, f"cover result={cov['result']} rc={cov['rc']} duration={cov['duration_s']}s "
                       f"triggers={names} deferred={deferred_names} "
                       f"covering_since={iso(state.get('cover_since_ts'))} "
                       f"error={sanitize(cov['error'] or '', 200)!r}", ts=now)
    return {"invocation": cov, "prompt": prompt}


def run_once(now: float, *, config: dict[str, Any], state_path: Path | str, log_path: Path | str,
             db_path: Path | str, dry_run: bool = False, github: bool = True,
             run_cmd: Optional[Callable[..., Any]] = None,
             lock_path: Optional[Path | str] = None, print_prompt: bool = False) -> dict[str, Any]:
    state = load_state(state_path)
    conn = connect_db(db_path)
    try:
        ev = evaluate(conn, config, state, now, run_cmd=run_cmd, github=github)
    finally:
        conn.close()

    raw_triggers = ev["triggers"]
    triggers = active_triggers(raw_triggers, state, now, int(config["seen_ttl_seconds"]))
    day = day_of(now)
    used = int(state.get("wakes_today") or 0) if state.get("day") == day else 0
    cap = int(config["daily_cap"])
    covering = bool(state.get("cover_active"))
    cover_since = state.get("cover_since_ts")
    fired = bool(triggers)
    suppressed = fired and used >= cap
    retry_due = covering and cover_retry_due(state, now, int(config["cover_retry_seconds"]))
    cover_triggers, deferred_triggers = split_cover_triggers(triggers, config)
    result: dict[str, Any] = {
        "mode": "dry-run" if dry_run else "live",
        "now": now,
        "wake": retry_due if covering else (fired and not suppressed),
        "suppressed": suppressed,
        "triggers": triggers,
        "board": ev["board"],
        "active": ev["active"],
        "notes": ev["notes"],
        "cap": {
            "day": day,
            "used": used,
            "cap": cap,
            "provisional": bool(config.get("daily_cap_provisional")),
            "day_reset": state.get("day") != day,
        },
        "covering": {
            "active": covering,
            "since": iso(cover_since) if covering else None,
            "reason": state.get("cover_reason") if covering else None,
            "error_kind": state.get("cover_error_kind") if covering else None,
            "retry_due": retry_due,
            "runs": int(state.get("cover_runs") or 0),
            "cover_triggers": [t["trigger"] for t in cover_triggers],
            "deferred_triggers": [t["trigger"] for t in deferred_triggers],
        },
        "state": str(state_path),
        "prompt": None,
        "invocation": None,
        "cover_invocation": None,
        "handover": None,
    }

    if dry_run:
        if covering:
            if cover_triggers:
                result["prompt"] = build_cover_prompt(
                    config, cover_triggers, deferred_triggers, ev["board"], now, cover_since,
                    state.get("cover_reason"), int(state.get("cover_runs") or 0) + 1, used, cap)
            elif print_prompt and retry_due:
                result["prompt"] = build_prompt(config, raw_triggers, ev["board"], now, used + 1, cap,
                                                covering_since=cover_since, recovery=True)
        elif print_prompt:
            result["prompt"] = build_prompt(config, triggers, ev["board"], now, used, cap)
        return result

    if not covering and not fired:
        log_line(log_path, f"check result=quiet active={ev['active']} triggers=none "
                           f"wakes_today={used} cap={cap} day={day}", ts=now)
        return result

    names = ",".join(t["trigger"] for t in triggers) or "none"

    if not covering and suppressed:
        log_line(log_path, f"suppressed reason=daily_cap day={day} wakes_today={used} "
                           f"cap={cap} triggers={names}", ts=now)
        return result

    lock_file = lock_path or Path(str(state_path)).with_suffix(".lock")
    lock_fh = acquire_lock(lock_file)
    if lock_fh is None:
        result["wake"] = False
        result["skipped"] = "lock_held"
        log_line(log_path, f"skip reason=lock_held triggers={names} wakes_today={used} cap={cap}", ts=now)
        return result

    try:
        if covering:
            # --- covering mode: retry the Director, then cover the allowed triggers ---
            if retry_due:
                if used >= cap:
                    log_line(log_path, f"cover retry suppressed reason=daily_cap day={day} "
                                       f"wakes_today={used} cap={cap} covering_since={iso(cover_since)}", ts=now)
                else:
                    new_used = used + 1
                    state["version"] = STATE_VERSION
                    state["day"] = day
                    state["wakes_today"] = new_used
                    state["last_attempt_ts"] = int(now)
                    state["last_director_retry_ts"] = int(now)
                    # Persist the probe spend BEFORE the call (crash safety).
                    save_state(state_path, state)
                    prompt = build_prompt(config, raw_triggers, ev["board"], now, new_used, cap,
                                          covering_since=cover_since, recovery=True)
                    result["prompt"] = prompt
                    prompt_path = Path(state_path).parent / "director-wake-prompt.md"
                    write_private(prompt_path, prompt)
                    inv = invoke_director(config, prompt_path, run_cmd=run_cmd)
                    result["invocation"] = inv
                    state["last_director_retry_rc"] = inv["rc"]
                    state["last_director_retry_result"] = inv["result"]
                    state["last_wake_ts"] = int(now)
                    state["last_wake_rc"] = inv["rc"]
                    state["last_wake_result"] = inv["result"]
                    state["last_duration_s"] = inv["duration_s"]
                    state["last_error_kind"] = inv["error_kind"]
                    state["last_error"] = inv["error"]
                    if inv["rc"] == 0:
                        covered_for = int(now - float(cover_since)) if cover_since is not None else None
                        result["handover"] = record_handover(
                            state, log_path, now, to="director", reason="director_recovered",
                            triggers=[t["trigger"] for t in raw_triggers],
                            extra={"covering_since": iso(cover_since), "covered_for_s": covered_for,
                                   "cover_runs": int(state.get("cover_runs") or 0), "director_rc": 0})
                        state["cover_active"] = False
                        state["cover_since_ts"] = None
                        state["cover_reason"] = None
                        state["cover_error_kind"] = None
                        mark_seen(state, raw_triggers, now, int(config["seen_ttl_seconds"]))
                        state["last_review_ts"] = int(now)
                        state["last_ok_ts"] = int(now)
                        save_state(state_path, state)
                        result["wake"] = True
                        result["recovered"] = True
                        log_line(log_path, f"wake result=ok rc=0 duration={inv['duration_s']}s "
                                           f"triggers={names} wakes_today={new_used} cap={cap} day={day} "
                                           f"recovery=yes", ts=now)
                        return result
                    # A rate-limit retry spent nothing: roll the probe count back so an outage
                    # does not exhaust the daily cap before the Director recovers.
                    if inv["error_kind"] == "rate_limit":
                        new_used = used
                        state["wakes_today"] = used
                    save_state(state_path, state)
                    result["wake"] = False
                    log_line(log_path, f"cover retry result={inv['result']} rc={inv['rc']} "
                                       f"kind={inv['error_kind'] or 'error'} duration={inv['duration_s']}s "
                                       f"covering_since={iso(cover_since)} wakes_today={new_used} cap={cap} "
                                       f"day={day} error={sanitize(inv['error'] or '', 200)!r}", ts=now)
            if cover_triggers:
                covered = _invoke_cover(config, state, state_path, log_path, now, cover_triggers,
                                        deferred_triggers, ev["board"],
                                        int(state.get("wakes_today") or 0) if state.get("day") == day else used,
                                        cap, run_cmd=run_cmd)
                if covered:
                    result["prompt"] = covered["prompt"]
                    result["cover_invocation"] = covered["invocation"]
            elif deferred_triggers:
                log_line(log_path, f"cover refused reason=covering_mode_limits triggers="
                                   f"{','.join(t['trigger'] for t in deferred_triggers)} "
                                   f"covering_since={iso(cover_since)}", ts=now)
            elif not retry_due:
                log_line(log_path, f"check result=covering active={ev['active']} triggers=none "
                                   f"covering_since={iso(cover_since)} retry_due=no", ts=now)
            return result

        # --- normal Director wake ---
        new_used = used + 1
        state["version"] = STATE_VERSION
        state["day"] = day
        state["wakes_today"] = new_used
        state["last_attempt_ts"] = int(now)
        # Persist the spend BEFORE the paid call: a crash or timeout still counts.
        save_state(state_path, state)

        prompt = build_prompt(config, triggers, ev["board"], now, new_used, cap)
        result["prompt"] = prompt
        prompt_path = Path(state_path).parent / "director-wake-prompt.md"
        write_private(prompt_path, prompt)
        inv = invoke_director(config, prompt_path, run_cmd=run_cmd)
        result["invocation"] = inv

        state["last_wake_ts"] = int(now)
        state["last_wake_rc"] = inv["rc"]
        state["last_wake_result"] = inv["result"]
        state["last_duration_s"] = inv["duration_s"]
        state["last_error_kind"] = inv["error_kind"]
        state["last_error"] = inv["error"]
        if inv["rc"] == 0:
            mark_seen(state, triggers, now, int(config["seen_ttl_seconds"]))
            state["last_review_ts"] = int(now)
            state["last_ok_ts"] = int(now)
            save_state(state_path, state)
            log_line(log_path, f"wake result=ok rc=0 duration={inv['duration_s']}s "
                               f"triggers={names} wakes_today={new_used} cap={cap} day={day}", ts=now)
            return result
        save_state(state_path, state)
        log_line(log_path, f"wake result={inv['result']} rc={inv['rc']} "
                           f"kind={inv['error_kind'] or 'error'} duration={inv['duration_s']}s "
                           f"triggers={names} wakes_today={new_used} cap={cap} day={day} "
                           f"error={sanitize(inv['error'] or '', 200)!r}", ts=now)

        if inv["error_kind"] in set(config.get("cover_error_kinds") or []):
            # Director unavailable (usage/rate limit): hand the role to the default agent.
            reason = f"director_{inv['error_kind']}"
            state["cover_active"] = True
            state["cover_since_ts"] = int(now)
            state["cover_reason"] = reason
            state["cover_error_kind"] = inv["error_kind"]
            state["cover_runs"] = 0
            state["last_director_retry_ts"] = int(now)
            result["handover"] = record_handover(
                state, log_path, now, to="default", reason=reason,
                triggers=[t["trigger"] for t in triggers],
                extra={"director_rc": inv["rc"], "error": sanitize(inv["error"] or "", 160)})
            save_state(state_path, state)
            if cover_triggers:
                covered = _invoke_cover(config, state, state_path, log_path, now, cover_triggers,
                                        deferred_triggers, ev["board"], new_used, cap, run_cmd=run_cmd)
                if covered:
                    result["cover_invocation"] = covered["invocation"]
            elif deferred_triggers:
                log_line(log_path, f"cover refused reason=covering_mode_limits triggers="
                                   f"{','.join(t['trigger'] for t in deferred_triggers)} "
                                   f"covering_since={iso(state.get('cover_since_ts'))}", ts=now)
        return result
    finally:
        release_lock(lock_fh)


# ---------------------------------------------------------------- output


def format_dry_run(result: dict[str, Any], config: dict[str, Any]) -> str:
    cap = result["cap"]
    cov = result.get("covering") or {}
    lines = [f"director_wake dry-run @ {iso(result['now'])}"]
    if result["suppressed"]:
        lines.append(f"would wake: no (suppressed by daily cap {cap['used']}/{cap['cap']})")
    elif cov.get("active"):
        probe = "yes (Director retry probe)" if result["wake"] else "no"
        lines.append(f"would wake: {probe} (covering mode)")
    else:
        lines.append(f"would wake: {'yes' if result['wake'] else 'no'}")
    if cov.get("active"):
        lines.append(
            f"covering mode: active since {cov.get('since')} (reason={cov.get('reason')}; "
            f"runs={cov.get('runs')}; Director retry due={'yes' if cov.get('retry_due') else 'no'})"
        )
        if cov.get("cover_triggers"):
            lines.append("cover: would invoke default agent for " + ",".join(cov["cover_triggers"]))
        if cov.get("deferred_triggers"):
            lines.append("cover deferred to Director: " + ",".join(cov["deferred_triggers"]))
    else:
        lines.append("covering mode: off")
    triggers = result["triggers"]
    if not triggers:
        lines.append("trigger: none")
    for trig in triggers:
        lines.append(f"trigger: {trig['trigger']} - {trig['why']}")
        for item in (trig.get("evidence") or [])[:8]:
            lines.append(f"    - {item}")
    board = result["board"]
    active_detail = " ".join(f"{s}={board.get(s, 0)}" for s in config["active_statuses"])
    lines.append(
        f"board: active={result['active']} ({active_detail}) "
        f"scheduled={board.get('scheduled', 0)} done={board.get('done', 0)} "
        f"archived={board.get('archived', 0)}"
    )
    cap_label = "provisional" if cap["provisional"] else "configured"
    status = "within cap" if not result["suppressed"] else "cap reached"
    lines.append(f"daily cap: {cap['used']}/{cap['cap']} used on {cap['day']} ({cap_label}) - {status}")
    if result["notes"]:
        lines.append(f"repo notes: {', '.join(result['notes'])}")
    lines.append(f"state: {result['state']} (dry-run: read only)")
    return "\n".join(lines)


def format_live(result: dict[str, Any]) -> Optional[str]:
    if result.get("skipped") == "lock_held":
        return "director_wake: skipped (another wake is in flight)"
    if result["suppressed"] and not result.get("covering", {}).get("active"):
        names = ",".join(t["trigger"] for t in result["triggers"])
        cap = result["cap"]
        return (f"director_wake: suppressed by daily cap ({cap['used']}/{cap['cap']} used on "
                f"{cap['day']}; triggers={names})")
    handover = result.get("handover")
    cov_inv = result.get("cover_invocation")
    inv = result.get("invocation") or {}
    if result.get("recovered"):
        names = ",".join(t["trigger"] for t in result["triggers"]) or "none"
        return (f"director_wake: covering mode ended - Director recovered (rc={inv.get('rc')}, "
                f"{inv.get('duration_s')}s; triggers={names}); handover back to Director logged")
    cov = result.get("covering") or {}
    if cov.get("active") or (handover and handover.get("to") == "default"):
        parts: list[str] = []
        if handover and handover.get("to") == "default":
            parts.append(f"director_wake: covering mode - handover to default ({handover.get('reason')})")
        elif inv:
            parts.append(f"director_wake: covering mode - Director retry failed "
                         f"(rc={inv.get('rc')}, kind={inv.get('error_kind') or 'error'})")
        else:
            parts.append("director_wake: covering mode")
        if cov_inv:
            parts.append(f"default agent covered (triggers={','.join(cov.get('cover_triggers') or [])}; "
                         f"rc={cov_inv.get('rc')}, result={cov_inv.get('result')}, "
                         f"{cov_inv.get('duration_s')}s)")
        elif cov.get("deferred_triggers"):
            parts.append("cover refused for " + ",".join(cov["deferred_triggers"])
                         + " (covering mode limits; deferred to the Director)")
        elif not inv and not handover:
            return None
        return "; ".join(parts)
    if not result["wake"]:
        return None
    names = ",".join(t["trigger"] for t in result["triggers"])
    cap = result["cap"]
    return (f"director_wake: woke Director (triggers={names}; wake {cap['used'] + 1}/{cap['cap']} "
            f"today; rc={inv.get('rc')}, result={inv.get('result')}, {inv.get('duration_s')}s)")


def to_json(result: dict[str, Any]) -> dict[str, Any]:
    out = dict(result)
    out["now"] = iso(result["now"])
    if result.get("invocation"):
        inv = dict(result["invocation"])
        inv["cmd"] = [str(part) for part in inv.get("cmd") or []]
        out["invocation"] = inv
    return out


# ---------------------------------------------------------------- self-test


def self_test() -> int:
    """Offline smoke test: temp DB/config/state, stubbed git/gh/Director."""
    checks = 0
    failures: list[str] = []

    def expect(name: str, cond: bool, detail: str = "") -> None:
        nonlocal checks
        checks += 1
        if not cond:
            failures.append(f"{name}: {detail}")

    with tempfile.TemporaryDirectory(prefix="director_wake_selftest_") as tmp:
        tmp_path = Path(tmp)
        db = tmp_path / "kanban.db"
        con = sqlite3.connect(db)
        con.execute(
            "create table tasks (id text primary key, title text, status text, assignee text, "
            "priority integer default 0, created_at integer, started_at integer, completed_at integer, "
            "last_heartbeat_at integer, consecutive_failures integer default 0, block_kind text, "
            "block_recurrences integer default 0, last_failure_error text, max_runtime_seconds integer, "
            "current_run_id integer)"
        )
        con.commit()

        config = {
            "version": 1,
            "daily_cap": 2,
            "daily_cap_provisional": True,
            "active_statuses": ["triage", "todo", "ready", "running", "blocked", "review"],
            "stale_running_seconds": 600,
            "review_batch_min": 2,
            "review_max_age_seconds": 3600,
            "seen_ttl_seconds": 86400,
            "director_profile": "director",
            "director_timeout_seconds": 30,
            "director_max_turns": 5,
            "workspace": str(tmp_path / "workspace"),
            "workdir": str(tmp_path),
            "rules_doc": str(tmp_path / "rules.md"),
            "onboarding_doc": str(tmp_path / "onboarding.md"),
            "repos": [],
            "github_org": "Centameta",
            "github_enabled": False,
            "gh_timeout_seconds": 5,
            "hermes_bin": "/bin/true",
            **COVER_DEFAULTS,
        }
        state_path = tmp_path / "state.json"
        log_path = tmp_path / "director_wake.log"
        calls: list[list[str]] = []

        def fake_run_cmd(cmd: list[str], timeout: int):
            calls.append(cmd)
            if cmd and cmd[0] == "hermes":
                return subprocess.CompletedProcess(cmd, 0, "done\n", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        now = 1798290000.0

        # 1. empty board -> board_empty trigger, dry-run prints it, writes nothing
        r = run_once(now, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd, print_prompt=True)
        expect("empty board triggers wake", r["wake"] and any(t["trigger"] == "board_empty" for t in r["triggers"]),
               str(r["triggers"]))
        text = format_dry_run(r, config)
        expect("dry-run names trigger and why", "would wake: yes" in text and "board_empty" in text, text)
        expect("dry-run writes nothing", not state_path.exists() and not log_path.exists(), "files written")
        expect("prompt points at rules + onboarding",
               config["rules_doc"] in (r["prompt"] or "") and config["onboarding_doc"] in (r["prompt"] or ""),
               str(r["prompt"]))

        # 2. full healthy board -> no wake
        con.execute("insert into tasks (id,title,status,assignee,created_at) values "
                    "('t_ready','ready card','ready','default',?)", (int(now),))
        con.execute("insert into tasks (id,title,status,assignee,created_at,started_at,last_heartbeat_at) "
                    "values ('t_run','running card','running','default',?,?,?)", (int(now), int(now), int(now)))
        con.commit()
        r = run_once(now + 60, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd)
        expect("full healthy board does not wake", not r["wake"] and not r["triggers"], str(r["triggers"]))
        expect("healthy dry-run says no", "would wake: no" in format_dry_run(r, config), "")

        # 3. live wake on empty board invokes Director once and counts the wake
        con.execute("delete from tasks")
        con.commit()
        r = run_once(now + 120, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=fake_run_cmd)
        expect("live wake invoked Director", r["wake"] and r["invocation"] and r["invocation"]["rc"] == 0,
               str(r.get("invocation")))
        expect("Director command uses director profile + query file",
               any("chat" in c and "-p" in c and "director" in c and "--query-file" in c for c in calls),
               str(calls))
        st = load_state(state_path)
        expect("wake counted", st["wakes_today"] == 1 and st["day"] == day_of(now + 120), str(st))
        expect("wake logged", "wake result=ok" in log_path.read_text(encoding="utf-8"), "")

        # 4. cap suppresses and logs once reached
        r = run_once(now + 180, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=fake_run_cmd)
        expect("second wake allowed", r["wake"], str(r))
        r = run_once(now + 240, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=fake_run_cmd)
        expect("third wake suppressed by daily cap", (not r["wake"]) and r["suppressed"], str(r))
        expect("suppression logged", "suppressed reason=daily_cap" in log_path.read_text(encoding="utf-8"), "")
        st = load_state(state_path)
        expect("suppressed wake not counted", st["wakes_today"] == 2, str(st))

        # 5. next UTC day resets the cap
        r = run_once(now + 86400, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd)
        expect("cap resets on the next UTC day", r["wake"] and r["cap"]["used"] == 0, str(r["cap"]))

        # 6. blocked card -> decision_needed, deduped on the next tick
        con.execute("insert into tasks (id,title,status,assignee,created_at,block_kind,block_recurrences) "
                    "values ('t_block','blocked card','blocked','default',?, 'needs_input', 0)", (int(now),))
        con.commit()
        r = run_once(now + 300, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd)
        expect("blocked card triggers decision_needed",
               any(t["trigger"] == "decision_needed" for t in r["triggers"]), str(r["triggers"]))

        # 7. failing + stale running cards
        con.execute("insert into tasks (id,title,status,assignee,created_at,consecutive_failures,last_failure_error) "
                    "values ('t_fail','failing card','ready','default',?, 2, 'boom')", (int(now),))
        con.execute("insert into tasks (id,title,status,assignee,created_at,started_at,last_heartbeat_at,current_run_id) "
                    "values ('t_stuck','stuck card','running','default',?,?,?,7)", (int(now), int(now), int(now - 3600)))
        con.commit()
        r = run_once(now + 360, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd)
        names = {t["trigger"] for t in r["triggers"]}
        expect("failing card triggers card_failing", "card_failing" in names, str(names))
        expect("stale running card triggers card_stuck", "card_stuck" in names, str(names))

        # 8. review batch of done cards since the last wake
        con.execute("delete from tasks")
        con.commit()
        st = load_state(state_path)
        st["last_review_ts"] = int(now)
        save_state(state_path, st)
        con.execute("insert into tasks (id,title,status,assignee,created_at,completed_at) "
                    "values ('t_d1','one','done','default',?,?)", (int(now), int(now + 400)))
        con.execute("insert into tasks (id,title,status,assignee,created_at,completed_at) "
                    "values ('t_d2','two','done','default',?,?)", (int(now), int(now + 401)))
        con.commit()
        r = run_once(now + 420, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     dry_run=True, github=False, run_cmd=fake_run_cmd)
        expect("finished batch triggers review_batch",
               any(t["trigger"] == "review_batch" for t in r["triggers"]), str(r["triggers"]))

        # 9. failing Director call is recorded, retried (signature not marked seen)
        con.execute("delete from tasks")
        con.execute("insert into tasks (id,title,status,assignee,created_at,block_kind,block_recurrences) "
                    "values ('t_block2','blocked card','blocked','default',?, 'needs_input', 0)", (int(now),))
        con.commit()
        st = load_state(state_path)
        st["seen"] = {}
        st["wakes_today"] = 0
        st["day"] = day_of(now)
        save_state(state_path, st)

        def failing_runner(cmd: list[str], timeout: int):
            return subprocess.CompletedProcess(cmd, 42, "", "HTTP 429 rate limit exceeded")

        r = run_once(now + 480, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=failing_runner)
        st = load_state(state_path)
        expect("failed wake recorded with rate_limit kind",
               r["invocation"]["rc"] == 42 and st["last_wake_result"] == "failed"
               and st["last_error_kind"] == "rate_limit", str(st))
        expect("failed wake not marked seen", "decision_needed:t_block2:needs_input:0" not in st["seen"], str(st["seen"]))

        # 10. covering mode: handover to default, rate-limit retry rolled back, cover run succeeds
        def profile_runner(director_rc: int = 0, director_out: str = "done\n",
                           cover_rc: int = 0, cover_out: str = "covered\n"):
            def runner(cmd: list[str], timeout: int):
                profile = cmd[cmd.index("-p") + 1] if "-p" in cmd else ""
                rc, out = (director_rc, director_out) if profile == "director" else (cover_rc, cover_out)
                if rc == 0:
                    return subprocess.CompletedProcess(cmd, 0, out, "")
                return subprocess.CompletedProcess(cmd, rc, "", out)
            return runner

        expect("rate-limit failure engaged covering mode with handover to default",
               st["cover_active"] is True and st["handovers"]
               and st["handovers"][0]["to"] == "default"
               and st["handovers"][0]["reason"] == "director_rate_limit", str(st.get("handovers")))
        expect("handover to default logged with timestamp and reason",
               "handover to=default reason=director_rate_limit" in log_path.read_text(encoding="utf-8"), "")

        r = run_once(now + 1080, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=profile_runner(director_rc=42, director_out="HTTP 429 rate limit exceeded\n"))
        st = load_state(state_path)
        expect("covering retry failed and default agent covered the trigger",
               r["invocation"] and r["invocation"]["rc"] == 42 and r["cover_invocation"]
               and r["cover_invocation"]["rc"] == 0
               and "default" in r["cover_invocation"]["cmd"] and "chat" in r["cover_invocation"]["cmd"],
               str(r.get("cover_invocation")))
        expect("cover prompt names covering doc and refuses priority/plan changes",
               config["cover_doc"] in (r["prompt"] or "") and "REFUSED in covering mode" in (r["prompt"] or "")
               and "priority changes" in (r["prompt"] or "") and "plan changes" in (r["prompt"] or ""),
               str(r.get("prompt"))[:200])
        expect("covering run counted and cover trigger deduped",
               st["cover_runs"] == 2 and "decision_needed:t_block2:needs_input:0" in st["seen"], str(st))
        expect("rate-limit retry did not consume the daily cap", st["wakes_today"] == 1, str(st["wakes_today"]))

        # 11. retry not due yet and no fresh trigger -> quiet covering tick
        r = run_once(now + 1140, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=profile_runner())
        expect("covering tick inside the retry window calls neither Director nor cover",
               r["invocation"] is None and r["cover_invocation"] is None, str(r))
        expect("covering quiet tick logged",
               "check result=covering" in log_path.read_text(encoding="utf-8"), "")

        # 12. Director recovers -> handover back and normal operation restored
        r = run_once(now + 1740, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=profile_runner())
        st = load_state(state_path)
        expect("Director recovery logs handover back",
               r.get("recovered") is True and st["handovers"][-1]["to"] == "director"
               and st["handovers"][-1]["reason"] == "director_recovered", str(st.get("handovers")))
        expect("handover back logged with timestamp and reason",
               "handover to=director reason=director_recovered" in log_path.read_text(encoding="utf-8"), "")
        expect("normal operation restored after recovery",
               st["cover_active"] is False and st["last_ok_ts"] == int(now + 1740)
               and st["wakes_today"] == 2, str(st))

        # 13. strategy-only trigger (review_batch) is refused in covering mode
        con.execute("delete from tasks")
        con.execute("insert into tasks (id,title,status,assignee,created_at,completed_at) "
                    "values ('t_done1','done one','done','default',?,?)", (int(now), int(now + 1800)))
        con.execute("insert into tasks (id,title,status,assignee,created_at,completed_at) "
                    "values ('t_done2','done two','done','default',?,?)", (int(now), int(now + 1801)))
        con.execute("insert into tasks (id,title,status,assignee,created_at) "
                    "values ('t_ready','healthy ready','ready','default',?)", (int(now),))
        con.commit()
        st = load_state(state_path)
        st["cover_active"] = True
        st["cover_since_ts"] = int(now + 1800)
        st["cover_reason"] = "director_rate_limit"
        st["last_director_retry_ts"] = int(now + 1800)
        st["last_review_ts"] = int(now)
        st["seen"] = {}
        save_state(state_path, st)
        r = run_once(now + 1810, config=config, state_path=state_path, log_path=log_path, db_path=db,
                     github=False, run_cmd=profile_runner(director_rc=42, director_out="HTTP 429\n"))
        expect("review_batch trigger is refused in covering mode",
               r["cover_invocation"] is None and r["covering"]["deferred_triggers"] == ["review_batch"]
               and "cover refused reason=covering_mode_limits triggers=review_batch"
               in log_path.read_text(encoding="utf-8"), str(r["covering"]))
        con.close()

    print(f"self-test: {checks - len(failures)}/{checks} passed")
    for item in failures:
        print(f"FAIL: {item}")
    return 0 if not failures else 1


# ---------------------------------------------------------------- main


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic Director wake gate and wake runner.")
    ap.add_argument("--dry-run", action="store_true",
                    help="print which trigger fired and why; never invoke the Director or write state")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--print-prompt", action="store_true", help="with --dry-run: also print the wake prompt")
    ap.add_argument("--now", default=None, help="freeze the clock (ISO timestamp or epoch, tests)")
    ap.add_argument("--config", default=None, help="config file override")
    ap.add_argument("--state", default=None, help="state file override")
    ap.add_argument("--log", default=None, help="log file override")
    ap.add_argument("--db", default=None, help="kanban.db override")
    ap.add_argument("--no-github", action="store_true", help="skip gh PR checks (offline)")
    ap.add_argument("--self-test", action="store_true", help="run the built-in offline smoke test")
    ap.add_argument("--version", action="version", version=f"director_wake.py {VERSION}")
    args = ap.parse_args(argv)

    if args.self_test:
        return self_test()

    if args.now:
        now = parse_now(args.now)
        if now is None:
            print(f"director_wake: invalid --now: {args.now}", file=sys.stderr)
            return 2
    else:
        now = utcnow()

    try:
        config = load_config(Path(args.config) if args.config else default_config_path())
    except ConfigError as exc:
        print(f"director_wake: config error: {exc}", file=sys.stderr)
        return 2

    state_path = Path(args.state or os.environ.get("DIRECTOR_WAKE_STATE") or DEFAULT_STATE)
    log_path = Path(args.log or os.environ.get("DIRECTOR_WAKE_LOG") or DEFAULT_LOG)
    db_path = Path(
        args.db
        or os.environ.get("DIRECTOR_WAKE_KANBAN_DB")
        or os.environ.get("KANBAN_DB_PATH")
        or DEFAULT_DB
    )
    lock_path = Path(os.environ.get("DIRECTOR_WAKE_LOCK") or str(state_path.with_suffix(".lock")))

    try:
        result = run_once(
            now,
            config=config,
            state_path=state_path,
            log_path=log_path,
            db_path=db_path,
            dry_run=args.dry_run,
            github=not args.no_github,
            lock_path=lock_path,
            print_prompt=args.print_prompt,
        )
    except Exception as exc:  # DB unreadable / unexpected -> non-zero so the cron run records failed
        if not args.dry_run:
            log_line(log_path, f"error kind={type(exc).__name__} error={sanitize(str(exc), 200)!r}")
        print(f"director_wake: error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(to_json(result), indent=2, sort_keys=True))
    elif args.dry_run:
        print(format_dry_run(result, config))
        if args.print_prompt and result.get("prompt"):
            print()
            print("--- wake prompt ---")
            print(result["prompt"], end="")
    else:
        line = format_live(result)
        if line:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
